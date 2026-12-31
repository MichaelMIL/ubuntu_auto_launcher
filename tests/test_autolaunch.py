"""End-to-end-ish tests: real files, a fake systemd and a fake GitHub.

Run with:  python3 -m unittest discover -s tests -v
"""

import http.client
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# ---- isolate config/data dirs and point the code at a fake GitHub ----------
_TMP = Path(tempfile.mkdtemp(prefix="autolaunch-test-"))
os.environ["XDG_CONFIG_HOME"] = str(_TMP / "config")
os.environ["XDG_DATA_HOME"] = str(_TMP / "data")
for _var in ("GITHUB_TOKEN", "GH_TOKEN", "AUTOLAUNCH_GITHUB_TOKEN",
             "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
    os.environ.pop(_var, None)
os.environ["NO_PROXY"] = os.environ["no_proxy"] = "*"


def _tar(files: dict, prefix: str = "owner-app-abc123/") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, content in files.items():
            info = tarfile.TarInfo(prefix + name)
            data = content.encode()
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _zip(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


class FakeGitHub:
    """Serves /repos/<repo>/releases[...] plus tarballs and assets."""

    def __init__(self):
        self.releases = {}      # repo -> list of release dicts, newest first
        self.blobs = {}         # path -> bytes
        self.requests = []      # (path, headers) of every request
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.requests.append((self.path, dict(self.headers)))
                path = self.path.split("?")[0]
                if path in outer.blobs:
                    return self._send(200, outer.blobs[path], "application/octet-stream")
                if path.startswith("/redirect/"):
                    self.send_response(302)
                    self.send_header("Location", f"http://localhost:{outer.port}/{path[10:]}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                parts = path.strip("/").split("/")
                if len(parts) >= 4 and parts[0] == "repos" and parts[3] == "releases":
                    rels = outer.releases.get("/".join(parts[1:3]), [])
                    if parts[4:] == ["latest"]:
                        body = next((r for r in rels if not r.get("prerelease")), None)
                    elif parts[4:5] == ["tags"]:
                        body = next((r for r in rels if r["tag_name"] == parts[5]), None)
                    else:
                        body = rels
                    if body is None:
                        return self._send(404, b'{"message":"Not Found"}', "application/json")
                    raw = json.dumps(body).encode()
                    etag = f'"{hash(raw) & 0xffffffff:x}"'
                    if self.headers.get("If-None-Match") == etag:
                        self.send_response(304)
                        self.end_headers()
                        return
                    return self._send(200, raw, "application/json", {"ETag": etag})
                self._send(404, b"{}", "application/json")

            def _send(self, code, body, ctype, extra=None):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def publish(self, repo, tag, files, prerelease=False, assets=None, tar_prefix="owner-app-abc123/"):
        self.blobs[f"/tarball/{repo}/{tag}"] = _tar(files, tar_prefix)
        release = {
            "tag_name": tag, "prerelease": prerelease, "draft": False,
            "html_url": f"https://example.invalid/{repo}/{tag}",
            "tarball_url": f"{self.base}/tarball/{repo}/{tag}",
            "assets": [],
        }
        for name, blob in (assets or {}).items():
            self.blobs[f"/blob/{repo}/{tag}/{name}"] = blob
            # like GitHub: the API URL redirects to another host
            release["assets"].append({
                "name": name, "url": f"{self.base}/redirect/blob/{repo}/{tag}/{name}"})
        self.releases.setdefault(repo, []).insert(0, release)


GITHUB = FakeGitHub()
os.environ["AUTOLAUNCH_GITHUB_API"] = GITHUB.base

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from autolauncher import core, ports, releases, web  # noqa: E402
from autolauncher.core import Job, JobError  # noqa: E402


class FakeSystemd:
    """Stands in for `systemctl --user`: tracks enabled/active per unit."""

    def __init__(self):
        self.calls, self.active, self.enabled = [], set(), set()

    def __call__(self, *args, check=True):
        self.calls.append(args)
        flags = [a for a in args[1:] if not a.startswith("--")]
        cmd = args[0]
        out = ""
        if cmd in ("start", "restart"):
            self.active.update(flags)
        elif cmd == "stop":
            self.active.difference_update(flags)
        elif cmd == "enable":
            self.enabled.update(flags)
        elif cmd == "disable":
            self.enabled.difference_update(flags)
            if "--now" in args:
                self.active.difference_update(flags)
        elif cmd == "is-active":
            out = "active" if flags[0] in self.active else "inactive"
        elif cmd == "is-enabled":
            out = "enabled" if flags[0] in self.enabled else "disabled"
        elif cmd == "show":
            out = "\n\n".join(
                f"Id={u}\nActiveState={'active' if u in self.active else 'inactive'}\n"
                f"SubState={'running' if u in self.active else 'dead'}\n"
                f"UnitFileState={'enabled' if u in self.enabled else 'disabled'}\n"
                "MainPID=0\nExecMainStatus=0\nNRestarts=0" for u in flags)

        class P:
            returncode, stdout, stderr = 0, out, ""
        return P()

    def count(self, cmd, unit):
        return sum(1 for c in self.calls if c[0] == cmd and unit in c)


class Base(unittest.TestCase):
    def setUp(self):
        for d in (core.CONFIG_DIR, core.DATA_DIR, core.SYSTEMD_USER_DIR):
            shutil.rmtree(d, ignore_errors=True)
        self.sd = FakeSystemd()
        self._orig = (core._systemctl, core.ensure_linger)
        core._systemctl = self.sd
        core.ensure_linger = lambda: None
        GITHUB.releases.clear()
        GITHUB.requests.clear()
        self.script = _TMP / "hello.py"
        self.script.write_text("print('hi')\n")

    def tearDown(self):
        core._systemctl, core.ensure_linger = self._orig

    def local_job(self, name="hello", **kw):
        return Job(name=name, script=str(self.script), python=sys.executable, **kw)

    def release_job(self, name="app", **kw):
        kw.setdefault("script", "main.py")
        return Job(name=name, python=sys.executable, repo="owner/app", **kw)


class UnitRendering(Base):
    def test_arguments_and_env_are_escaped_for_systemd(self):
        job = self.local_job(args="--fmt '%d days' --name \"a b\" $HOME", env={"K": 'x "y" 50%'})
        unit = core.render_unit(job)
        self.assertIn('--fmt "%%d days" --name "a b" $HOME', unit)
        self.assertIn('Environment="K=x \\"y\\" 50%%"', unit)
        self.assertIn(f"ExecStart={sys.executable} {self.script}", unit)

    def test_long_network_wait_raises_start_timeout(self):
        unit = core.render_unit(self.local_job(wait_for_network=True, network_timeout=300, start_delay=20))
        self.assertIn("TimeoutStartSec=410", unit)
        self.assertNotIn("TimeoutStartSec", core.render_unit(self.local_job()))

    def test_validation(self):
        with self.assertRaises(JobError):
            self.local_job(args="unbalanced 'quote").validate()
        with self.assertRaises(JobError):
            self.local_job(env={"BAD KEY": "1"}).validate()
        with self.assertRaises(JobError):
            self.release_job(script="../../etc/passwd").validate()
        with self.assertRaises(JobError):
            self.release_job(script="/abs/main.py").validate()

    def test_repo_normalisation(self):
        for raw in ("owner/app", "https://github.com/owner/app", "github.com/owner/app.git",
                    "https://github.com/owner/app/releases/tag/v1", "git@github.com:owner/app.git"):
            self.assertEqual(core.normalize_repo(raw), "owner/app")

    def test_unknown_keys_in_jobs_file_are_ignored(self):
        core.add_job(self.local_job())
        data = json.loads(core.JOBS_FILE.read_text())
        data["hello"]["from_the_future"] = 1
        core.JOBS_FILE.write_text(json.dumps(data))
        self.assertEqual(list(core.load_jobs()), ["hello"])


class JobLifecycle(Base):
    def test_add_edit_rename_remove(self):
        core.add_job(self.local_job(), start=True)
        unit = core.SYSTEMD_USER_DIR / "autolaunch-hello.service"
        self.assertTrue(unit.is_file())
        self.assertIn("autolaunch-hello.service", self.sd.enabled)
        self.assertTrue((core.SYSTEMD_USER_DIR / "ubuntu-auto-launcher-updater.timer").is_file())
        with self.assertRaises(JobError):
            core.add_job(self.local_job())

        job = core.get_job("hello")
        job.restart_delay = 42
        self.assertTrue(core.apply_job(job))  # was running -> restarted
        self.assertIn("RestartSec=42", unit.read_text())

        new = core.rename_job(job, "hi")
        self.assertFalse(unit.exists())
        self.assertIn("autolaunch-hi.service", self.sd.active)
        core.delete_job(new)
        self.assertEqual(core.load_jobs(), {})
        self.assertFalse((core.SYSTEMD_USER_DIR / "ubuntu-auto-launcher-updater.timer").exists())

    def test_log_tail_and_trim(self):
        job = self.local_job()
        core.LOG_DIR.mkdir(parents=True)
        job.log_path.write_text("".join(f"line {i}\n" for i in range(50000)))
        self.assertEqual(core.job_logs(job, lines=3), ["line 49997", "line 49998", "line 49999"])
        self.assertFalse(core.trim_log(job))
        self.assertTrue(core.trim_log(job, max_bytes=1000, keep_bytes=200))
        lines = job.log_path.read_text().splitlines()
        self.assertIn("trimmed", lines[0])
        self.assertEqual(lines[-1], "line 49999")
        self.assertLess(job.log_path.stat().st_size, 300)


class UpgradeFromV1(Base):
    """A device that has jobs created by version 1.0.0, then pulls this version."""

    OLD_UNIT = "# Generated by ubuntu-auto-launcher\n[Service]\nExecStart=/usr/bin/python3 /old/path.py\n"

    def setUp(self):
        super().setUp()
        v1 = {"name": "bot", "script": str(self.script), "python": sys.executable, "args": "--port 80",
              "workdir": "", "auto_restart": True, "restart_delay": 5, "wait_for_network": True,
              "network_timeout": 300, "start_delay": 0, "env": {"A": "1"}, "log_to_file": True}
        core.CONFIG_DIR.mkdir(parents=True)
        core.SYSTEMD_USER_DIR.mkdir(parents=True)
        core.JOBS_FILE.write_text(json.dumps({
            "bot": v1, "idle": dict(v1, name="idle", wait_for_network=False),
            "broken": dict(v1, name="broken", args="oops 'unbalanced")}))
        for name in ("bot", "idle", "broken"):
            (core.SYSTEMD_USER_DIR / f"autolaunch-{name}.service").write_text(self.OLD_UNIT)
        self.sd.enabled.add("autolaunch-bot.service")
        self.sd.active.add("autolaunch-bot.service")

    def test_first_command_after_pull_migrates_once(self):
        from autolauncher import cli
        err = io.StringIO()
        out = io.StringIO()
        real = sys.stdout, sys.stderr
        sys.stdout, sys.stderr = out, err
        try:
            self.assertEqual(cli.main(["list"]), 0)
        finally:
            sys.stdout, sys.stderr = real
        self.assertIn("Upgraded 3 job(s)", err.getvalue())
        self.assertIn("Could not update job 'broken'", err.getvalue())
        self.assertRegex(out.getvalue(), r"bot\s+active")

        unit = (core.SYSTEMD_USER_DIR / "autolaunch-bot.service").read_text()
        self.assertIn("TimeoutStartSec=390", unit)          # new unit content
        self.assertIn(f"ExecStart={sys.executable} {self.script} --port 80", unit)
        self.assertIn("Environment=A=1", unit)
        # settings survive, the running job is neither stopped nor restarted
        job = core.get_job("bot")
        self.assertEqual((job.network_timeout, job.env, job.repo, job.auto_update), (300, {"A": "1"}, "", True))
        self.assertIn("autolaunch-bot.service", self.sd.enabled)
        self.assertIn("autolaunch-bot.service", self.sd.active)
        self.assertNotIn("autolaunch-idle.service", self.sd.enabled)  # stays off boot
        for verb in ("restart", "stop", "start", "enable", "disable"):
            self.assertEqual(self.sd.count(verb, "autolaunch-bot.service"), 0, verb)
        self.assertTrue((core.SYSTEMD_USER_DIR / "ubuntu-auto-launcher-updater.timer").is_file())
        self.assertEqual((core.SYSTEMD_USER_DIR / "autolaunch-broken.service").read_text(), self.OLD_UNIT)

        self.assertEqual(core.migrate(), [])  # only once
        self.assertEqual(core.load_settings()["schema"], core.SCHEMA)

    def test_migration_retries_when_systemd_is_unavailable(self):
        def down(*a, **k):
            raise JobError("Failed to connect to bus")
        core._systemctl = down
        self.assertIn("will retry", core.migrate()[-1])
        core._systemctl = self.sd
        self.assertIn("Upgraded 3 job(s)", core.migrate()[0])

    def test_fresh_install_has_nothing_to_migrate(self):
        shutil.rmtree(core.CONFIG_DIR)
        shutil.rmtree(core.SYSTEMD_USER_DIR)
        self.assertEqual(core.migrate(), [])
        core.add_job(self.local_job())
        self.assertEqual(core.migrate(), [])


class Releases(Base):
    def test_install_update_rollback(self):
        GITHUB.publish("owner/app", "v1.0", {"main.py": "print(1)\n", "lib/x.py": ""})
        job = self.release_job()
        core.add_job(job, start=True)
        current = job.release_dir / "current"
        self.assertEqual((current / "main.py").read_text(), "print(1)\n")
        self.assertTrue((current / "lib/x.py").is_file())
        self.assertEqual(os.readlink(current), "v1.0")
        unit = (core.SYSTEMD_USER_DIR / job.unit_name).read_text()
        self.assertIn(f"ExecStart={sys.executable} {current}/main.py", unit)
        self.assertRegex(unit, r"ExecStartPre=.*autolaunch-run\.py update app --on-start")

        # nothing new: answered with 304 thanks to the ETag, no restart
        restarts = self.sd.count("restart", job.unit_name)
        result = releases.update(job)
        self.assertEqual((result["updated"], result["tag"]), (False, "v1.0"))
        self.assertIn("If-None-Match", GITHUB.requests[-1][1])
        self.assertEqual(self.sd.count("restart", job.unit_name), restarts)

        GITHUB.publish("owner/app", "v1.1", {"main.py": "print(2)\n"})
        self.assertTrue(releases.release_info(job)["installed"] == "v1.0")
        result = releases.update(job)
        self.assertEqual((result["updated"], result["tag"], result["previous"]), (True, "v1.1", "v1.0"))
        self.assertEqual((current / "main.py").read_text(), "print(2)\n")
        self.assertEqual(self.sd.count("restart", job.unit_name), restarts + 1)
        self.assertTrue((job.release_dir / "v1.0").is_dir())  # kept for rollback

        GITHUB.publish("owner/app", "v1.2", {"main.py": "print(3)\n"})
        releases.update(job)
        self.assertFalse((job.release_dir / "v1.0").exists())  # pruned
        self.assertEqual(releases.rollback(job), "v1.1")
        self.assertEqual((current / "main.py").read_text(), "print(2)\n")
        info = releases.release_info(job)
        self.assertTrue(info["update_available"])
        self.assertEqual((info["installed"], info["latest"]), ("v1.1", "v1.2"))

        core.delete_job(job)
        self.assertFalse(job.release_dir.exists())

    def test_check_only_then_install(self):
        GITHUB.publish("owner/app", "v1", {"main.py": "1"})
        job = self.release_job(auto_update=False)
        core.add_job(job)
        GITHUB.publish("owner/app", "v2", {"main.py": "2"})
        self.assertIn("app: v2 is available (auto-update off)", releases.tick())
        self.assertEqual(releases.installed_tag(job), "v1")
        self.assertEqual(releases.on_start(job), "using v1 (auto-update off)")
        self.assertTrue(releases.update(job)["updated"])  # manual update still works

    def test_tick_auto_updates(self):
        GITHUB.publish("owner/app", "v1", {"main.py": "1"})
        core.add_job(self.release_job())
        GITHUB.publish("owner/app", "v2", {"main.py": "2"})
        self.assertEqual(releases.tick(), ["app: updated v1 -> v2"])
        self.assertEqual(releases.tick(), [])

    def test_broken_release_keeps_the_old_one(self):
        GITHUB.publish("owner/app", "v1", {"main.py": "1"})
        job = self.release_job()
        core.add_job(job)
        GITHUB.publish("owner/app", "v2", {"other.py": "2"})
        with self.assertRaisesRegex(JobError, "does not exist in release v2"):
            releases.update(job)
        self.assertEqual(releases.installed_tag(job), "v1")
        self.assertEqual((job.release_dir / "current/main.py").read_text(), "1")
        self.assertIn("does not exist", releases.release_info(job)["error"])
        self.assertFalse(any(p.name.startswith(".tmp-") for p in job.release_dir.iterdir()))
        # GitHub down: starting still works with what is on disk
        saved, releases.API = releases.API, "http://127.0.0.1:1"
        try:
            self.assertIn("using v1", releases.on_start(job))
        finally:
            releases.API = saved

    def test_update_command(self):
        GITHUB.publish("owner/app", "v1", {"main.py": "1"})
        job = self.release_job(update_cmd='echo "$AUTOLAUNCH_TAG" > built.txt')
        core.add_job(job)
        self.assertEqual((job.release_dir / "current/built.txt").read_text().strip(), "v1")
        GITHUB.publish("owner/app", "v2", {"main.py": "2"})
        job.update_cmd = "echo boom; exit 3"
        with self.assertRaisesRegex(JobError, "exit 3.*\n.*boom"):
            releases.update(job)
        self.assertEqual(releases.installed_tag(job), "v1")
        self.assertFalse((job.release_dir / "v2").exists())

    def test_nothing_is_saved_when_first_download_fails(self):
        with self.assertRaisesRegex(JobError, "no published release"):
            core.add_job(self.release_job())
        self.assertEqual(core.load_jobs(), {})

    def test_asset_download_does_not_leak_token_on_redirect(self):
        GITHUB.publish("owner/app", "v1", {"ignored.py": ""},
                       assets={"app-linux.zip": _zip({"pkg/main.py": "zip"}), "notes.txt": b"x"})
        releases.set_token("sekret")
        self.assertEqual(oct(releases.TOKEN_FILE.stat().st_mode & 0o777), "0o600")
        job = self.release_job(asset="app-*.zip")
        core.add_job(job)
        self.assertEqual((job.release_dir / "current/main.py").read_text(), "zip")  # single dir hoisted
        api = [h for p, h in GITHUB.requests if p.startswith("/re")]
        blob = [h for p, h in GITHUB.requests if p.startswith("/blob/")]
        self.assertTrue(all(h.get("Authorization") == "Bearer sekret" for h in api))
        self.assertTrue(blob and all("Authorization" not in h for h in blob))
        with self.assertRaisesRegex(JobError, "No asset matching"):
            releases.update(self.release_job(name="other", asset="*.deb"))

    def test_prerelease_and_pinned_tag(self):
        GITHUB.publish("owner/app", "v1", {"main.py": "1"})
        GITHUB.publish("owner/app", "v2-rc1", {"main.py": "rc"}, prerelease=True)
        stable, beta = self.release_job(), self.release_job(name="beta", prerelease=True)
        core.add_job(stable)
        core.add_job(beta)
        self.assertEqual(releases.installed_tag(stable), "v1")
        self.assertEqual(releases.installed_tag(beta), "v2-rc1")
        releases.update(stable, tag="v2-rc1")
        self.assertEqual(releases.installed_tag(stable), "v2-rc1")
        with self.assertRaisesRegex(JobError, "no release tagged"):
            releases.update(stable, tag="nope")

    def test_archive_escaping_the_release_dir_is_refused(self):
        GITHUB.publish("owner/app", "v1", {"main.py": "1", "../../evil.py": "x"}, tar_prefix="top/")
        with self.assertRaises(JobError):
            core.add_job(self.release_job())
        self.assertFalse((core.RELEASES_DIR / "evil.py").exists())
        self.assertFalse((core.DATA_DIR / "evil.py").exists())


class Ports(Base):
    def setUp(self):
        super().setUp()
        self.tcp = __import__("socket").socket()
        self.tcp.bind(("127.0.0.1", 0))
        self.tcp.listen()
        self.udp = __import__("socket").socket(type=__import__("socket").SOCK_DGRAM)
        self.udp.bind(("0.0.0.0", 0))
        self.idle = __import__("socket").socket()
        self.idle.bind(("127.0.0.1", 0))  # bound but not listening
        self._job_of = ports._job_of

    def tearDown(self):
        for sock in (self.tcp, self.udp, self.idle):
            sock.close()
        ports._job_of = self._job_of
        super().tearDown()

    def test_listening_ports_are_found_with_their_process(self):
        found = {(e["proto"], e["port"]): e for e in ports.listening(0)}
        tcp = found[("tcp", self.tcp.getsockname()[1])]
        self.assertEqual((tcp["pid"], tcp["scope"], tcp["job"]), (os.getpid(), "local", ""))
        self.assertTrue(tcp["process"])
        self.assertEqual(found[("udp", self.udp.getsockname()[1])]["scope"], "network")
        self.assertNotIn(("tcp", self.idle.getsockname()[1]), found)
        self.assertEqual([e["port"] for e in ports.listening(0)], sorted(e["port"] for e in found.values()))

    def test_address_decoding(self):
        self.assertEqual(ports._address("0100007F"), "127.0.0.1")
        self.assertEqual(ports._address("00000000000000000000000001000000"), "::1")
        self.assertEqual([ports._scope(a) for a in ("0.0.0.0", "::", "127.0.0.53", "::1",
                                                    "::ffff:127.0.0.1", "192.168.1.5")],
                         ["network", "network", "local", "local", "local", "network"])

    def test_ports_are_matched_to_jobs_by_cgroup(self):
        cgroup = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/autolaunch-my_bot-2.service\n"
        self.assertEqual(ports._JOB_RE.search(cgroup).group(1), "my_bot-2")
        ports._job_of = lambda pid: "hello" if pid == os.getpid() else ""
        used = ports.by_job(ports.listening(0))
        self.assertIn({"proto": "tcp", "port": self.tcp.getsockname()[1], "scope": "local"}, used["hello"])
        self.assertIn(f"{self.tcp.getsockname()[1]} (this machine only)", ports.describe(used["hello"]))
        self.assertIn(f"{self.udp.getsockname()[1]}/udp", ports.describe(used["hello"]))

    def test_panel_shows_ports(self):
        core.add_job(self.local_job())
        ports._job_of = lambda pid: "hello" if pid == os.getpid() else ""
        ports.listening(0)
        cfg = web.load_config()
        cfg.update(port=0, bind="127.0.0.1")
        web.set_password(cfg, "correct horse")
        server = web.Server(cfg, quiet=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
            hdr = {"Cookie": f"{web.COOKIE}={web.make_session(cfg)}"}
            conn.request("GET", "/api/jobs", headers=hdr)
            job = json.loads(conn.getresponse().read())["jobs"][0]
            self.assertIn(self.tcp.getsockname()[1], [p["port"] for p in job["ports"]])
            conn.request("GET", "/api/ports", headers=hdr)
            listed = json.loads(conn.getresponse().read())["ports"]
            mine = [e for e in listed if e["port"] == self.tcp.getsockname()[1]][0]
            self.assertEqual(mine["job"], "hello")
            conn.request("GET", "/api/ports")
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 401)
            conn.close()
        finally:
            server.shutdown()
            server.server_close()


class WebPanel(Base):
    def setUp(self):
        super().setUp()
        self.cfg = web.load_config()
        self.cfg.update(port=0, bind="127.0.0.1")
        web.set_password(self.cfg, "correct horse")
        self.start()

    def start(self):
        self.server = web.Server(self.cfg, quiet=True)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.cookie = ""

    def restart(self, **changes):
        self.server.shutdown()
        self.server.server_close()
        self.cfg.update(changes)
        self.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def call(self, method, path, body=None, headers=None, cookie=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = {"X-AutoLaunch": "1"} if headers is None else dict(headers)
        if cookie and self.cookie:
            hdrs["Cookie"] = self.cookie
        data = None
        if body is not None:
            data = json.dumps(body)
            hdrs["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        ctype = resp.getheader("Content-Type", "")
        return resp.status, (json.loads(raw) if "json" in ctype else raw), resp

    def login(self):
        status, _, resp = self.call("POST", "/api/login", {"password": "correct horse"})
        self.assertEqual(status, 200)
        cookie = resp.getheader("Set-Cookie")
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.cookie = cookie.split(";")[0]

    def test_page_is_public_but_api_needs_a_session(self):
        status, body, resp = self.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"<title>AutoLaunch</title>", body)
        self.assertIn("frame-ancestors 'none'", resp.getheader("Content-Security-Policy"))
        self.assertEqual(self.call("GET", "/api/jobs")[0], 401)
        self.assertEqual(self.call("POST", "/api/jobs/x/start")[0], 401)
        self.assertEqual(self.call("GET", "/etc/passwd")[0], 404)

    def test_login_and_control(self):
        self.restart(allow_edit=False)
        core.add_job(self.local_job(env={"SECRET": "s3"}))
        status, body, _ = self.call("POST", "/api/login", {"password": "wrong"})
        self.assertEqual((status, body["error"]), (401, "Wrong password."))
        self.login()
        status, body, _ = self.call("GET", "/api/jobs")
        self.assertEqual(status, 200)
        self.assertEqual([j["name"] for j in body["jobs"]], ["hello"])
        self.assertEqual(body["jobs"][0]["status"]["active"], "inactive")
        self.assertNotIn("s3", json.dumps(body))  # env is hidden unless editing is allowed

        self.assertEqual(self.call("POST", "/api/jobs/hello/start")[1]["message"], "Started hello")
        self.assertEqual(self.call("GET", "/api/jobs")[1]["jobs"][0]["status"]["active"], "active")
        self.call("POST", "/api/jobs/hello/stop")
        self.assertNotIn("autolaunch-hello.service", self.sd.active)
        self.call("POST", "/api/jobs/hello/disable")
        self.assertNotIn("autolaunch-hello.service", self.sd.enabled)

        core.LOG_DIR.mkdir(parents=True, exist_ok=True)
        core.get_job("hello").log_path.write_text("a\nb\nc\n")
        self.assertEqual(self.call("GET", "/api/jobs/hello/logs?lines=2")[1]["lines"], ["b", "c"])
        self.call("POST", "/api/jobs/hello/clear-logs")
        self.assertEqual(core.get_job("hello").log_path.read_text(), "")

        self.assertEqual(self.call("POST", "/api/jobs/nope/start")[0], 404)
        self.assertEqual(self.call("POST", "/api/jobs/hello/explode")[0], 404)
        self.assertEqual(self.call("POST", "/api/jobs/hello/update")[0], 400)

        self.call("POST", "/api/logout")
        self.cookie = ""
        self.assertEqual(self.call("GET", "/api/jobs")[0], 401)

    def test_cross_site_requests_are_refused(self):
        core.add_job(self.local_job())
        self.login()
        self.assertEqual(self.call("POST", "/api/jobs/hello/start", headers={})[0], 403)
        self.assertEqual(self.call("POST", "/api/jobs/hello/start", headers={
            "X-AutoLaunch": "1", "Origin": "http://evil.example"})[0], 403)
        self.assertNotIn("autolaunch-hello.service", self.sd.active)

    def test_sessions_are_signed_and_die_with_the_password(self):
        self.login()
        expires = self.cookie.split("=")[1].split(".")[0]
        forged = f"{web.COOKIE}={int(expires) + 999}.{'0' * 64}"
        self.assertEqual(self.call("GET", "/api/jobs", headers={"Cookie": forged}, cookie=False)[0], 401)
        self.assertFalse(web.valid_session(self.cfg, "1.abc"))  # expired
        self.assertEqual(self.call("GET", "/api/jobs")[0], 200)
        web.set_password(self.cfg, "another password")
        self.assertEqual(self.call("GET", "/api/jobs")[0], 401)

    def test_password_guessing_is_throttled(self):
        for _ in range(5):
            self.assertEqual(self.call("POST", "/api/login", {"password": "x"})[0], 401)
        status, body, _ = self.call("POST", "/api/login", {"password": "correct horse"})
        self.assertEqual(status, 429)
        self.assertIn("Try again in", body["error"])

    def test_editing_can_be_locked(self):
        self.assertTrue(web.load_config()["allow_edit"])  # on unless switched off
        self.restart(allow_edit=False)
        core.add_job(self.local_job())
        self.login()
        self.assertEqual(self.call("PUT", "/api/settings", {"lan_only": False})[0], 403)
        self.assertEqual(self.call("PUT", "/api/settings", {"allow_edit": True})[0], 403)
        self.assertEqual(self.call("POST", "/api/settings/password",
                                   {"current": "correct horse", "new": "something new"})[0], 403)
        self.assertEqual(self.call("POST", "/api/jobs/hello/rename", {"new_name": "x"})[0], 403)
        self.assertFalse(self.call("GET", "/api/settings")[1]["can_edit"])
        new = {"name": "two", "script": str(self.script)}
        self.assertEqual(self.call("POST", "/api/jobs", new)[0], 403)
        self.assertEqual(self.call("PUT", "/api/jobs/hello", {"restart_delay": 9})[0], 403)
        self.assertEqual(self.call("DELETE", "/api/jobs/hello")[0], 403)
        self.assertEqual(list(core.load_jobs()), ["hello"])

    def test_editing_when_allowed(self):
        self.login()
        GITHUB.publish("owner/app", "v1", {"main.py": "1"})
        status, body, _ = self.call("POST", "/api/jobs", {
            "name": "app", "repo": "https://github.com/owner/app", "script": "main.py",
            "env": {"A": "1"}, "start": True})
        self.assertEqual((status, body["message"]), (201, "Added app"))
        job = core.get_job("app")
        self.assertEqual((job.repo, job.env), ("owner/app", {"A": "1"}))
        self.assertIn(job.unit_name, self.sd.active)
        view = self.call("GET", "/api/jobs")[1]["jobs"][0]
        self.assertEqual(view["release"]["installed"], "v1")
        self.assertEqual(view["config"]["env"], {"A": "1"})

        GITHUB.publish("owner/app", "v2", {"main.py": "2"})
        self.assertIn("v2 is available", self.call("POST", "/api/jobs/app/check")[1]["message"])
        self.assertEqual(self.call("POST", "/api/jobs/app/update")[1]["message"], "Updated app to v2")
        self.assertIn("back to v1", self.call("POST", "/api/jobs/app/rollback")[1]["message"])
        self.assertFalse(core.get_job("app").auto_update)

        status, body, _ = self.call("PUT", "/api/jobs/app", {"restart_delay": "7", "name": "hacked"})
        self.assertEqual(status, 200)
        self.assertEqual(core.get_job("app").restart_delay, 7)
        self.assertEqual(self.call("PUT", "/api/jobs/app", {"restart_delay": "x"})[0], 400)
        status, body, _ = self.call("POST", "/api/jobs", {"name": "bad name", "script": str(self.script)})
        self.assertEqual(status, 400)
        self.assertEqual(self.call("POST", "/api/jobs/app/rename", {"new_name": "kiosk"})[1]["message"],
                         "Renamed app to kiosk")
        self.assertEqual(releases.installed_tag(core.get_job("kiosk")), "v1")  # release moved along
        self.assertEqual(self.call("POST", "/api/jobs/kiosk/rename", {"new_name": "bad name"})[0], 400)
        self.assertEqual(self.call("DELETE", "/api/jobs/kiosk")[0], 200)
        self.assertEqual(core.load_jobs(), {})

    def test_settings_from_the_panel(self):
        self.login()
        core.add_job(self.local_job())
        view = self.call("GET", "/api/settings")[1]
        self.assertEqual((view["can_edit"], view["update_interval_min"], view["github_token_set"],
                          view["lan_only"], view["port"]), (True, 30, False, True, 0))
        self.assertNotIn("password", json.dumps(view).lower())

        status, body, _ = self.call("PUT", "/api/settings", {
            "update_interval_min": 10, "github_token": "ghp_abc", "lan_only": False})
        self.assertEqual(status, 200, body)
        self.assertEqual(core.update_interval(), 10)
        self.assertIn("OnUnitActiveSec=10min",
                      (core.SYSTEMD_USER_DIR / "ubuntu-auto-launcher-updater.timer").read_text())
        self.assertEqual(releases.get_token(), "ghp_abc")
        self.assertFalse(web.load_config()["lan_only"])
        view = self.call("GET", "/api/settings")[1]
        self.assertTrue(view["github_token_set"])
        self.assertNotIn("ghp_abc", json.dumps(view))  # the token is never sent back
        self.call("PUT", "/api/settings", {"github_token_clear": True})
        self.assertEqual(releases.get_token(), "")

        for bad in ({"update_interval_min": 1}, {"port": 80}, {"port": "x"}, {"port": GITHUB.port}):
            self.assertEqual(self.call("PUT", "/api/settings", bad)[0], 400, bad)

        # start-on-boot of the panel itself
        web.enable_service(on_boot=True)
        self.call("PUT", "/api/settings", {"on_boot": False})
        self.assertFalse(web.service_on_boot())
        self.call("PUT", "/api/settings", {"on_boot": True})
        self.assertTrue(web.service_on_boot())

        # password: needs the current one; this device stays signed in
        status, body, _ = self.call("POST", "/api/settings/password", {"current": "nope", "new": "brand new pw"})
        self.assertEqual(status, 403)
        self.assertEqual(self.call("POST", "/api/settings/password",
                                   {"current": "correct horse", "new": "short"})[0], 400)
        old_cookie = self.cookie
        status, body, resp = self.call("POST", "/api/settings/password",
                                       {"current": "correct horse", "new": "brand new pw"})
        self.assertEqual(status, 200)
        self.cookie = resp.getheader("Set-Cookie").split(";")[0]
        self.assertEqual(self.call("GET", "/api/jobs")[0], 200)
        self.assertEqual(self.call("GET", "/api/jobs", headers={"Cookie": old_cookie}, cookie=False)[0], 401)
        self.assertTrue(web.check_password(web.load_config(), "brand new pw"))

        # locking is one-way from the panel
        self.call("PUT", "/api/settings", {"allow_edit": False})
        self.assertFalse(web.load_config()["allow_edit"])
        self.assertEqual(self.call("PUT", "/api/settings", {"allow_edit": True})[0], 403)

    def test_changing_the_port_restarts_the_panel(self):
        self.login()
        free = web.free_port(dict(self.cfg, port=18000), 18000)
        restarted = threading.Event()
        self.server.restart_soon = restarted.set
        status, body, _ = self.call("PUT", "/api/settings", {"port": free})
        self.assertEqual((status, body["restarting"], body["port"]), (200, True, free))
        self.assertTrue(restarted.is_set())
        self.assertEqual(web.load_config()["port"], free)

    def test_config_from_1_1_0_gets_the_new_default(self):
        cfg = dict(self.cfg, allow_edit=False)
        del cfg["config_version"]
        web.save_config(cfg)
        self.assertTrue(web.load_config()["allow_edit"])
        web.save_config(dict(web.load_config(), allow_edit=False))  # a deliberate choice now
        self.assertFalse(web.load_config()["allow_edit"])
        (core.SYSTEMD_USER_DIR).mkdir(parents=True, exist_ok=True)
        (core.SYSTEMD_USER_DIR / core.WEB_UNIT).write_text("old")
        settings = core.load_settings()
        settings["schema"] = 2
        core.save_settings(settings)
        self.assertIn("LAN panel was restarted", " ".join(core.migrate()))
        self.assertEqual(self.sd.count("try-restart", core.WEB_UNIT), 1)
        self.assertIn("web run", (core.SYSTEMD_USER_DIR / core.WEB_UNIT).read_text())
        self.assertEqual(core.migrate(), [])

    def test_start_on_boot_settings(self):
        # the panel itself
        web.enable_service(on_boot=True)
        self.assertTrue(web.service_on_boot())
        self.assertIn("WantedBy=default.target", (core.SYSTEMD_USER_DIR / core.WEB_UNIT).read_text())
        web.enable_service(on_boot=False)
        self.assertFalse(web.service_on_boot())
        self.assertIn(core.WEB_UNIT, self.sd.active)  # still running now
        # jobs: toggle from the panel, and choose when adding
        self.login()
        self.call("POST", "/api/jobs", {"name": "a", "script": str(self.script)})
        self.call("POST", "/api/jobs", {"name": "b", "script": str(self.script), "enable": False})
        body = self.call("GET", "/api/jobs")[1]
        self.assertEqual([j["status"]["enabled"] for j in body["jobs"]], [True, False])
        self.assertIn("enable-linger", body["boot"]["fix"])
        self.call("POST", "/api/jobs/b/enable")
        self.call("POST", "/api/jobs/a/disable")
        body = self.call("GET", "/api/jobs")[1]
        self.assertEqual([j["status"]["enabled"] for j in body["jobs"]], [False, True])
        # the release updater timer is installed for boot as well
        self.assertIn("ubuntu-auto-launcher-updater.timer", self.sd.enabled)

    def test_port_taken_by_another_program_is_detected(self):
        self.assertEqual(web.port_owner(dict(self.cfg, port=self.port)), "ours")
        self.assertEqual(web.port_owner(dict(self.cfg, port=GITHUB.port)), "other")
        self.assertEqual(web.port_owner(dict(self.cfg, port=1)), "free")
        from autolauncher import cli
        web.save_config(dict(self.cfg, port=GITHUB.port))
        err, real = io.StringIO(), sys.stderr
        sys.stderr = err
        try:
            self.assertEqual(cli.main(["web", "enable"]), 1)
        finally:
            sys.stderr = real
        self.assertIn("already used by another program", err.getvalue())
        self.assertNotIn(core.WEB_UNIT, self.sd.enabled)

    def test_only_local_network_clients(self):
        class H(web.Handler):
            def __init__(self, addr, cfg):
                self.client_address = (addr, 1)
                self.server = type("S", (), {"cfg": cfg})()
        for addr, ok in (("192.168.1.20", True), ("10.0.0.5", True), ("127.0.0.1", True),
                         ("::ffff:192.168.1.9", True), ("fe80::1%eth0", True),
                         ("8.8.8.8", False), ("2001:4860:4860::8888", False)):
            self.assertEqual(H(addr, {"lan_only": True})._client_allowed(), ok, addr)
        self.assertTrue(H("8.8.8.8", {"lan_only": False})._client_allowed())


def tearDownModule():
    GITHUB.server.shutdown()
    shutil.rmtree(_TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
