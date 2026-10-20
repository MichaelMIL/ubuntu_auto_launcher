# AutoLaunch — run Python scripts on boot on Ubuntu

A small CLI + GUI tool that registers Python scripts as **systemd user services**, so they:

- start automatically on boot (even before you log in, via lingering),
- optionally **auto-restart** when they crash or exit,
- optionally **wait for wifi/network** before starting,
- optionally start after an extra **delay**,
- write their output to a **per-job log file** (and systemd events to journald).

No root needed, no daemon of its own — systemd does the heavy lifting.

## Install

```bash
pip install --user .        # gives you `autolaunch` and `autolaunch-gui`
# or run without installing:
chmod +x autolaunch         # needed once if the file was copied without permissions
./autolaunch --help         # (or: python3 autolaunch --help)

# Never run it with sudo — it manages *your* user's systemd services.
```

## CLI

```bash
# register a script: enabled on boot, auto-restart on crash, waits for wifi
autolaunch add ~/bots/scraper.py --wait-for-network --start

# more options
autolaunch add app.py -n myapp \
    --python ~/venvs/app/bin/python \
    --script-args "--port 8080" \
    --workdir ~/apps \
    --restart-delay 10 \
    --network-timeout 120 \
    --delay 15 \
    --env API_KEY=abc --env DEBUG=1

autolaunch list                 # all jobs + live status
autolaunch status myapp
autolaunch logs myapp           # script output (last 50 lines of the log file)
autolaunch logs myapp -f        # stream live
autolaunch logs myapp --journal # systemd events: started / crashed / restart scheduled
autolaunch logs myapp --clear   # empty the log file
autolaunch stop|start|restart myapp
autolaunch edit myapp --wait-for-network on --restart off
autolaunch rename myapp newname # keep settings, log and running state
autolaunch disable myapp        # keep the job, don't run on boot
autolaunch remove myapp         # stop + delete
autolaunch gui                  # open the GUI
```

## GUI

```bash
autolaunch-gui        # or: autolaunch gui, or: python3 -m autolauncher.gui
```

Job list with live status (green = running, red = failed), Add/Edit dialog with
all the options (interpreter, arguments, env vars, auto-restart, wait-for-network,
delays), Rename, start/stop/enable/disable buttons, and a live log viewer.

## How it works

Each job becomes `~/.config/systemd/user/autolaunch-<name>.service`:

- **Auto-restart** → `Restart=always` + `RestartSec=<delay>`
- **Wait for network** → an `ExecStartPre` helper that polls `nm-online`
  (NetworkManager) and falls back to checking for a default route, until
  the timeout expires
- **Start delay** → `ExecStartPre=/bin/sleep <n>`
- **On boot before login** → `loginctl enable-linger` (enabled automatically;
  if it fails you'll get the exact `sudo` command to run)

Job definitions live in `~/.config/ubuntu-auto-launcher/jobs.json`.
`autolaunch apply` regenerates all unit files from that config (e.g. after
editing it by hand or restoring a backup).

## Notes

- Jobs run as *your user*, with your home directory available — ideal for
  personal scripts, bots, and small servers. They don't get a display by
  default; for GUI scripts add `--env DISPLAY=:0` (X11) and expect them to
  start only once the session is up.
- Script output lands in `~/.config/ubuntu-auto-launcher/logs/<name>.log`
  (plain files — `tail -f` works). Output is unbuffered (`PYTHONUNBUFFERED=1`),
  so `print()` shows up immediately. systemd's own events stay in journald:
  `journalctl --user -u autolaunch-<name>`. Log files grow unbounded; clear
  them with `autolaunch logs <name> --clear` or wire them into logrotate.
