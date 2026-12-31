"""LAN control panel: a small password-protected web server (stdlib only).

Open http://<this-machine>:8765 from a phone or laptop on the same network.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import socket
import subprocess
import threading
import time
from dataclasses import asdict, fields
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from . import __version__, core, ports, releases
from .core import Job, JobError

WEB_FILE = core.CONFIG_DIR / "web.json"
UI_FILE = Path(__file__).with_name("web_ui.html")
DEFAULT_PORT = 8765
COOKIE = "autolaunch_session"
SESSION_SECONDS = 30 * 24 * 3600
PBKDF2_ROUNDS = 200_000
MAX_BODY = 64 * 1024

# fields a client may set when adding/editing a job (never: name on edit)
_EDITABLE = {f.name for f in fields(Job)} - {"name"}


# ---- configuration ---------------------------------------------------------

def load_config() -> dict:
    cfg = core.read_json(WEB_FILE, {})
    cfg = cfg if isinstance(cfg, dict) else {}
    if cfg.get("password_hash") and cfg.get("config_version", 1) < 2:
        # 1.1.0 stored "allow_edit": false as its default; managing jobs and
        # settings from the panel is now on unless switched off on purpose.
        cfg["allow_edit"] = True
    cfg["config_version"] = 2
    cfg.setdefault("port", DEFAULT_PORT)
    cfg.setdefault("bind", "0.0.0.0")
    cfg.setdefault("allow_edit", True)
    cfg.setdefault("lan_only", True)
    cfg.setdefault("on_boot", True)
    return cfg


def save_config(cfg: dict) -> None:
    core.write_atomic(WEB_FILE, json.dumps(cfg, indent=2) + "\n", 0o600)
    WEB_FILE.chmod(0o600)


def _hash(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ROUNDS).hex()


def set_password(cfg: dict, password: str) -> None:
    """Store a new password. Rotating the secret signs every device out."""
    if len(password) < 8:
        raise JobError("The password must be at least 8 characters long.")
    salt = secrets.token_bytes(16)
    cfg["salt"] = salt.hex()
    cfg["password_hash"] = _hash(password, salt)
    cfg["secret"] = secrets.token_hex(32)


def generate_password() -> str:
    # 4 groups of 4, no look-alike characters: easy to type on a phone
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    return "-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(4))


def check_password(cfg: dict, password: str) -> bool:
    if not cfg.get("password_hash") or not cfg.get("salt"):
        return False
    return hmac.compare_digest(_hash(password, bytes.fromhex(cfg["salt"])), cfg["password_hash"])


def _sign(cfg: dict, expires: int) -> str:
    return hmac.new(bytes.fromhex(cfg["secret"]), str(expires).encode(), hashlib.sha256).hexdigest()


def make_session(cfg: dict) -> str:
    expires = int(time.time()) + SESSION_SECONDS
    return f"{expires}.{_sign(cfg, expires)}"


def valid_session(cfg: dict, token: str) -> bool:
    expires, _, sig = token.partition(".")
    if not expires.isdigit() or not cfg.get("secret"):
        return False
    return int(expires) > time.time() and hmac.compare_digest(sig, _sign(cfg, int(expires)))


def lan_addresses() -> list[str]:
    """IPv4 addresses other devices on the LAN can use to reach this machine."""
    found = []
    try:  # the address used for the default route — no packet is sent
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("10.255.255.255", 1))
            found.append(sock.getsockname()[0])
    except OSError:
        pass
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=5).stdout
        found += [a for a in out.split() if ":" not in a]
    except (OSError, subprocess.SubprocessError):
        pass
    unique = []
    for addr in found:
        if addr not in unique and not addr.startswith("127."):
            unique.append(addr)
    return unique


def urls(cfg: dict) -> list[str]:
    port = cfg["port"]
    if cfg["bind"] not in ("0.0.0.0", "::", ""):
        return [f"http://{cfg['bind']}:{port}"]
    result = [f"http://{addr}:{port}" for addr in lan_addresses()]
    host = socket.gethostname()
    if host and "." not in host:
        result.append(f"http://{host}.local:{port}")
    return result or [f"http://localhost:{port}"]


def port_owner(cfg: dict) -> str:
    """Who answers on the panel's port: 'free', 'ours' or 'other' (another program)."""
    import http.client
    host = cfg["bind"] if cfg["bind"] not in ("0.0.0.0", "::", "") else "127.0.0.1"
    conn = http.client.HTTPConnection(host, int(cfg["port"]), timeout=3)
    try:
        conn.request("HEAD", "/")
        server = conn.getresponse().getheader("Server", "")
    except ConnectionRefusedError:
        return "free"
    except (OSError, http.client.HTTPException):
        return "other"  # something holds the port but is not our panel
    finally:
        conn.close()
    return "ours" if server.startswith("AutoLaunch/") else "other"


def free_port(cfg: dict, start: int) -> int:
    for port in range(start, start + 50):
        if port_owner(dict(cfg, port=port)) == "free":
            return port
    return start


# ---- systemd service -------------------------------------------------------

def render_unit() -> str:
    return "\n".join([
        "# Generated by ubuntu-auto-launcher — do not edit by hand.",
        "[Unit]",
        "Description=AutoLaunch: LAN control panel",
        "StartLimitIntervalSec=0",
        "",
        "[Service]",
        "Type=simple",
        "Environment=PYTHONUNBUFFERED=1",
        f"ExecStart={core.self_command()} web run",
        "Restart=always",
        "RestartSec=5",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ])


def enable_service(on_boot: bool = True) -> str | None:
    """Start the panel now; `on_boot` decides whether it also starts at boot."""
    if core._write_unit_file(core.WEB_UNIT, render_unit()):
        core._systemctl("daemon-reload")
    if on_boot:
        core._systemctl("enable", core.WEB_UNIT)
    else:
        core._systemctl("disable", core.WEB_UNIT, check=False)
    core._systemctl("restart", core.WEB_UNIT)
    return core.ensure_linger() if on_boot else None


def migrate_service() -> str:
    """After an upgrade: store the config in its current form and restart the
    panel so it runs the new code."""
    with core.locked():
        save_config(load_config())
    if core._write_unit_file(core.WEB_UNIT, render_unit()):
        core._systemctl("daemon-reload")
    core._systemctl("try-restart", core.WEB_UNIT, check=False)
    return "The LAN panel was restarted so it runs the new version."


def service_on_boot() -> bool:
    return core._systemctl("is-enabled", core.WEB_UNIT, check=False).stdout.strip() == "enabled"


_boot_cache = (0.0, None)


def boot_info() -> dict:
    """Whether boot-start can work at all (cached: asked on every poll)."""
    global _boot_cache
    if time.time() - _boot_cache[0] > 60:
        _boot_cache = (time.time(), core.linger_enabled())
    return {"before_login": _boot_cache[1], "fix": core.linger_fix_command()}


def disable_service() -> None:
    core._systemctl("disable", "--now", core.WEB_UNIT, check=False)
    (core.SYSTEMD_USER_DIR / core.WEB_UNIT).unlink(missing_ok=True)
    core._systemctl("daemon-reload", check=False)


def service_active() -> bool:
    proc = core._systemctl("is-active", core.WEB_UNIT, check=False)
    return proc.stdout.strip() == "active"


# ---- request handling ------------------------------------------------------

class _Throttle:
    """Slow down password guessing: lock an address out after repeated failures."""

    def __init__(self):
        self._lock = threading.Lock()
        self._fails: dict[str, tuple[int, float]] = {}

    def wait_seconds(self, addr: str) -> int:
        with self._lock:
            count, until = self._fails.get(addr, (0, 0.0))
            return max(0, int(until - time.time()) + 1) if until > time.time() else 0

    def failed(self, addr: str) -> None:
        with self._lock:
            count = self._fails.get(addr, (0, 0.0))[0] + 1
            delay = min(900, 30 * 2 ** (count - 5)) if count >= 5 else 0
            self._fails[addr] = (count, time.time() + delay)
            if len(self._fails) > 2000:
                self._fails.clear()

    def succeeded(self, addr: str) -> None:
        with self._lock:
            self._fails.pop(addr, None)


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def job_view(job: Job, status: dict, include_config: bool, job_ports: list | None = None) -> dict:
    view = {
        "ports": job_ports or [],
        "name": job.name,
        "script": job.script,
        "status": status,
        "auto_restart": job.auto_restart,
        "wait_for_network": job.wait_for_network,
        "log_to_file": job.log_to_file,
        "release": releases.release_info(job),
    }
    if include_config:  # env may hold secrets: only for panels allowed to edit
        view["config"] = asdict(job)
    return view


def _job_from_payload(payload: dict, base: Job | None, name: str) -> Job:
    data = asdict(base) if base else {"name": name, "script": "", "python": core.default_python()}
    for key, value in payload.items():
        if key not in _EDITABLE:
            continue
        current = getattr(Job, key, None) if key != "env" else {}
        if key == "env":
            if not isinstance(value, dict):
                raise ApiError(400, "env must be an object of KEY: value pairs.")
            value = {str(k): str(v) for k, v in value.items()}
        elif isinstance(current, bool):
            value = bool(value)
        elif isinstance(current, int):
            try:
                value = int(value)
            except (TypeError, ValueError):
                raise ApiError(400, f"{key} must be a number.")
        else:
            value = str(value).strip()
        data[key] = value
    data["name"] = name
    data["repo"] = core.normalize_repo(data.get("repo", ""))
    if not data.get("python"):
        data["python"] = core.default_python()
    if data["script"] and not data["repo"]:
        data["script"] = str(Path(data["script"]).expanduser())
    return Job(**data)


class Handler(BaseHTTPRequestHandler):
    server_version = "AutoLaunch/" + __version__
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 60

    # -- plumbing --

    def log_message(self, fmt, *args):  # journald gets a compact access log
        if self.server.quiet:
            return
        print(f"{self.client_address[0]} {fmt % args}", flush=True)

    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, data, extra: dict | None = None):
        self._send(status, json.dumps(data).encode(), "application/json", extra)

    def _client(self) -> str:
        return self.client_address[0]

    def _client_allowed(self) -> bool:
        if not self.server.cfg.get("lan_only", True):
            return True
        try:
            addr = ipaddress.ip_address(self._client().split("%")[0])
        except ValueError:
            return False
        if getattr(addr, "ipv4_mapped", None):
            addr = addr.ipv4_mapped
        return addr.is_private or addr.is_loopback or addr.is_link_local

    def _authed(self) -> bool:
        for part in self.headers.get("Cookie", "").split(";"):
            key, _, value = part.strip().partition("=")
            if key == COOKIE and valid_session(self.server.cfg, value):
                return True
        return False

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "Bad Content-Length.")
        if length > MAX_BODY:
            self.close_connection = True
            raise ApiError(413, "Request too large.")
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            raise ApiError(400, "The request body is not valid JSON.")
        if not isinstance(data, dict):
            raise ApiError(400, "The request body must be a JSON object.")
        return data

    def _check_origin(self):
        """Block cross-site requests: browsers can't add this header cross-origin
        without a CORS preflight, which this server never grants."""
        if self.headers.get("X-AutoLaunch") != "1":
            raise ApiError(403, "Missing X-AutoLaunch header.")
        origin = self.headers.get("Origin")
        if origin and urlsplit(origin).netloc != self.headers.get("Host", ""):
            raise ApiError(403, "Cross-origin request refused.")

    def _dispatch(self, method: str):
        try:
            if not self._client_allowed():
                raise ApiError(403, "This panel only answers devices on the local network.")
            url = urlsplit(self.path)
            path = [unquote(p) for p in url.path.split("/") if p]
            query = parse_qs(url.query)
            if method in ("GET", "HEAD") and not path:
                return self._page()
            if not path or path[0] != "api":
                raise ApiError(404, "Not found.")
            if method not in ("GET", "HEAD"):
                self._check_origin()
            body = self._body() if method in ("POST", "PUT") else {}
            if path == ["api", "login"] and method == "POST":
                return self._login(body)
            if not self._authed():
                raise ApiError(401, "Sign in first.")
            self._route(method, path[1:], query, body)
        except ApiError as exc:
            self._json(exc.status, {"error": str(exc)})
        except JobError as exc:
            self._json(400, {"error": str(exc)})
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as exc:  # keep the server alive, tell the client
            print(f"internal error on {method} {self.path}: {exc!r}", flush=True)
            try:
                self._json(500, {"error": f"Internal error: {exc}"})
            except OSError:
                pass

    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("HEAD")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    # -- endpoints --

    def _page(self):
        csp = ("default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
               "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; "
               "frame-ancestors 'none'")
        self._send(200, UI_FILE.read_bytes(), "text/html; charset=utf-8",
                   {"Content-Security-Policy": csp})

    def _login(self, body: dict):
        addr = self._client()
        wait = self.server.throttle.wait_seconds(addr)
        if wait:
            raise ApiError(429, f"Too many wrong passwords. Try again in {wait} seconds.")
        if not check_password(self.server.cfg, str(body.get("password", ""))):
            self.server.throttle.failed(addr)
            raise ApiError(401, "Wrong password.")
        self.server.throttle.succeeded(addr)
        cookie = (f"{COOKIE}={make_session(self.server.cfg)}; Max-Age={SESSION_SECONDS}; "
                  "Path=/; HttpOnly; SameSite=Strict")
        self._json(200, {"ok": True}, {"Set-Cookie": cookie})

    def _route(self, method: str, path: list[str], query: dict, body: dict):
        can_edit = bool(self.server.cfg.get("allow_edit"))

        if path == ["logout"] and method == "POST":
            return self._json(200, {"ok": True}, {
                "Set-Cookie": f"{COOKIE}=; Max-Age=0; Path=/; HttpOnly; SameSite=Strict"})

        if path == ["ports"] and method == "GET":
            entries = []
            for entry in ports.listening():
                entry = dict(entry)
                if not can_edit:  # command lines can carry secrets
                    entry["command"] = ""
                entries.append(entry)
            return self._json(200, {"host": socket.gethostname(), "ports": entries})

        if path == ["settings"] and method == "GET":
            return self._json(200, self._settings_view())

        if path == ["settings"] and method == "PUT":
            self._require_edit(can_edit)
            return self._json(200, self._save_settings(body))

        if path == ["settings", "password"] and method == "POST":
            self._require_edit(can_edit)
            cfg = self.server.cfg
            addr = self._client()
            wait = self.server.throttle.wait_seconds(addr)
            if wait:
                raise ApiError(429, f"Too many wrong passwords. Try again in {wait} seconds.")
            if not check_password(cfg, str(body.get("current", ""))):
                self.server.throttle.failed(addr)
                raise ApiError(403, "The current password is wrong.")
            with core.locked():
                set_password(cfg, str(body.get("new", "")))
                save_config(cfg)
            cookie = (f"{COOKIE}={make_session(cfg)}; Max-Age={SESSION_SECONDS}; "
                      "Path=/; HttpOnly; SameSite=Strict")
            return self._json(200, {"ok": True, "message":
                                    "Password changed. Other devices have to sign in again."},
                              {"Set-Cookie": cookie})

        if path == ["jobs"] and method == "GET":
            jobs = core.load_jobs()
            status = core.all_status(jobs)
            used = ports.by_job()
            return self._json(200, {
                "host": socket.gethostname(),
                "version": __version__,
                "can_edit": can_edit,
                "boot": boot_info(),
                "update_interval_min": core.update_interval(),
                "default_python": core.default_python(),
                "jobs": [job_view(jobs[n], status[n], can_edit, used.get(n)) for n in sorted(jobs)],
            })

        if path == ["jobs"] and method == "POST":
            self._require_edit(can_edit)
            name = str(body.get("name", "")).strip()
            job = _job_from_payload(body, None, name)
            warnings = core.add_job(job, enable=bool(body.get("enable", True)),
                                    start=bool(body.get("start", False)))
            return self._json(201, {"ok": True, "message": f"Added {name}", "warnings": warnings})

        if len(path) >= 2 and path[0] == "jobs":
            job = core.load_jobs().get(path[1])
            if job is None:
                raise ApiError(404, f"No job named {path[1]!r}.")
            rest = path[2:]
            if not rest and method == "PUT":
                self._require_edit(can_edit)
                restarted = core.apply_job(_job_from_payload(body, job, job.name))
                return self._json(200, {"ok": True, "message":
                                        "Saved and restarted" if restarted else "Saved"})
            if not rest and method == "DELETE":
                self._require_edit(can_edit)
                core.delete_job(job)
                return self._json(200, {"ok": True, "message": f"Removed {job.name}"})
            if rest == ["logs"] and method == "GET":
                try:
                    lines = min(2000, max(1, int(query.get("lines", ["200"])[0])))
                except ValueError:
                    lines = 200
                journal = query.get("journal", ["0"])[0] == "1"
                return self._json(200, {"lines": core.job_logs(job, lines=lines, journal=journal),
                                        "source": "journal" if journal or not job.log_to_file else "file"})
            if rest == ["rename"] and method == "POST":
                self._require_edit(can_edit)
                new = core.rename_job(job, str(body.get("new_name", "")))
                return self._json(200, {"ok": True, "message": f"Renamed {job.name} to {new.name}"})
            if len(rest) == 1 and method == "POST":
                return self._json(200, {"ok": True, "message": self._action(job, rest[0])})
        raise ApiError(404, "Not found.")

    @staticmethod
    def _require_edit(can_edit: bool):
        if not can_edit:
            raise ApiError(403, "Changing jobs and settings is turned off for this panel. "
                                "Turn it on, on the machine, with: autolaunch web enable --allow-edit")

    def _settings_view(self) -> dict:
        cfg = self.server.cfg
        return {
            "version": __version__,
            "host": socket.gethostname(),
            "can_edit": bool(cfg.get("allow_edit")),
            "port": int(cfg["port"]),
            "lan_only": bool(cfg.get("lan_only", True)),
            "on_boot": service_on_boot(),
            "managed": (core.SYSTEMD_USER_DIR / core.WEB_UNIT).is_file(),
            "urls": urls(cfg),
            "update_interval_min": core.update_interval(),
            "github_token_set": bool(releases.get_token()),
            "boot": boot_info(),
            "config_dir": str(core.CONFIG_DIR),
        }

    def _save_settings(self, body: dict) -> dict:
        """Apply the settings in `body`; anything left out stays as it is."""
        cfg = self.server.cfg
        notes = []
        restart = False
        new_port = None
        if "port" in body:
            try:
                port = int(body["port"])
            except (TypeError, ValueError):
                raise ApiError(400, "The port must be a number.")
            if port != int(cfg["port"]):
                if not 1024 <= port <= 65535:
                    raise ApiError(400, "The port must be between 1024 and 65535.")
                if port_owner(dict(cfg, port=port)) != "free":
                    raise ApiError(400, f"Port {port} is already used by another program on this machine.")
                new_port = port
        if "update_interval_min" in body:
            try:
                minutes = int(body["update_interval_min"])
            except (TypeError, ValueError):
                raise ApiError(400, "The update interval must be a number of minutes.")
            if minutes != core.update_interval():
                core.set_update_interval(minutes)
                notes.append(f"Releases are checked every {minutes} minutes")
        if body.get("github_token_clear"):
            releases.set_token(None)
            notes.append("GitHub token removed")
        elif str(body.get("github_token") or "").strip():
            token = str(body["github_token"]).strip()
            if any(c.isspace() for c in token) or len(token) > 400:
                raise ApiError(400, "That does not look like a GitHub token.")
            releases.set_token(token)
            notes.append("GitHub token saved")
        with core.locked():
            if "lan_only" in body and bool(body["lan_only"]) != bool(cfg.get("lan_only", True)):
                cfg["lan_only"] = bool(body["lan_only"])
                notes.append("Only local-network devices: " + ("on" if cfg["lan_only"] else "off"))
            if "allow_edit" in body and not body["allow_edit"]:
                cfg["allow_edit"] = False  # one-way from here: back on only from the machine
                notes.append("Changes from the panel are now turned off")
            if "on_boot" in body and bool(body["on_boot"]) != service_on_boot():
                cfg["on_boot"] = bool(body["on_boot"])
                if not (core.SYSTEMD_USER_DIR / core.WEB_UNIT).is_file():
                    raise ApiError(400, "This panel was started by hand. Run 'autolaunch web enable' "
                                        "on the machine to let it start on boot.")
                core._systemctl("enable" if cfg["on_boot"] else "disable", core.WEB_UNIT)
                if cfg["on_boot"]:
                    core.ensure_linger()
                notes.append("The panel " + ("starts" if cfg["on_boot"] else "no longer starts") + " on boot")
            if new_port:
                cfg["port"] = new_port
                restart = True
                notes.append(f"The panel moves to port {new_port}")
            save_config(cfg)
        if restart:
            self.server.restart_soon()
        return {"ok": True, "message": ". ".join(notes) or "Nothing changed", "restarting": restart,
                "port": int(cfg["port"])}

    def _action(self, job: Job, action: str) -> str:
        if action == "start":
            core.start_job(job)
            return f"Started {job.name}"
        if action == "stop":
            core.stop_job(job)
            return f"Stopped {job.name}"
        if action == "restart":
            core.restart_job(job)
            return f"Restarted {job.name}"
        if action == "enable":
            core.enable_job(job)
            return f"{job.name} will start on boot"
        if action == "disable":
            core.disable_job(job)
            return f"{job.name} will not start on boot"
        if action == "clear-logs":
            core.clear_logs(job)
            return f"Cleared the log of {job.name}"
        if action in ("check", "update", "rollback", "auto-update-on", "auto-update-off"):
            if not job.is_release:
                raise ApiError(400, f"{job.name} is not linked to a GitHub repository.")
            if action == "check":
                result = releases.update(job, install=False)
                if result["latest"] != result["tag"]:
                    return f"{result['latest']} is available (installed: {result['tag']})"
                return f"{job.name} is up to date ({result['tag']})"
            if action == "update":
                result = releases.update(job)
                if result["updated"]:
                    return f"Updated {job.name} to {result['tag']}"
                return f"{job.name} is already on the latest release ({result['tag']})"
            if action == "rollback":
                tag = releases.rollback(job)
                releases.set_auto_update(job, False)
                return f"Rolled {job.name} back to {tag}; auto-update is now off"
            releases.set_auto_update(job, action == "auto-update-on")
            return f"Auto-update {'on' if job.auto_update else 'off'} for {job.name}"
        raise ApiError(404, f"Unknown action {action!r}.")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, cfg: dict, quiet: bool = False):
        self.cfg = cfg
        self.quiet = quiet
        self.throttle = _Throttle()
        if ":" in cfg["bind"]:
            self.address_family = socket.AF_INET6
        super().__init__((cfg["bind"], int(cfg["port"])), Handler)

    def handle_error(self, request, client_address):
        import sys
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return  # a phone dropping its connection is not worth a traceback
        super().handle_error(request, client_address)

    def restart_soon(self) -> None:
        """Come back on the newly configured port, after the reply has gone out."""
        def run():
            time.sleep(0.7)
            if (core.SYSTEMD_USER_DIR / core.WEB_UNIT).is_file() and service_active():
                core._systemctl("restart", "--no-block", core.WEB_UNIT, check=False)
            else:  # started by hand: re-run ourselves with the saved config
                self.restart_requested = True
                self.shutdown()
        threading.Thread(target=run, daemon=True).start()


def serve(cfg: dict | None = None) -> None:
    cfg = cfg or load_config()
    if not cfg.get("password_hash"):
        raise JobError("No password is set. Run: autolaunch web enable")
    try:
        server = Server(cfg)
    except OSError as exc:
        raise JobError(f"Cannot listen on {cfg['bind']}:{cfg['port']}: {exc}")
    print(f"AutoLaunch panel listening on {cfg['bind']}:{cfg['port']}", flush=True)
    for url in urls(cfg):
        print(f"  {url}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    if getattr(server, "restart_requested", False):
        serve(load_config())
