"""Command-line interface for ubuntu-auto-launcher."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__, core
from .core import Job, JobError


def _get_job(name: str) -> Job:
    jobs = core.load_jobs()
    if name not in jobs:
        known = ", ".join(sorted(jobs)) or "(none)"
        raise JobError(f"No job named {name!r}. Known jobs: {known}")
    return jobs[name]


def _parse_env(pairs: list[str]) -> dict:
    env = {}
    for pair in pairs:
        if "=" not in pair:
            raise JobError(f"Bad --env value {pair!r}, expected KEY=VALUE")
        key, value = pair.split("=", 1)
        env[key] = value
    return env


def cmd_add(args: argparse.Namespace) -> None:
    jobs = core.load_jobs()
    name = args.name or Path(args.script).stem.replace(".", "-")
    if name in jobs and not args.force:
        raise JobError(f"Job {name!r} already exists. Use --force to overwrite, or 'edit'.")
    job = Job(
        name=name,
        script=str(Path(args.script).expanduser().resolve()),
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
    )
    job.validate()
    jobs[name] = job
    core.save_jobs(jobs)
    core.write_unit(job)
    print(f"Added job '{name}' ({job.script})")
    if not args.no_enable:
        core.enable_job(job)
        warning = core.ensure_linger()
        print(f"Enabled on boot as {job.unit_name}")
        if warning:
            print(f"WARNING: {warning}", file=sys.stderr)
    else:
        print("Not enabled on boot (use 'autolaunch enable' later).")
    if args.start:
        core.start_job(job)
        print("Started.")


def cmd_edit(args: argparse.Namespace) -> None:
    job = _get_job(args.name)
    if args.script:
        job.script = str(Path(args.script).expanduser().resolve())
    if args.python:
        job.python = args.python
    if args.script_args is not None:
        job.args = args.script_args
    if args.workdir is not None:
        job.workdir = args.workdir
    if args.restart is not None:
        job.auto_restart = args.restart == "on"
    if args.restart_delay is not None:
        job.restart_delay = args.restart_delay
    if args.wait_for_network is not None:
        job.wait_for_network = args.wait_for_network == "on"
    if args.network_timeout is not None:
        job.network_timeout = args.network_timeout
    if args.delay is not None:
        job.start_delay = args.delay
    if args.env:
        job.env.update(_parse_env(args.env))
    if args.log_file is not None:
        job.log_to_file = args.log_file == "on"
    job.validate()
    jobs = core.load_jobs()
    jobs[job.name] = job
    core.save_jobs(jobs)
    core.write_unit(job)
    print(f"Updated job '{job.name}'. Restart it to apply: autolaunch restart {job.name}")


def cmd_remove(args: argparse.Namespace) -> None:
    job = _get_job(args.name)
    core.remove_unit(job)
    jobs = core.load_jobs()
    del jobs[job.name]
    core.save_jobs(jobs)
    print(f"Removed job '{job.name}' (stopped and disabled).")


def cmd_rename(args: argparse.Namespace) -> None:
    job = _get_job(args.name)
    new_job = core.rename_job(job, args.new_name)
    print(f"Renamed job '{job.name}' -> '{new_job.name}' (unit: {new_job.unit_name}).")


def cmd_list(args: argparse.Namespace) -> None:
    jobs = core.load_jobs()
    if not jobs:
        print("No jobs configured. Add one with: autolaunch add <script.py>")
        return
    rows = []
    for name in sorted(jobs):
        job = jobs[name]
        st = core.job_status(job)
        state = st["active"] + (f" ({st['sub']})" if st["sub"] and st["sub"] != st["active"] else "")
        rows.append((
            name,
            state,
            "yes" if st["enabled"] else "no",
            "yes" if job.auto_restart else "no",
            "yes" if job.wait_for_network else "no",
            job.script,
        ))
    headers = ("NAME", "STATUS", "ON BOOT", "RESTART", "WAIT-NET", "SCRIPT")
    widths = [max(len(headers[i]), *(len(r[i]) for r in rows)) for i in range(len(headers))]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    print(fmt.format(*headers))
    for row in rows:
        print(fmt.format(*row))


def cmd_status(args: argparse.Namespace) -> None:
    job = _get_job(args.name)
    st = core.job_status(job)
    print(f"Job:        {job.name}")
    print(f"Script:     {job.python} {job.script} {job.args}".rstrip())
    print(f"Unit:       {job.unit_name}")
    print(f"Active:     {st['active']} ({st['sub']})  pid={st['pid']}")
    print(f"On boot:    {'yes' if st['enabled'] else 'no'}")
    print(f"Restart:    {'always, %ss delay' % job.restart_delay if job.auto_restart else 'no'}")
    print(f"Wait net:   {'yes, %ss timeout' % job.network_timeout if job.wait_for_network else 'no'}")
    if job.start_delay:
        print(f"Delay:      {job.start_delay}s after boot")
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


def cmd_apply(args: argparse.Namespace) -> None:
    jobs = core.load_jobs()
    for job in jobs.values():
        core.write_unit(job)
    print(f"Regenerated {len(jobs)} unit file(s).")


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

    add = sub.add_parser("add", help="register a Python script to run on boot")
    add.add_argument("script", help="path to the .py file")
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
    edit.add_argument("--log-file", choices=("on", "off"))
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

    sub.add_parser("list", help="list all jobs and their status").set_defaults(func=cmd_list)
    sub.add_parser("apply", help="regenerate all systemd unit files from the config").set_defaults(func=cmd_apply)
    sub.add_parser("gui", help="open the graphical interface").set_defaults(func=cmd_gui)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except JobError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
