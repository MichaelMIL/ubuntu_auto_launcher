# AutoLaunch — run Python scripts on boot on Ubuntu

A small CLI + GUI + phone-friendly web panel that registers Python scripts as
**systemd user services**, so they:

- start automatically on boot (even before you log in, via lingering),
- optionally **auto-restart** when they crash or exit,
- optionally **wait for wifi/network** before starting,
- optionally start after an extra **delay**,
- write their output to a **per-job log file** (and systemd events to journald),
- can be **pulled from a GitHub repo's releases** and updated automatically when a
  new release is published,
- can be **controlled from your phone** or any other device on your network.

No root needed, no third-party dependencies — systemd does the heavy lifting.

## Install

```bash
pipx install .              # gives you `autolaunch` and `autolaunch-gui`
# (or `pip install --user .` on systems where pip still allows that)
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
autolaunch ports                # every port in use on this machine, and by which job
autolaunch gui                  # open the GUI
```

## Scripts from GitHub releases

Point a job at a repository instead of a local file. AutoLaunch downloads the
latest release, runs the script from it, and switches to new releases as they
are published.

```bash
# run main.py from the latest release of owner/repo, and keep it up to date
autolaunch add main.py --repo owner/repo --start

# a release asset instead of the source code, plus a setup step per release
autolaunch add src/app.py --repo https://github.com/owner/repo -n myapp \
    --asset 'myapp-*.zip' \
    --update-cmd '~/venvs/app/bin/pip install -r requirements.txt'

# --prerelease       follow pre-releases too
# --no-auto-update   only update when you say so

autolaunch update                 # check every release job now, install what's new
autolaunch update myapp --check   # only report
autolaunch update myapp --tag v1.2.0   # pin to a release (turns auto-update off)
autolaunch update myapp --rollback     # back to the previous release
autolaunch update --interval 15   # background check every 15 min (default 30)
autolaunch github-token           # for private repos / a higher API rate limit
```

How an update goes: the new release is downloaded and unpacked next to the
running one, the script is checked to exist in it, `--update-cmd` runs inside
it, and only then the job is switched over and restarted. If any step fails the
old release keeps running and the error shows up in `autolaunch status`. The
previous release stays on disk for `--rollback`.

- Without `--asset` the release's source code is used. With it, `.zip` and
  `.tar.*` assets are unpacked; any other file (e.g. a single `app.py`) is used as is.
- Releases live in `~/.local/share/ubuntu-auto-launcher/releases/<job>/`, with
  `current` pointing at the active one. Each update is a fresh directory, so let
  your script keep its data elsewhere (set `--workdir`).
- A systemd timer checks for releases; the job also checks once on every start
  and still starts with what it has if GitHub can't be reached.

## Control from your phone (LAN panel)

```bash
autolaunch web enable            # start the panel now and on every boot
```

This prints the addresses to open (e.g. `http://192.168.1.50:8765`) and a
generated password — shown once. From the panel you can:

- see what is running or crashed, start / stop / restart jobs, read live logs,
- turn start-on-boot on and off per job,
- check for, install or roll back GitHub releases,
- add, edit, rename and remove jobs (every option the CLI has),
- see which network ports each job uses (tap one to open it) and, in Settings,
  every port in use on the machine,
- open **Settings** to change the release-check interval, the GitHub token, the
  panel's port, whether it starts on boot, and the panel password.

```bash
autolaunch web status            # addresses, whether it is running
autolaunch web password          # set a new password (signs every device out)
autolaunch web enable --port 9000
autolaunch web enable --no-boot      # run it now, but don't start it on boot
autolaunch web enable --no-allow-edit   # panel may only start/stop/update, not change anything
autolaunch web disable
```

Things to know:

- **Anyone with the panel password can run any command as your user**, because
  they can add a job. Keep the password to yourself. To make the panel
  control-only (start / stop / update, no adding, editing or settings), run
  `autolaunch web enable --no-allow-edit`, or untick it in Settings — it can
  then only be switched back on from the machine.
- The panel speaks plain HTTP: fine on your home network, not something to
  expose to the internet or use on public wifi. It refuses devices outside
  private address ranges; if you reach the machine over a VPN with other
  addresses (e.g. Tailscale), use `--no-lan-only`.
- Wrong passwords are rate-limited, and sessions last 30 days per device.
- If the page doesn't load, the firewall is the usual cause: `sudo ufw allow 8765/tcp`.
- If the page shows something that isn't AutoLaunch, another program already
  uses that port — `autolaunch web status` says so; move the panel with
  `autolaunch web enable --port 8770`.

## GUI

```bash
autolaunch-gui        # or: autolaunch gui, or: python3 -m autolauncher.gui
```

Job list with live status (green = running, red = failed), Add/Edit dialog with
all the options (interpreter, arguments, env vars, auto-restart, wait-for-network,
delays, GitHub release source), Rename, start/stop/enable/disable buttons, an
Update button for release jobs, and a live log viewer.

## Upgrading from an older version

```bash
git pull                     # running from the checkout: that's all
pipx install --force .       # only if you installed it with pipx / pip
```

Your jobs, their settings and their start-on-boot state are kept. The first
`autolaunch` command (or opening the GUI) after the upgrade regenerates the
unit files and installs the update timer by itself, and says so once. Running
jobs are not interrupted — they pick up the regenerated unit at their next
start. Until you run that first command, everything keeps working as before.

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
editing it by hand, restoring a backup, or upgrading/moving AutoLaunch itself).

## Notes

- Jobs run as *your user*, with your home directory available — ideal for
  personal scripts, bots, and small servers. They don't get a display by
  default; for GUI scripts add `--env DISPLAY=:0` (X11) and expect them to
  start only once the session is up.
- Script output lands in `~/.config/ubuntu-auto-launcher/logs/<name>.log`
  (plain files — `tail -f` works). Output is unbuffered (`PYTHONUNBUFFERED=1`),
  so `print()` shows up immediately. systemd's own events stay in journald:
  `journalctl --user -u autolaunch-<name>`. Log files are trimmed to their
  newest 1 MB once they pass 5 MB; clear one with `autolaunch logs <name> --clear`.
- Script arguments are passed literally (quotes work as in a shell); `$VAR`
  and `${VAR}` are filled in by systemd from the job's environment.

## Development

```bash
python3 -m unittest discover -s tests -v   # no systemd or network needed
```
