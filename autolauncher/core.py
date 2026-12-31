"""Core logic: job storage and systemd user-unit management."""

from __future__ import annotations

import fcntl
import getpass
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field, fields, asdict, replace
from pathlib import Path

_XDG_CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
_XDG_DATA = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")

CONFIG_DIR = _XDG_CONFIG / "ubuntu-auto-launcher"
JOBS_FILE = CONFIG_DIR / "jobs.json"
SETTINGS_FILE = CONFIG_DIR / "settings.json"
LOG_DIR = CONFIG_DIR / "logs"
DATA_DIR = _XDG_DATA / "ubuntu-auto-launcher"
RELEASES_DIR = DATA_DIR / "releases"
SYSTEMD_USER_DIR = _XDG_CONFIG / "systemd" / "user"
UNIT_PREFIX = "autolaunch-"
# Internal units use a different prefix so they can never collide with a job name.
UPDATER_UNIT = "ubuntu-auto-launcher-updater"
WEB_UNIT = "ubuntu-auto-launcher-web.service"

NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")
REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_KEEP_BYTES = 1024 * 1024
DEFAULT_UPDATE_INTERVAL_MIN = 30
# Bumped whenever generated unit files or the config layout change, so an
# upgraded installation knows it has to regenerate what an older one wrote.
SCHEMA = 3


class JobError(Exception):
    """User-facing error (bad input, missing job, systemd failure)."""


def normalize_repo(value: str) -> str:
    """Accept 'owner/repo' or a github.com URL; return 'owner/repo' ('' if empty)."""
    value = (value or "").strip()
    value = re.sub(r"^(https?://)?(www\.)?github\.com/", "", value)
    value = re.sub(r"^git@github\.com:", "", value)
    value = value.strip("/")
    if value.endswith(".git"):
        value = value[:-4]
    parts = value.split("/")
    if len(parts) > 2:  # e.g. owner/repo/releases/tag/v1
        value = "/".join(parts[:2])
    return value


@dataclass
class Job:
    name: str
    script: str
    python: str = "/usr/bin/python3"
    args: str = ""
    workdir: str = ""
    auto_restart: bool = True
    restart_delay: int = 5
    wait_for_network: bool = False
    network_timeout: int = 90
    start_delay: int = 0
    env: dict = field(default_factory=dict)
    log_to_file: bool = True
    # --- GitHub release source (optional) ---------------------------------
    # When `repo` is set, `script` is a path *inside* the release and the
    # code is downloaded to RELEASES_DIR/<name>/current.
    repo: str = ""
    asset: str = ""            # glob for a release asset; empty = source tarball
    prerelease: bool = False   # also consider pre-releases
    auto_update: bool = True   # install new releases automatically
    update_cmd: str = ""       # shell command run in a new release before switching to it

    @property
    def is_release(self) -> bool:
        return bool(self.repo)

    @property
    def release_dir(self) -> Path:
        return RELEASES_DIR / self.name

    @property
    def script_path(self) -> Path:
        """Absolute path of the file that gets executed."""
        if self.is_release:
            # deliberately not resolved: 'current' is a symlink swapped on update
            return self.release_dir / "current" / self.script
        return Path(self.script).expanduser().resolve()

    def validate(self) -> None:
        if not NAME_RE.match(self.name):
            raise JobError(
                f"Invalid name {self.name!r}: use letters, digits, '-' and '_' only."
            )
        if not self.script:
            raise JobError("A script is required.")
        if self.is_release:
            if not REPO_RE.match(self.repo):
                raise JobError(
                    f"Invalid GitHub repo {self.repo!r}: expected 'owner/name'."
                )
            rel = Path(self.script)
            if rel.is_absolute() or ".." in rel.parts or self.script.startswith("~"):
                raise JobError(
                    "For a GitHub release job the script must be a path inside "
                    f"the release (e.g. 'main.py' or 'src/app.py'), got {self.script!r}."
                )
            if "/" in self.asset:
                raise JobError(f"Invalid asset pattern {self.asset!r}.")
        else:
            script = Path(self.script).expanduser()
            if not script.is_file():
                raise JobError(f"Script not found: {script}")
        if not shutil.which(self.python) and not Path(self.python).expanduser().is_file():
            raise JobError(f"Python interpreter not found: {self.python}")
        if self.workdir and not Path(self.workdir).expanduser().is_dir():
            raise JobError(f"Working directory not found: {self.workdir}")
        for label, value, low in (
            ("Restart delay", self.restart_delay, 0),
            ("Network timeout", self.network_timeout, 1),
            ("Start delay", self.start_delay, 0),
        ):
            if not isinstance(value, int) or isinstance(value, bool) or value < low:
                raise JobError(f"{label} must be a whole number >= {low}.")
        for key, value in self.env.items():
            if not ENV_KEY_RE.match(str(key)):
                raise JobError(f"Invalid environment variable name {key!r}.")
            if "\n" in str(value):
                raise JobError(f"Environment value for {key} must be a single line.")
        try:
            shlex.split(self.args)
        except ValueError as exc:
            raise JobError(f"Cannot parse script arguments ({exc}): {self.args!r}")
        for label, value in (("Arguments", self.args), ("Update command", self.update_cmd),
                             ("Working directory", self.workdir), ("Script", self.script)):
            if "\n" in value:
                raise JobError(f"{label} must be a single line.")

    @property
    def unit_name(self) -> str:
        return f"{UNIT_PREFIX}{self.name}.service"

    @property
    def log_path(self) -> Path:
        return LOG_DIR / f"{self.name}.log"


# ---- storage ---------------------------------------------------------------

_thread_lock = threading.RLock()
_lock_depth = 0
_lock_fd = None


@contextmanager
def locked():
    """Serialise read-modify-write of the config across threads and processes."""
    global _lock_depth, _lock_fd
    with _thread_lock:
        if _lock_depth == 0:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            _lock_fd = open(CONFIG_DIR / ".lock", "w")
            fcntl.flock(_lock_fd, fcntl.LOCK_EX)
        _lock_depth += 1
        try:
            yield
        finally:
            _lock_depth -= 1
            if _lock_depth == 0:
                fcntl.flock(_lock_fd, fcntl.LOCK_UN)
                _lock_fd.close()
                _lock_fd = None


def write_atomic(path: Path, text: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode if mode is not None else 0o644)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.replace(tmp, path)


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def load_jobs() -> dict[str, Job]:
    if not JOBS_FILE.is_file():
        return {}
    try:
        data = json.loads(JOBS_FILE.read_text())
    except ValueError as exc:
        raise JobError(f"{JOBS_FILE} is not valid JSON: {exc}")
    known = {f.name for f in fields(Job)}
    jobs = {}
    for name, cfg in data.items():
        cfg = {k: v for k, v in cfg.items() if k in known}  # tolerate newer/older files
        cfg["name"] = name
        try:
            jobs[name] = Job(**cfg)
        except TypeError as exc:
            raise JobError(f"Job {name!r} in {JOBS_FILE} is incomplete: {exc}")
    return jobs


def save_jobs(jobs: dict[str, Job]) -> None:
    if not JOBS_FILE.exists():
        _stamp_schema()  # a fresh installation has nothing to migrate
    write_atomic(JOBS_FILE, json.dumps({n: asdict(j) for n, j in jobs.items()}, indent=2) + "\n")


def get_job(name: str) -> Job:
    jobs = load_jobs()
    if name not in jobs:
        known = ", ".join(sorted(jobs)) or "(none)"
        raise JobError(f"No job named {name!r}. Known jobs: {known}")
    return jobs[name]


def _stamp_schema() -> None:
    settings = load_settings()
    if settings.get("schema") != SCHEMA:
        settings["schema"] = SCHEMA
        save_settings(settings)


def migrate() -> list[str]:
    """Bring files written by an older AutoLaunch version up to date.

    Runs once after an upgrade (cheap no-op otherwise): regenerates every unit
    file and installs the background timer. Running jobs are left running and
    keep their start-on-boot setting; the new unit applies from their next start.
    Returns messages for the user (empty when nothing had to be done).
    """
    settings = load_settings()
    panel = (SYSTEMD_USER_DIR / WEB_UNIT).is_file()
    if not isinstance(settings, dict) or settings.get("schema") == SCHEMA:
        return []
    if not JOBS_FILE.is_file() and not panel:
        return []
    messages = []
    with locked():
        if load_settings().get("schema") == SCHEMA:  # another process got there first
            return []
        jobs = load_jobs()
        done = 0
        for name, job in sorted(jobs.items()):
            try:
                if _write_unit_file(job.unit_name, render_unit(job)):
                    done += 1
            except (JobError, OSError) as exc:
                messages.append(f"Could not update job {name!r}: {exc}")
        try:
            _systemctl("daemon-reload")
            sync_updater()
            if panel:
                from . import web
                messages.append(web.migrate_service())
        except JobError as exc:
            # leave the schema unstamped so the next run tries again
            return messages + [f"Upgrade not finished, will retry: {exc}"]
        _stamp_schema()
    if jobs:
        messages.insert(0, f"Upgraded {len(jobs)} job(s) from an older AutoLaunch version "
                           f"({done} unit file(s) regenerated; running jobs were not interrupted).")
    return messages


def load_settings() -> dict:
    return read_json(SETTINGS_FILE, {})


def save_settings(settings: dict) -> None:
    write_atomic(SETTINGS_FILE, json.dumps(settings, indent=2) + "\n")


# ---- unit rendering --------------------------------------------------------

# Shell vars in Exec lines get mangled by systemd's own $-expansion, so the
# network wait lives in a helper script instead of an inline bash -c.
_WAIT_SCRIPT = """\
#!/bin/bash
# Generated by ubuntu-auto-launcher. Waits for network connectivity:
# NetworkManager reports online, or a default route exists.
timeout="${1:-90}"
deadline=$((SECONDS + timeout))
while (( SECONDS < deadline )); do
    if command -v nm-online >/dev/null 2>&1 && nm-online -q -t 2; then
        exit 0
    fi
    if ip route get 1.1.1.1 >/dev/null 2>&1; then
        exit 0
    fi
    sleep 2
done
echo "autolaunch: timed out waiting for network" >&2
exit 1
"""

# Lets units call back into autolaunch whether it was pip-installed or is
# being run straight from a checkout.
_RUNNER_SCRIPT = """\
# Generated by ubuntu-auto-launcher. Runs the autolaunch CLI from systemd units.
import sys
sys.path.insert(0, {pkg_parent!r})
from autolauncher.cli import main
sys.exit(main())
"""


def _write_helper(name: str, content: str, mode: int) -> Path:
    path = CONFIG_DIR / name
    try:
        current = path.read_text()
    except OSError:
        current = None
    if current != content:
        write_atomic(path, content, mode)
        path.chmod(mode)
    return path


def _wait_script_path() -> Path:
    return _write_helper("wait-online.sh", _WAIT_SCRIPT, 0o755)


def self_command() -> str:
    """systemd Exec prefix that runs this autolaunch installation."""
    pkg_parent = str(Path(__file__).resolve().parent.parent)
    runner = _write_helper("autolaunch-run.py", _RUNNER_SCRIPT.format(pkg_parent=pkg_parent), 0o644)
    return f"{sd_quote(default_python())} {sd_quote(str(runner))}"


def sd_quote(arg: str) -> str:
    """Quote one argument for a systemd Exec line ('%' is a specifier there)."""
    arg = arg.replace("%", "%%")
    if arg and re.fullmatch(r"[A-Za-z0-9_@%+=:,./$\{\}-]+", arg):
        return arg
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _resolve_python(python: str) -> str:
    expanded = Path(python).expanduser()
    if expanded.is_absolute():
        return str(expanded)
    return shutil.which(python) or python


def render_unit(job: Job) -> str:
    script = str(job.script_path)
    workdir = str(Path(job.workdir).expanduser()) if job.workdir else str(Path(script).parent)
    try:
        user_args = shlex.split(job.args)
    except ValueError as exc:
        raise JobError(f"Cannot parse script arguments ({exc}): {job.args!r}")
    # paths are literal; in the user's arguments systemd still expands $VAR / ${VAR}
    exec_start = " ".join(
        [sd_quote(a).replace("$", "$$") for a in (_resolve_python(job.python), script)]
        + [sd_quote(a) for a in user_args]
    )

    lines = [
        "# Generated by ubuntu-auto-launcher — do not edit by hand.",
        "# Re-run 'autolaunch apply' after changing the job instead.",
        "[Unit]",
        f"Description=AutoLaunch: {job.name} ({job.repo + ':' if job.repo else ''}{job.script})".replace("%", "%%"),
        # allow rapid crash loops without systemd giving up on the unit
        "StartLimitIntervalSec=0",
        "",
        "[Service]",
        "Type=simple",
        f"WorkingDirectory={workdir.replace('%', '%%')}",
        # without this, Python buffers stdout and log lines appear late or never
        "Environment=PYTHONUNBUFFERED=1",
    ]
    for key, value in job.env.items():
        # '$' is literal in Environment= lines, only '%' needs escaping
        lines.append("Environment=" + sd_quote(f"{key}={value}"))
    if job.log_to_file:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        lines += [
            f"StandardOutput=append:{job.log_path}",
            f"StandardError=append:{job.log_path}",
        ]
    pre_budget = 0
    if job.wait_for_network:
        lines.append(f"ExecStartPre={_wait_script_path()} {job.network_timeout}")
        pre_budget += job.network_timeout
    if job.is_release:
        # make sure the release is on disk (and current) before every start
        lines.append(f"ExecStartPre={self_command()} update {job.name} --on-start")
        pre_budget += 600
    if job.start_delay > 0:
        lines.append(f"ExecStartPre=/bin/sleep {job.start_delay}")
        pre_budget += job.start_delay
    if pre_budget:
        # the default 90s start timeout would kill long waits/downloads
        lines.append(f"TimeoutStartSec={pre_budget + 90}")
    lines.append(f"ExecStart={exec_start}")
    if job.auto_restart:
        lines += [
            "Restart=always",
            f"RestartSec={job.restart_delay}",
        ]
    else:
        lines.append("Restart=no")
    lines += [
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def _systemctl(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(
            ["systemctl", "--user", *args], capture_output=True, text=True
        )
    except FileNotFoundError:
        raise JobError("systemctl not found — this tool needs systemd.")
    if check and proc.returncode != 0:
        raise JobError(
            f"systemctl --user {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc


def _write_unit_file(name: str, content: str) -> bool:
    """Write a unit file if it changed. Returns True when a reload is needed."""
    SYSTEMD_USER_DIR.mkdir(parents=True, exist_ok=True)
    path = SYSTEMD_USER_DIR / name
    try:
        if path.read_text() == content:
            return False
    except OSError:
        pass
    write_atomic(path, content)
    return True


def write_unit(job: Job) -> Path:
    if _write_unit_file(job.unit_name, render_unit(job)):
        _systemctl("daemon-reload")
    return SYSTEMD_USER_DIR / job.unit_name


def remove_unit(job: Job) -> None:
    _systemctl("disable", "--now", job.unit_name, check=False)
    unit_path = SYSTEMD_USER_DIR / job.unit_name
    if unit_path.is_file():
        unit_path.unlink()
    _systemctl("daemon-reload")


def enable_job(job: Job) -> None:
    write_unit(job)
    _systemctl("enable", job.unit_name)
    ensure_linger()


def disable_job(job: Job) -> None:
    _systemctl("disable", job.unit_name, check=False)


def start_job(job: Job) -> None:
    write_unit(job)
    # --no-block: a release job may download in ExecStartPre; don't hang the caller
    _systemctl("start", "--no-block", job.unit_name)


def stop_job(job: Job) -> None:
    _systemctl("stop", job.unit_name, check=False)


def restart_job(job: Job) -> None:
    write_unit(job)
    _systemctl("restart", "--no-block", job.unit_name)


# ---- high-level job management (shared by CLI, GUI and web) ----------------

def add_job(job: Job, enable: bool = True, start: bool = False, force: bool = False) -> list[str]:
    """Register a new job. Returns a list of warnings (may be empty)."""
    job.validate()
    warnings: list[str] = []
    with locked():
        if job.name in load_jobs() and not force:
            raise JobError(f"A job named {job.name!r} already exists.")
    if job.is_release:
        from . import releases
        releases.reset_state(job)
        releases.update(job, restart=False)  # raises JobError; nothing is saved then
    with locked():
        jobs = load_jobs()
        jobs[job.name] = job
        save_jobs(jobs)
    write_unit(job)
    if enable:
        _systemctl("enable", job.unit_name)
        warning = ensure_linger()
        if warning:
            warnings.append(warning)
    if start:
        start_job(job)
    sync_updater()
    return warnings


def apply_job(job: Job) -> bool:
    """Save an edited job and bring systemd in line. Returns True if it was restarted."""
    job.validate()
    with locked():
        jobs = load_jobs()
        old = jobs.get(job.name)
        if old is None:
            raise JobError(f"No job named {job.name!r}.")
        jobs[job.name] = job
        save_jobs(jobs)
    source_changed = (old.repo, old.asset, old.prerelease) != (job.repo, job.asset, job.prerelease)
    if job.is_release and (source_changed or not job.script_path.is_file()):
        from . import releases
        if source_changed:
            releases.reset_state(job)
        releases.update(job, restart=False, force=True)
    write_unit(job)
    restarted = False
    if job_status(job)["active"] in ("active", "activating"):
        restart_job(job)
        restarted = True
    sync_updater()
    return restarted


def delete_job(job: Job) -> None:
    remove_unit(job)
    with locked():
        jobs = load_jobs()
        jobs.pop(job.name, None)
        save_jobs(jobs)
    if job.release_dir.is_dir():
        shutil.rmtree(job.release_dir, ignore_errors=True)
    sync_updater()


def rename_job(job: Job, new_name: str) -> Job:
    """Rename a job, carrying over its unit, log file and enabled/running state."""
    new_name = new_name.strip()
    if not NAME_RE.match(new_name):
        raise JobError(f"Invalid name {new_name!r}: use letters, digits, '-' and '_' only.")
    if new_name == job.name:
        raise JobError(f"Job is already named {job.name!r}.")
    with locked():
        jobs = load_jobs()
        if job.name not in jobs:
            raise JobError(f"No job named {job.name!r}.")
        if new_name in jobs:
            raise JobError(f"A job named {new_name!r} already exists.")

        st = job_status(job)
        was_active = st["active"] in ("active", "activating")
        was_enabled = st["enabled"]

        remove_unit(job)  # stops, disables and deletes the old unit file
        new_job = replace(job, name=new_name)
        if job.log_path.is_file():
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            job.log_path.replace(new_job.log_path)
        if job.release_dir.is_dir():
            if new_job.release_dir.exists():
                shutil.rmtree(new_job.release_dir)
            job.release_dir.replace(new_job.release_dir)

        del jobs[job.name]
        jobs[new_name] = new_job
        save_jobs(jobs)

    write_unit(new_job)
    if was_enabled:
        _systemctl("enable", new_job.unit_name)
    if was_active:
        _systemctl("start", "--no-block", new_job.unit_name)
    return new_job


# ---- status and logs -------------------------------------------------------

_STATUS_PROPS = "Id,ActiveState,SubState,UnitFileState,MainPID,ExecMainStatus,NRestarts"


def _status_from_props(props: dict) -> dict:
    pid = props.get("MainPID", "0")
    since = None
    if pid not in ("", "0"):
        try:
            since = int(os.stat(f"/proc/{pid}").st_mtime)
        except OSError:
            pass
    try:
        restarts = int(props.get("NRestarts", "0") or 0)
    except ValueError:
        restarts = 0
    return {
        "active": props.get("ActiveState", "unknown"),
        "sub": props.get("SubState", ""),
        "enabled": props.get("UnitFileState", "") == "enabled",
        "pid": pid,
        "exit_code": props.get("ExecMainStatus", ""),
        "restarts": restarts,
        "since": since,
    }


def _parse_show(text: str) -> list[dict]:
    blocks = []
    for block in text.strip().split("\n\n"):
        props = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if props:
            blocks.append(props)
    return blocks


def job_status(job: Job) -> dict:
    """Return {'active': ..., 'sub': ..., 'enabled': ..., 'pid': ..., ...} for a job."""
    proc = _systemctl("show", job.unit_name, f"--property={_STATUS_PROPS}", check=False)
    blocks = _parse_show(proc.stdout)
    return _status_from_props(blocks[0] if blocks else {})


def all_status(jobs: dict[str, Job]) -> dict[str, dict]:
    """Status of every job with a single systemctl call."""
    if not jobs:
        return {}
    units = {job.unit_name: name for name, job in jobs.items()}
    proc = _systemctl("show", *units, f"--property={_STATUS_PROPS}", check=False)
    result = {}
    for props in _parse_show(proc.stdout):
        name = units.get(props.get("Id", ""))
        if name:
            result[name] = _status_from_props(props)
    for name in jobs:
        result.setdefault(name, _status_from_props({}))
    return result


def _tail(path: Path, lines: int) -> list[str]:
    """Last `lines` lines of a file without reading all of it."""
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        pos = fh.tell()
        data = b""
        while pos > 0 and data.count(b"\n") <= lines:
            step = min(65536, pos)
            pos -= step
            fh.seek(pos)
            data = fh.read(step) + data
    return data.decode(errors="replace").splitlines()[-lines:]


def job_logs(job: Job, lines: int = 50, follow: bool = False, journal: bool = False) -> list[str]:
    """Script output: from the job's log file, or journald (journal=True / no file).

    The journal also records systemd events (started, crashed, restart scheduled),
    so it is the place to look when the script itself produces no output.
    """
    use_file = job.log_to_file and job.log_path.is_file() and not journal
    if follow:  # replaces the process; CLI-only path
        if use_file:
            os.execvp("tail", ["tail", "-n", str(lines), "-F", str(job.log_path)])
        os.execvp("journalctl", ["journalctl", "--user", "-u", job.unit_name,
                                 "-n", str(lines), "-f"])
    if use_file:
        return _tail(job.log_path, lines)
    try:
        proc = subprocess.run(
            ["journalctl", "--user", "-u", job.unit_name, "-n", str(lines), "--no-pager"],
            capture_output=True, text=True,
        )
    except FileNotFoundError:
        return []
    return proc.stdout.splitlines()


def clear_logs(job: Job) -> None:
    if job.log_path.is_file():
        # truncate in place: systemd keeps the file open in append mode
        os.truncate(job.log_path, 0)


def trim_log(job: Job, max_bytes: int = LOG_MAX_BYTES, keep_bytes: int = LOG_KEEP_BYTES) -> bool:
    """Cut an oversized log file down to its newest `keep_bytes`. True if trimmed."""
    path = job.log_path
    try:
        if path.stat().st_size <= max_bytes:
            return False
        with open(path, "r+b") as fh:
            fh.seek(-keep_bytes, os.SEEK_END)
            tail = fh.read()
            cut = tail.find(b"\n")
            tail = tail[cut + 1:] if cut != -1 else tail
            fh.seek(0)
            fh.write(b"[autolaunch: older output trimmed]\n" + tail)
            fh.truncate()
        return True
    except OSError:
        return False


# ---- background updater (systemd timer) ------------------------------------

def update_interval() -> int:
    try:
        return max(5, int(load_settings().get("update_interval_min", DEFAULT_UPDATE_INTERVAL_MIN)))
    except (TypeError, ValueError):
        return DEFAULT_UPDATE_INTERVAL_MIN


def set_update_interval(minutes: int) -> None:
    if minutes < 5:
        raise JobError("The update interval must be at least 5 minutes.")
    with locked():
        settings = load_settings()
        settings["update_interval_min"] = minutes
        save_settings(settings)
    sync_updater()


def sync_updater() -> None:
    """Install the periodic timer (release checks + log trimming) while jobs exist."""
    service, timer = f"{UPDATER_UNIT}.service", f"{UPDATER_UNIT}.timer"
    if not load_jobs():
        if (SYSTEMD_USER_DIR / timer).is_file():
            _systemctl("disable", "--now", timer, check=False)
            for name in (service, timer):
                (SYSTEMD_USER_DIR / name).unlink(missing_ok=True)
            _systemctl("daemon-reload", check=False)
        return
    minutes = update_interval()
    changed = _write_unit_file(service, "\n".join([
        "# Generated by ubuntu-auto-launcher — do not edit by hand.",
        "[Unit]",
        "Description=AutoLaunch: check GitHub releases and trim logs",
        "",
        "[Service]",
        "Type=oneshot",
        f"ExecStart={self_command()} tick",
        "",
    ]))
    changed |= _write_unit_file(timer, "\n".join([
        "# Generated by ubuntu-auto-launcher — do not edit by hand.",
        "[Unit]",
        "Description=AutoLaunch: periodic release check",
        "",
        "[Timer]",
        "OnBootSec=3min",
        f"OnUnitActiveSec={minutes}min",
        "RandomizedDelaySec=30",
        "",
        "[Install]",
        "WantedBy=timers.target",
        "",
    ]))
    if changed:
        _systemctl("daemon-reload", check=False)
        _systemctl("enable", timer, check=False)
        _systemctl("restart", timer, check=False)


def linger_enabled() -> bool | None:
    """True if this user's services start at boot without anyone logging in.
    None when it cannot be determined (no loginctl)."""
    try:
        check = subprocess.run(
            ["loginctl", "show-user", getpass.getuser(), "--property=Linger"],
            capture_output=True, text=True,
        )
    except (OSError, KeyError):
        return None
    if "Linger=yes" in check.stdout:
        return True
    return False if "Linger=" in check.stdout else None


def linger_fix_command() -> str:
    try:
        return f"sudo loginctl enable-linger {getpass.getuser()}"
    except (OSError, KeyError):
        return "sudo loginctl enable-linger $USER"


def ensure_linger() -> str | None:
    """Enable lingering so user services start at boot, before login.

    Returns a warning string if it could not be enabled, else None.
    """
    try:
        user = getpass.getuser()
        if linger_enabled():
            return None
        proc = subprocess.run(
            ["loginctl", "enable-linger", user], capture_output=True, text=True
        )
    except (OSError, KeyError):
        return "Could not check lingering (loginctl unavailable) — jobs may only start at login."
    if proc.returncode != 0:
        return (
            "Could not enable lingering — jobs will only start at login, not at boot.\n"
            f"Fix with: sudo loginctl enable-linger {user}"
        )
    return None


def default_python() -> str:
    return sys.executable or "/usr/bin/python3"
