"""Command-line interface for ubuntu-auto-launcher."""

from __future__ import annotations

import argparse
import getpass
import sys
import time
from pathlib import Path

from . import __version__, core
from .core import Job, JobError

_get_job = core.get_job


def _parse_env(pairs: list[str]) -> dict:
    env = {}
    for pair in pairs:
        if "=" not in pair:
            raise JobError(f"Bad --env value {pair!r}, expected KEY=VALUE")
        key, value = pair.split("=", 1)
        env[key] = value
    return env


def cmd_add(args: argparse.Namespace) -> None:
    repo = core.normalize_repo(args.repo or "")
    if repo:
        name = args.name or repo.split("/")[-1].replace(".", "-")
        script = args.script
    else:
        name = args.name or Path(args.script).stem.replace(".", "-")
        script = str(Path(args.script).expanduser().resolve())
    job = Job(
        name=name,
        script=script,
        python=args.python or core.default_python(),
        args=args.script_args or "",
        workdir=args.workdir or "",
        auto_restart=not args.no_restart,
        restart_delay=args.restart_delay,
        wait_for_network=args.wait_for_network,
        network_timeout=args.network_timeout,
        start_delay=args.delay,
        env=_parse_env(args.env),
        log_to_file=not args.no_log_file,
        repo=repo,
        asset=args.asset or "",
        prerelease=args.prerelease,
        auto_update=not args.no_auto_update,
        update_cmd=args.update_cmd or "",
    )
    if not repo and (args.asset or args.prerelease or args.update_cmd or args.no_auto_update):
        raise JobError("--asset, --prerelease, --update-cmd and --no-auto-update need --repo.")
    if name in core.load_jobs() and not args.force:
        raise JobError(f"Job {name!r} already exists. Use --force to overwrite, or 'edit'.")
    if repo:
        print(f"Downloading the latest release of {repo} ...")
    warnings = core.add_job(job, enable=not args.no_enable, start=args.start, force=args.force)
    if repo:
        from . import releases
        print(f"Added job '{name}' ({repo} {releases.installed_tag(job)}, runs {job.script})")
        print("New releases are " + (
            f"installed automatically (checked every {core.update_interval()} min)."
            if job.auto_update else f"not installed automatically (use 'autolaunch update {name}')."))
    else:
        print(f"Added job '{name}' ({job.script})")
    if not args.no_enable:
        print(f"Enabled on boot as {job.unit_name}")
    else:
        print("Not enabled on boot (use 'autolaunch enable' later).")
    for warning in warnings:
        print(f"WARNING: {warning}", file=sys.stderr)
    if args.start:
        print("Started.")


def _on_off(value: str | None, current: bool) -> bool:
    return current if value is None else value == "on"


def cmd_edit(args: argparse.Namespace) -> None:
    job = _get_job(args.name)
    if args.repo is not None:
        job.repo = core.normalize_repo(args.repo)
    if args.script:
        job.script = args.script if job.is_release else str(Path(args.script).expanduser().resolve())
    if args.python:
        job.python = args.python
    if args.script_args is not None:
        job.args = args.script_args
    if args.workdir is not None:
        job.workdir = args.workdir
    job.auto_restart = _on_off(args.restart, job.auto_restart)
    if args.restart_delay is not None:
        job.restart_delay = args.restart_delay
    job.wait_for_network = _on_off(args.wait_for_network, job.wait_for_network)
    if args.network_timeout is not None:
        job.network_timeout = args.network_timeout
    if args.delay is not None:
        job.start_delay = args.delay
    if args.env:
        job.env.update(_parse_env(args.env))
    for key in args.unset_env:
        job.env.pop(key, None)
    job.log_to_file = _on_off(args.log_file, job.log_to_file)
    if args.asset is not None:
        job.asset = args.asset
    job.prerelease = _on_off(args.prerelease, job.prerelease)
    job.auto_update = _on_off(args.auto_update, job.auto_update)
    if args.update_cmd is not None:
        job.update_cmd = args.update_cmd
    restarted = core.apply_job(job)
    print(f"Updated job '{job.name}'" + (" and restarted it." if restarted else "."))


def cmd_remove(args: argparse.Namespace) -> None:
    job = _get_job(args.name)
    core.delete_job(job)
    print(f"Removed job '{job.name}' (stopped and disabled).")


def cmd_rename(args: argparse.Namespace) -> None:
    job = _get_job(args.name)
    new_job = core.rename_job(job, args.new_name)
    print(f"Renamed job '{job.name}' -> '{new_job.name}' (unit: {new_job.unit_name}).")


def cmd_list(args: argparse.Namespace) -> None:
    from . import releases
    jobs = core.load_jobs()
    if not jobs:
        print("No jobs configured. Add one with: autolaunch add <script.py>")
        return
    status = core.all_status(jobs)
    rows = []
    for name in sorted(jobs):
        job = jobs[name]
        st = status[name]
        state = st["active"] + (f" ({st['sub']})" if st["sub"] and st["sub"] != st["active"] else "")
        source = job.script
        if job.is_release:
            info = releases.release_info(job)
            source = f"{job.repo}@{info['installed'] or '?'}:{job.script}"
            if info["update_available"]:
                source += f"  [{info['latest']} available]"
        rows.append((
            name,
            state,
            "yes" if st["enabled"] else "no",
            "yes" if job.auto_restart else "no",
            "yes" if job.wait_for_network else "no",
            source,
        ))
    headers = ("NAME", "STATUS", "ON BOOT", "RESTART", "WAIT-NET", "SCRIPT")
    widths = [max(len(headers[i]), *(len(r[i]) for r in rows)) for i in range(len(headers))]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    print(fmt.format(*headers).rstrip())
    for row in rows:
        print(fmt.format(*row).rstrip())


def cmd_status(args: argparse.Namespace) -> None:
    job = _get_job(args.name)
    st = core.job_status(job)
    print(f"Job:        {job.name}")
    print(f"Script:     {job.python} {job.script_path} {job.args}".rstrip())
    if job.is_release:
        from . import releases
        info = releases.release_info(job)
        latest = f", latest {info['latest']}" if info["update_available"] else ""
        print(f"Release:    {job.repo} {info['installed'] or '(not installed)'}{latest}"
              + (f"  asset={job.asset}" if job.asset else ""))
        checked = time.strftime("%Y-%m-%d %H:%M", time.localtime(info["checked_at"])) if info["checked_at"] else "never"
        print(f"Updates:    {'automatic' if job.auto_update else 'manual'}, last checked {checked}")
        if info["error"]:
            print(f"Last error: {info['error']}")
    print(f"Unit:       {job.unit_name}")
    print(f"Active:     {st['active']} ({st['sub']})  pid={st['pid']}"
          + (f"  restarts={st['restarts']}" if st["restarts"] else ""))
    on_boot = "yes" if st["enabled"] else f"no (autolaunch enable {job.name})"
    if st["enabled"] and core.linger_enabled() is False:
        on_boot = f"only after you log in — fix: {core.linger_fix_command()}"
    print(f"On boot:    {on_boot}")
    print(f"Restart:    {'always, %ss delay' % job.restart_delay if job.auto_restart else 'no'}")
    print(f"Wait net:   {'yes, %ss timeout' % job.network_timeout if job.wait_for_network else 'no'}")
    if job.start_delay:
        print(f"Delay:      {job.start_delay}s after boot")
    from . import ports
    used = ports.by_job().get(job.name)
    if used:
        print(f"Ports:      {ports.describe(used)}")
    print(f"Log file:   {job.log_path if job.log_to_file else '(disabled — journald only)'}")
    if job.env:
        print(f"Env:        {' '.join(f'{k}={v}' for k, v in job.env.items())}")


_PAST = {"enable": "Enabled", "disable": "Disabled", "start": "Started",
         "stop": "Stopped", "restart": "Restarted"}


def _simple(action):
    def run(args: argparse.Namespace) -> None:
        job = _get_job(args.name)
        action(job)
        verb = action.__name__.split("_")[0]
        print(f"{_PAST[verb]} '{job.name}'.")
    return run


def cmd_logs(args: argparse.Namespace) -> None:
    job = _get_job(args.name)
    if args.clear:
        core.clear_logs(job)
        print(f"Cleared {job.log_path}")
        return
    if args.follow:
        core.job_logs(job, follow=True, journal=args.journal)  # exec's tail/journalctl, never returns
    lines = core.job_logs(job, lines=args.lines, journal=args.journal)
    if not lines:
        print("(no output yet — try --journal to see systemd start/stop events)")
    for line in lines:
        print(line)


def cmd_ports(args: argparse.Namespace) -> None:
    from . import ports
    entries = ports.listening(0)
    if args.jobs:
        entries = [e for e in entries if e["job"] and not e["job"].startswith("(")]
    if not entries:
        print("No job is using a port." if args.jobs else "No ports are in use.")
        return
    rows = []
    for e in entries:
        if e["job"]:
            who = e["job"] if e["job"].startswith("(") else f"job {e['job']}"
        elif e["process"]:
            who = e["command"] if e["command"] else e["process"]
        else:
            who = f"(a program run by {e['user']})"
        rows.append((str(e["port"]), e["proto"],
                     "this machine only" if e["scope"] == "local" else "network", who[:70]))
    headers = ("PORT", "PROTO", "REACHABLE FROM", "USED BY")
    widths = [max(len(headers[i]), *(len(r[i]) for r in rows)) for i in range(len(headers))]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    print(fmt.format(*headers).rstrip())
    for row in rows:
        print(fmt.format(*row).rstrip())


def cmd_apply(args: argparse.Namespace) -> None:
    jobs = core.load_jobs()
    for job in jobs.values():
        core.write_unit(job)
    core.sync_updater()
    from . import web
    if (core.SYSTEMD_USER_DIR / core.WEB_UNIT).is_file():
        if core._write_unit_file(core.WEB_UNIT, web.render_unit()):
            core._systemctl("daemon-reload")
    print(f"Regenerated {len(jobs)} unit file(s).")


# ---- GitHub releases -------------------------------------------------------

def cmd_update(args: argparse.Namespace) -> None:
    from . import releases
    if args.interval is not None:
        core.set_update_interval(args.interval)
        print(f"Releases are now checked every {args.interval} minutes.")
        if not args.name and not args.all:
            return
    if args.on_start:  # called by systemd before each start of a release job
        print(f"autolaunch: {releases.on_start(_get_job(args.name))}")
        return
    if args.all or not args.name:
        jobs = [j for j in core.load_jobs().values() if j.is_release]
        if not jobs:
            print("No jobs are linked to a GitHub repository. Add one with: autolaunch add main.py --repo owner/name")
            return
    else:
        jobs = [_get_job(args.name)]
    if args.tag and len(jobs) != 1:
        raise JobError("--tag needs a single job name.")
    failed = 0
    for job in jobs:
        try:
            if args.rollback:
                tag = releases.rollback(job)
                releases.set_auto_update(job, False)
                print(f"{job.name}: back on {tag}. Auto-update turned off "
                      f"(re-enable: autolaunch edit {job.name} --auto-update on).")
                continue
            result = releases.update(job, tag=args.tag or "", force=args.force,
                                     install=not args.check)
        except JobError as exc:
            failed += 1
            print(f"{job.name}: {exc}", file=sys.stderr)
            continue
        if result["updated"]:
            print(f"{job.name}: installed {result['tag']}"
                  + (f" (was {result['previous']})" if result["previous"] else ""))
            if args.tag and job.auto_update:
                releases.set_auto_update(job, False)
                print(f"{job.name}: pinned to {args.tag} — auto-update turned off "
                      f"(re-enable: autolaunch edit {job.name} --auto-update on).")
        elif result["latest"] != result["tag"]:
            print(f"{job.name}: {result['latest']} is available (installed: {result['tag'] or 'none'})")
        else:
            print(f"{job.name}: up to date ({result['tag']})")
    if failed:
        raise JobError(f"{failed} job(s) could not be updated.")


def cmd_tick(args: argparse.Namespace) -> None:
    from . import releases
    for line in releases.tick():
        print(line)


def cmd_github_token(args: argparse.Namespace) -> None:
    from . import releases
    if args.clear:
        releases.set_token(None)
        print("Removed the saved GitHub token.")
        return
    token = getpass.getpass("GitHub token (input hidden): ").strip()
    if not token:
        raise JobError("No token entered.")
    releases.set_token(token)
    print(f"Saved to {releases.TOKEN_FILE} (readable only by you).")


# ---- LAN control panel -----------------------------------------------------

def _print_urls(cfg: dict) -> None:
    from . import web
    print("Open one of these from a phone or computer on the same network:")
    for url in web.urls(cfg):
        print(f"  {url}")


def cmd_web(args: argparse.Namespace) -> None:
    from . import web
    with core.locked():
        cfg = web.load_config()
    action = args.action

    if action == "run":
        if args.port:
            cfg["port"] = args.port
        if args.bind:
            cfg["bind"] = args.bind
        web.serve(cfg)
        return

    if action == "enable":
        new_password = None
        if args.port:
            cfg["port"] = args.port
        if args.bind:
            cfg["bind"] = args.bind
        if args.allow_edit is not None:
            cfg["allow_edit"] = args.allow_edit
        if args.lan_only is not None:
            cfg["lan_only"] = args.lan_only
        if args.boot is not None:
            cfg["on_boot"] = args.boot
        if not cfg.get("password_hash"):
            new_password = web.generate_password()
            web.set_password(cfg, new_password)
        if web.port_owner(cfg) == "other":
            raise JobError(
                f"Port {cfg['port']} is already used by another program on this machine, so the "
                "panel cannot use it.\n"
                f"Pick a free one:  autolaunch web enable --port {web.free_port(cfg, cfg['port'] + 1)}\n"
                f"See what holds it: ss -ltnp | grep :{cfg['port']}")
        web.save_config(cfg)
        warning = web.enable_service(on_boot=cfg["on_boot"])
        for _ in range(20):  # give systemd a moment, then make sure it really answers
            if web.port_owner(cfg) == "ours":
                break
            time.sleep(0.25)
        else:
            raise JobError(
                "The panel was enabled but is not answering. Look at why with:\n"
                f"  journalctl --user -u {core.WEB_UNIT} -n 20 --no-pager")
        print(f"LAN control panel is on (port {cfg['port']}) and "
              + ("starts on every boot." if cfg["on_boot"]
                 else "does NOT start on boot (change with: autolaunch web enable --boot)."))
        _print_urls(cfg)
        if new_password:
            print(f"\nPassword: {new_password}")
            print("It is not shown again. Change it with: autolaunch web password")
        print("\nJobs can be " + ("added, edited and removed, and settings changed,"
              if cfg["allow_edit"] else "started, stopped and updated, but not added or edited")
              + " from the panel" + (" (restrict with --no-allow-edit)." if cfg["allow_edit"]
                                     else " (allow with --allow-edit)."))
        print(f"If a firewall is active: sudo ufw allow {cfg['port']}/tcp")
        if warning:
            print(f"WARNING: {warning}", file=sys.stderr)
        return

    if action == "disable":
        web.disable_service()
        print("LAN control panel is off.")
        return

    if action == "password":
        if args.generate:
            password = web.generate_password()
        else:
            password = getpass.getpass("New panel password (min 8 characters): ")
            if password != getpass.getpass("Repeat: "):
                raise JobError("The two passwords differ.")
        web.set_password(cfg, password)
        web.save_config(cfg)
        if args.generate:
            print(f"Password: {password}")
        print("Password changed. Every device has to sign in again.")
        if web.service_active():
            core._systemctl("restart", core.WEB_UNIT)
        return

    # status
    installed = (core.SYSTEMD_USER_DIR / core.WEB_UNIT).is_file()
    if not installed:
        print("LAN control panel is off. Turn it on with: autolaunch web enable")
        return
    owner = web.port_owner(cfg)
    print(f"LAN control panel: {'running' if owner == 'ours' else 'NOT running'} "
          f"(port {cfg['port']}, bind {cfg['bind']})")
    if owner == "other":
        print(f"  Another program is using port {cfg['port']} — that is what a browser reaches.\n"
              f"  Move the panel: autolaunch web enable --port {web.free_port(cfg, cfg['port'] + 1)}")
    on_boot = web.service_on_boot()
    print(f"Starts on boot:                 {'yes' if on_boot else 'no (autolaunch web enable --boot)'}")
    if on_boot and core.linger_enabled() is False:
        print(f"  ...but only after you log in. Fix: {core.linger_fix_command()}")
    print(f"Add/edit/remove from the panel: "
          + ("allowed" if cfg["allow_edit"] else "not allowed (autolaunch web enable --allow-edit)"))
    print(f"Only local-network devices:     {'yes' if cfg['lan_only'] else 'no'}")
    _print_urls(cfg)


def cmd_gui(args: argparse.Namespace) -> None:
    from . import gui
    gui.main()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="autolaunch",
        description="Run Python scripts on boot on Ubuntu (systemd user services).",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    add = sub.add_parser(
        "add", help="register a Python script (local file or GitHub release) to run on boot")
    add.add_argument("script", help="path to the .py file (with --repo: path inside the release)")
    add.add_argument("-n", "--name", help="job name (default: script filename)")
    add.add_argument("--python", help=f"interpreter to use (default: {core.default_python()})")
    add.add_argument("--script-args", help="arguments passed to the script", default="")
    add.add_argument("--workdir", help="working directory (default: script's directory)")
    add.add_argument("--no-restart", action="store_true", help="don't restart the script if it exits/crashes")
    add.add_argument("--restart-delay", type=int, default=5, metavar="SEC", help="seconds between restarts (default 5)")
    add.add_argument("--wait-for-network", action="store_true", help="wait for wifi/network before starting")
    add.add_argument("--network-timeout", type=int, default=90, metavar="SEC", help="max seconds to wait for network (default 90)")
    add.add_argument("--delay", type=int, default=0, metavar="SEC", help="extra delay before starting")
    add.add_argument("--env", action="append", default=[], metavar="KEY=VAL", help="environment variable (repeatable)")
    add.add_argument("--no-log-file", action="store_true",
                     help="don't write a log file (output goes to journald only)")
    gh = add.add_argument_group("GitHub release source")
    gh.add_argument("--repo", metavar="OWNER/NAME",
                    help="download the script from this repo's latest release and keep it updated")
    gh.add_argument("--asset", metavar="PATTERN",
                    help="release asset to download, e.g. 'app-*.zip' (default: the source code)")
    gh.add_argument("--prerelease", action="store_true", help="also follow pre-releases")
    gh.add_argument("--no-auto-update", action="store_true",
                    help="don't install new releases automatically")
    gh.add_argument("--update-cmd", metavar="CMD",
                    help="shell command run inside each new release before it goes live "
                         "(e.g. 'pip install -r requirements.txt')")
    add.add_argument("--no-enable", action="store_true", help="register only, don't enable on boot")
    add.add_argument("--start", action="store_true", help="also start the job right now")
    add.add_argument("--force", action="store_true", help="overwrite an existing job with the same name")
    add.set_defaults(func=cmd_add)

    edit = sub.add_parser("edit", help="change settings of an existing job")
    edit.add_argument("name")
    edit.add_argument("--script")
    edit.add_argument("--python")
    edit.add_argument("--script-args")
    edit.add_argument("--workdir")
    edit.add_argument("--restart", choices=("on", "off"))
    edit.add_argument("--restart-delay", type=int, metavar="SEC")
    edit.add_argument("--wait-for-network", choices=("on", "off"))
    edit.add_argument("--network-timeout", type=int, metavar="SEC")
    edit.add_argument("--delay", type=int, metavar="SEC")
    edit.add_argument("--env", action="append", default=[], metavar="KEY=VAL")
    edit.add_argument("--unset-env", action="append", default=[], metavar="KEY")
    edit.add_argument("--log-file", choices=("on", "off"))
    edit.add_argument("--repo", metavar="OWNER/NAME", help="GitHub repo ('' to detach)")
    edit.add_argument("--asset", metavar="PATTERN")
    edit.add_argument("--prerelease", choices=("on", "off"))
    edit.add_argument("--auto-update", choices=("on", "off"))
    edit.add_argument("--update-cmd", metavar="CMD")
    edit.set_defaults(func=cmd_edit)

    rename = sub.add_parser("rename", help="rename a job (keeps its settings, log and running state)")
    rename.add_argument("name", help="current job name")
    rename.add_argument("new_name", help="new job name")
    rename.set_defaults(func=cmd_rename)

    for name, help_text, func in (
        ("remove", "stop, disable and delete a job", cmd_remove),
        ("status", "show detailed status of a job", cmd_status),
        ("enable", "start the job on every boot", _simple(core.enable_job)),
        ("disable", "don't start the job on boot (config is kept)", _simple(core.disable_job)),
        ("start", "start the job now", _simple(core.start_job)),
        ("stop", "stop the job now", _simple(core.stop_job)),
        ("restart", "restart the job now", _simple(core.restart_job)),
    ):
        sp = sub.add_parser(name, help=help_text)
        sp.add_argument("name")
        sp.set_defaults(func=func)

    logs = sub.add_parser("logs", help="show a job's output (log file or journald)")
    logs.add_argument("name")
    logs.add_argument("-n", "--lines", type=int, default=50)
    logs.add_argument("-f", "--follow", action="store_true", help="stream logs live")
    logs.add_argument("--journal", action="store_true",
                      help="read journald instead of the log file (includes start/stop/restart events)")
    logs.add_argument("--clear", action="store_true", help="empty the job's log file")
    logs.set_defaults(func=cmd_logs)

    upd = sub.add_parser("update", help="check GitHub for new releases and install them")
    upd.add_argument("name", nargs="?", help="job name (default: every release job)")
    upd.add_argument("--all", action="store_true", help="every job linked to a GitHub repo")
    upd.add_argument("--check", action="store_true", help="only report, don't install")
    upd.add_argument("--force", action="store_true", help="download again even if up to date")
    upd.add_argument("--tag", help="install this release tag and stop auto-updating (pin)")
    upd.add_argument("--rollback", action="store_true", help="switch back to the previous release")
    upd.add_argument("--interval", type=int, metavar="MIN",
                     help="how often the background check runs (default 30)")
    upd.add_argument("--on-start", action="store_true", help=argparse.SUPPRESS)
    upd.set_defaults(func=cmd_update)

    sub.add_parser("tick").set_defaults(func=cmd_tick)  # run by the systemd timer

    tok = sub.add_parser("github-token", help="save a GitHub token (private repos, higher rate limit)")
    tok.add_argument("--clear", action="store_true", help="remove the saved token")
    tok.set_defaults(func=cmd_github_token)

    web = sub.add_parser("web", help="control panel for phones/computers on your network")
    web.add_argument("action", nargs="?", default="status",
                     choices=("enable", "disable", "status", "password", "run"))
    web.add_argument("--port", type=int, help="TCP port (default 8765)")
    web.add_argument("--bind", metavar="ADDR", help="address to listen on (default 0.0.0.0 = all)")
    web.add_argument("--allow-edit", action=argparse.BooleanOptionalAction, default=None,
                     help="let the panel add/edit/remove jobs and change settings (on by default)")
    web.add_argument("--lan-only", action=argparse.BooleanOptionalAction, default=None,
                     help="refuse devices outside private networks (on by default)")
    web.add_argument("--boot", action=argparse.BooleanOptionalAction, default=None,
                     help="start the panel on every boot (on by default)")
    web.add_argument("--generate", action="store_true", help="with 'password': generate a random one")
    web.set_defaults(func=cmd_web)

    prt = sub.add_parser("ports", help="show the network ports in use on this machine, and by which job")
    prt.add_argument("--jobs", action="store_true", help="only ports used by AutoLaunch jobs")
    prt.set_defaults(func=cmd_ports)

    sub.add_parser("list", help="list all jobs and their status").set_defaults(func=cmd_list)
    sub.add_parser("apply", help="regenerate all systemd unit files from the config").set_defaults(func=cmd_apply)
    sub.add_parser("gui", help="open the graphical interface").set_defaults(func=cmd_gui)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        for message in core.migrate():
            print(message, file=sys.stderr)
        args.func(args)
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:  # e.g. `autolaunch list | head`
        try:
            sys.stdout.close()
        except OSError:
            pass
        return 0
    except JobError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
