"""GitHub release source for jobs: check, download, install, switch, restart.

Layout on disk, per job:

    RELEASES_DIR/<job>/
        v1.2.0/          one directory per installed release tag
        v1.3.0/
        current -> v1.3.0   (relative symlink, swapped atomically)
        state.json       installed/latest tag, last check, last error, ETag
"""

from __future__ import annotations

import fcntl
import fnmatch
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, urlsplit

from . import __version__, core
from .core import Job, JobError

API = os.environ.get("AUTOLAUNCH_GITHUB_API", "https://api.github.com").rstrip("/")
TOKEN_FILE = core.CONFIG_DIR / "github-token"
_ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".tar.bz2", ".tar.xz", ".tar", ".zip")
KEEP_RELEASES = 2  # current + the one before it (for rollback)


# ---- token -----------------------------------------------------------------

def get_token() -> str:
    for var in ("AUTOLAUNCH_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        if os.environ.get(var):
            return os.environ[var].strip()
    try:
        return TOKEN_FILE.read_text().strip()
    except OSError:
        return ""


def set_token(token: str | None) -> None:
    if token:
        core.write_atomic(TOKEN_FILE, token.strip() + "\n", 0o600)
        TOKEN_FILE.chmod(0o600)
    else:
        TOKEN_FILE.unlink(missing_ok=True)


# ---- HTTP ------------------------------------------------------------------

class _Redirects(urllib.request.HTTPRedirectHandler):
    """Never forward the GitHub token to another host (asset downloads redirect
    to pre-signed storage URLs, which also reject a second credential)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urlsplit(newurl).netloc != urlsplit(req.full_url).netloc:
            new.headers.pop("Authorization", None)
            new.unredirected_hdrs.pop("Authorization", None)
        return new


_opener = urllib.request.build_opener(_Redirects)


def _open(url: str, accept: str, etag: str = "", timeout: float = 30):
    headers = {
        "Accept": accept,
        "User-Agent": f"ubuntu-auto-launcher/{__version__}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = get_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if etag:
        headers["If-None-Match"] = etag
    try:
        return _opener.open(urllib.request.Request(url, headers=headers), timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            return None
        if exc.code in (403, 429) and exc.headers.get("X-RateLimit-Remaining") == "0":
            reset = exc.headers.get("X-RateLimit-Reset", "")
            when = time.strftime("%H:%M", time.localtime(int(reset))) if reset.isdigit() else "later"
            raise JobError(
                f"GitHub rate limit reached (resets at {when}). "
                "Add a token with 'autolaunch github-token' for a higher limit."
            )
        if exc.code == 401:
            raise JobError("GitHub rejected the saved token (401). Update it with 'autolaunch github-token'.")
        raise _HttpStatus(exc.code, url)
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise JobError(f"Cannot reach GitHub: {reason}")


class _HttpStatus(JobError):
    def __init__(self, code: int, url: str):
        super().__init__(f"GitHub answered HTTP {code} for {url}")
        self.code = code


def fetch_release(job: Job, tag: str = "", etag: str = "", timeout: float = 30):
    """Return (release_dict, etag), or (None, etag) when unchanged since `etag`."""
    base = f"{API}/repos/{job.repo}/releases"
    if tag:
        url = f"{base}/tags/{quote(tag, safe='')}"
    elif job.prerelease:
        url = f"{base}?per_page=20"
    else:
        url = f"{base}/latest"
    try:
        resp = _open(url, "application/vnd.github+json", etag=etag, timeout=timeout)
    except _HttpStatus as exc:
        if exc.code == 404:
            if tag:
                raise JobError(f"{job.repo} has no release tagged {tag!r}.")
            raise JobError(
                f"{job.repo} has no published release (or the repository is private/"
                "misspelled — private repos need 'autolaunch github-token')."
            )
        raise
    if resp is None:
        return None, etag
    with resp:
        new_etag = resp.headers.get("ETag", "")
        try:
            data = json.load(resp)
        except ValueError:
            raise JobError("GitHub sent an unreadable answer.")
    if isinstance(data, list):
        data = next((r for r in data if not r.get("draft")), None)
        if data is None:
            raise JobError(f"{job.repo} has no published release.")
    if not isinstance(data, dict) or not data.get("tag_name"):
        raise JobError("GitHub sent an unexpected answer (no tag_name).")
    return data, new_etag


def _pick_source(job: Job, release: dict) -> tuple[str, str, str]:
    """Return (filename, url, accept) of what to download for this release."""
    if not job.asset:
        url = release.get("tarball_url")
        if not url:
            raise JobError("The release has no source tarball.")
        return "source.tar.gz", url, "application/vnd.github+json"
    assets = release.get("assets") or []
    for asset in assets:
        if fnmatch.fnmatch(asset.get("name", ""), job.asset):
            return asset["name"], asset["url"], "application/octet-stream"
    names = ", ".join(a.get("name", "?") for a in assets) or "(none)"
    raise JobError(
        f"No asset matching {job.asset!r} in release {release['tag_name']}. Assets: {names}"
    )


def _download(url: str, accept: str, dest: Path) -> None:
    resp = _open(url, accept, timeout=60)
    try:
        with resp, open(dest, "wb") as out:
            shutil.copyfileobj(resp, out, 256 * 1024)
    except OSError as exc:
        raise JobError(f"Download failed: {exc}")


# ---- unpacking -------------------------------------------------------------

def _check_member(dest: Path, name: str) -> None:
    target = (dest / name).resolve()
    if target != dest.resolve() and dest.resolve() not in target.parents:
        raise JobError(f"Refusing to unpack {name!r}: it escapes the release directory.")


def _unpack(archive: Path, filename: str, dest: Path) -> None:
    dest.mkdir(parents=True)
    lower = filename.lower()
    try:
        if lower.endswith(".zip"):
            with zipfile.ZipFile(archive) as zf:
                for info in zf.infolist():
                    _check_member(dest, info.filename)
                zf.extractall(dest)
                for info in zf.infolist():  # zipfile drops permission bits
                    mode = (info.external_attr >> 16) & 0o777
                    if mode & 0o111 and not info.is_dir():
                        (dest / info.filename).chmod(mode | 0o600)
        elif lower.endswith(_ARCHIVE_SUFFIXES):
            with tarfile.open(archive) as tf:
                if hasattr(tarfile, "data_filter"):
                    tf.extractall(dest, filter="data")
                else:  # Python without extraction filters
                    for member in tf.getmembers():
                        _check_member(dest, member.name)
                        if member.issym() or member.islnk():
                            _check_member(dest, str(Path(member.name).parent / member.linkname))
                        elif not (member.isfile() or member.isdir()):
                            raise JobError(f"Refusing to unpack special file {member.name!r}.")
                    tf.extractall(dest)
        else:  # a single file asset, e.g. app.py
            shutil.copy2(archive, dest / Path(filename).name)
    except (tarfile.TarError, zipfile.BadZipFile, OSError) as exc:
        raise JobError(f"Cannot unpack {filename}: {exc}")


def _hoist_single_dir(stage: Path, script: str) -> None:
    """GitHub tarballs wrap everything in 'owner-repo-sha/'; drop that level."""
    if (stage / script).is_file():
        return
    entries = list(stage.iterdir())
    if len(entries) == 1 and entries[0].is_dir() and not entries[0].is_symlink():
        inner = entries[0]
        holder = stage.with_name(stage.name + "-inner")
        inner.rename(holder)
        stage.rmdir()
        holder.rename(stage)


# ---- state -----------------------------------------------------------------

def _state_path(job: Job) -> Path:
    return job.release_dir / "state.json"


def load_state(job: Job) -> dict:
    state = core.read_json(_state_path(job), {})
    return state if isinstance(state, dict) else {}


def _save_state(job: Job, state: dict) -> None:
    core.write_atomic(_state_path(job), json.dumps(state, indent=2) + "\n")


def reset_state(job: Job) -> None:
    """Forget what is installed (used when the job's repo/asset changes)."""
    if _state_path(job).is_file():
        _save_state(job, {})


def installed_tag(job: Job) -> str:
    """Tag that is installed *and* still present on disk, else ''."""
    state = load_state(job)
    if state.get("installed_tag") and (job.release_dir / "current").is_dir():
        return state["installed_tag"]
    return ""


def release_info(job: Job) -> dict | None:
    """Summary for UIs: installed/latest tag, whether an update is waiting."""
    if not job.is_release:
        return None
    state = load_state(job)
    installed = installed_tag(job)
    latest = state.get("latest_tag", "")
    return {
        "repo": job.repo,
        "installed": installed,
        "latest": latest,
        "update_available": bool(latest and installed and latest != installed),
        "auto_update": job.auto_update,
        "checked_at": state.get("checked_at"),
        "installed_at": state.get("installed_at"),
        "previous": state.get("previous_tag", ""),
        "error": state.get("error", ""),
        "url": state.get("html_url", ""),
    }


@contextmanager
def _job_lock(job: Job):
    job.release_dir.mkdir(parents=True, exist_ok=True)
    with open(job.release_dir / ".lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


# ---- install ---------------------------------------------------------------

def _dir_for_tag(tag: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._+-]", "_", tag).lstrip(".") or "release"
    return name + "_" if name in ("current", "state.json") else name


def _point_current(release_dir: Path, target: str) -> None:
    tmp = release_dir / ".current.tmp"
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    tmp.symlink_to(target)
    os.replace(tmp, release_dir / "current")


def _run_update_cmd(job: Job, cwd: Path, tag: str) -> None:
    env = dict(os.environ, AUTOLAUNCH_JOB=job.name, AUTOLAUNCH_TAG=tag,
               AUTOLAUNCH_RELEASE_DIR=str(cwd))
    try:
        proc = subprocess.run(
            job.update_cmd, shell=True, cwd=cwd, env=env, timeout=1800,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
        )
    except subprocess.TimeoutExpired:
        raise JobError("The update command did not finish within 30 minutes.")
    if proc.returncode != 0:
        tail = "\n".join(proc.stdout.strip().splitlines()[-15:])
        raise JobError(f"The update command failed (exit {proc.returncode}):\n{tail}")


def _install(job: Job, release: dict) -> None:
    """Download `release` and make it current. The old release keeps running
    untouched if anything here fails."""
    rdir = job.release_dir
    tag = release["tag_name"]
    dest = rdir / _dir_for_tag(tag)
    tmp = Path(tempfile.mkdtemp(prefix=".tmp-", dir=rdir))
    backup = tmp / "replaced"
    try:
        filename, url, accept = _pick_source(job, release)
        archive = tmp / "download"
        _download(url, accept, archive)
        stage = tmp / "tree"
        _unpack(archive, filename, stage)
        _hoist_single_dir(stage, job.script)
        if not (stage / job.script).is_file():
            top = ", ".join(sorted(p.name for p in stage.iterdir())[:12]) or "(empty)"
            raise JobError(
                f"{job.script!r} does not exist in release {tag} of {job.repo}. "
                f"Top-level contents: {top}"
            )
        if dest.exists():  # re-installing the same tag
            dest.rename(backup)
        stage.rename(dest)
        try:
            if job.update_cmd:
                _run_update_cmd(job, dest, tag)
        except BaseException:
            shutil.rmtree(dest, ignore_errors=True)
            if backup.exists():
                backup.rename(dest)
            raise
        _point_current(rdir, dest.name)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _prune(job: Job, keep: set[str]) -> None:
    for entry in job.release_dir.iterdir():
        if entry.is_symlink() or not entry.is_dir():
            continue
        if entry.name not in keep:
            shutil.rmtree(entry, ignore_errors=True)


def update(job: Job, *, tag: str = "", force: bool = False, install: bool = True,
           restart: bool = True, timeout: float = 30) -> dict:
    """Check GitHub and (if `install`) switch to the newest release.

    Returns {"updated": bool, "tag": installed tag, "latest": ..., "previous": ...}.
    With install=False it only records what the latest release is.
    """
    if not job.is_release:
        raise JobError(f"Job {job.name!r} is not linked to a GitHub repository.")
    with _job_lock(job):
        state = load_state(job)
        have = installed_tag(job)
        # The ETag makes "nothing new" answers free (they don't count against
        # GitHub's rate limit) — only usable when nothing is waiting to be installed.
        settled = have and state.get("latest_tag") == have and not tag and not force
        etag = state.get("etag", "") if settled else ""
        now = int(time.time())
        try:
            release, new_etag = fetch_release(job, tag=tag, etag=etag, timeout=timeout)
            if release is None:
                state.update(checked_at=now, error="")
                _save_state(job, state)
                return {"updated": False, "tag": have, "latest": have, "previous": ""}
            latest = release["tag_name"]
            if not tag:
                state.update(latest_tag=latest, etag=new_etag,
                             html_url=release.get("html_url", ""))
            state.update(checked_at=now, error="")
            if not install or (latest == have and not force):
                _save_state(job, state)
                return {"updated": False, "tag": have, "latest": latest, "previous": ""}
            _install(job, release)
        except JobError as exc:
            state.update(checked_at=now, error=str(exc))
            _save_state(job, state)
            raise
        if have and have != latest:
            state["previous_tag"] = have
        state.update(installed_tag=latest, installed_at=now)
        _save_state(job, state)
        _prune(job, {_dir_for_tag(latest), _dir_for_tag(state.get("previous_tag", "") or latest)})
    # outside the lock: the restarted unit runs 'update --on-start' itself
    if restart and core.job_status(job)["active"] in ("active", "activating"):
        core.restart_job(job)
    return {"updated": True, "tag": latest, "latest": state.get("latest_tag", latest),
            "previous": have}


def on_start(job: Job) -> str:
    """Called from the unit's ExecStartPre. Must succeed whenever there is
    something runnable on disk, even if GitHub is unreachable."""
    have = installed_tag(job)
    if not have:
        result = update(job, restart=False)
        return f"installed {result['tag']}"
    if not job.auto_update:
        return f"using {have} (auto-update off)"
    try:
        result = update(job, restart=False, timeout=10)
    except JobError as exc:
        return f"using {have} (update check failed: {exc})"
    if result["updated"]:
        return f"updated {have} -> {result['tag']}"
    return f"using {have} (up to date)"


def rollback(job: Job) -> str:
    """Switch back to the previously installed release and pin it."""
    with _job_lock(job):
        state = load_state(job)
        previous = state.get("previous_tag", "")
        if not previous or not (job.release_dir / _dir_for_tag(previous) / job.script).is_file():
            raise JobError(f"No previous release of {job.name!r} is kept on disk.")
        current = state.get("installed_tag", "")
        _point_current(job.release_dir, _dir_for_tag(previous))
        state.update(installed_tag=previous, previous_tag=current, installed_at=int(time.time()))
        _save_state(job, state)
    if core.job_status(job)["active"] in ("active", "activating"):
        core.restart_job(job)
    return previous


def set_auto_update(job: Job, enabled: bool) -> None:
    with core.locked():
        jobs = core.load_jobs()
        if job.name in jobs and jobs[job.name].auto_update != enabled:
            jobs[job.name].auto_update = enabled
            core.save_jobs(jobs)
    job.auto_update = enabled


def tick() -> list[str]:
    """Periodic maintenance run by the systemd timer. Returns log lines."""
    out = []
    for name, job in sorted(core.load_jobs().items()):
        if core.trim_log(job):
            out.append(f"{name}: log trimmed")
        if not job.is_release:
            continue
        try:
            result = update(job, install=job.auto_update)
        except JobError as exc:
            out.append(f"{name}: {exc}")
            continue
        if result["updated"]:
            out.append(f"{name}: updated {result['previous'] or '(none)'} -> {result['tag']}")
        elif result["latest"] != result["tag"]:
            out.append(f"{name}: {result['latest']} is available (auto-update off)")
    return out
