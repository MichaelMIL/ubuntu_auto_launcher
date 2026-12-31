"""Which network ports are in use on this machine, and by which job.

Read straight from /proc, so it needs no extra tools. Programs of other users
(e.g. sshd, run by root) are listed with their port and user, but Linux does
not tell an ordinary user which program they are.
"""

from __future__ import annotations

import os
import pwd
import re
import socket
import struct
import threading
import time
from pathlib import Path

from . import core

PROC = Path("/proc")
_JOB_RE = re.compile(r"/" + re.escape(core.UNIT_PREFIX) + r"([A-Za-z0-9_-]+)\.service")
_TCP_LISTEN = "0A"
_cache_lock = threading.Lock()
_cache: tuple[float, list[dict]] = (0.0, [])


def _address(hexaddr: str) -> str:
    if len(hexaddr) == 8:
        return socket.inet_ntoa(struct.pack("<I", int(hexaddr, 16)))
    raw = b"".join(struct.pack("<I", int(hexaddr[i:i + 8], 16)) for i in range(0, 32, 8))
    return socket.inet_ntop(socket.AF_INET6, raw)


def _scope(address: str) -> str:
    """'network' = reachable from other devices, 'local' = this machine only."""
    if address in ("0.0.0.0", "::"):
        return "network"
    if address.startswith("127.") or address == "::1":
        return "local"
    if address.startswith("::ffff:"):
        return _scope(address[7:])
    return "network"


def _sockets() -> list[dict]:
    """Every listening TCP socket and bound UDP socket: proto, address, port, uid, inode."""
    found = []
    for proto, name in (("tcp", "tcp"), ("tcp", "tcp6"), ("udp", "udp"), ("udp", "udp6")):
        try:
            lines = (PROC / "net" / name).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            parts = line.split()
            if len(parts) < 10:
                continue
            if proto == "tcp" and parts[3] != _TCP_LISTEN:
                continue
            hexaddr, _, hexport = parts[1].rpartition(":")
            try:
                port = int(hexport, 16)
                address = _address(hexaddr)
                uid, inode = int(parts[7]), int(parts[9])
            except (ValueError, OSError, struct.error):
                continue
            if port:
                found.append({"proto": proto, "address": address, "port": port,
                              "uid": uid, "inode": inode})
    return found


def _socket_owners(inodes: set[int]) -> dict[int, int]:
    """Map socket inode -> pid, for the processes this user may inspect."""
    owners: dict[int, int] = {}
    if not inodes:
        return owners
    me = os.getuid()
    try:
        entries = [e for e in os.listdir(PROC) if e.isdigit()]
    except OSError:
        return owners
    for entry in entries:
        fd_dir = PROC / entry / "fd"
        try:
            if me != 0 and os.stat(PROC / entry).st_uid != me:
                continue
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(fd_dir / fd)
            except OSError:
                continue
            if target.startswith("socket:["):
                inode = int(target[8:-1])
                if inode in inodes:
                    owners.setdefault(inode, int(entry))
    return owners


def _read(path: Path) -> str:
    try:
        return path.read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
    except OSError:
        return ""


def _job_of(pid: int) -> str:
    """Name of the AutoLaunch job a process belongs to ('' if none)."""
    cgroup = _read(PROC / str(pid) / "cgroup")
    match = _JOB_RE.search(cgroup)
    if match:
        return match.group(1)
    return "(AutoLaunch panel)" if "/" + core.WEB_UNIT in cgroup else ""


def _user(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def listening(max_age: float = 3.0) -> list[dict]:
    """Ports in use, sorted by number. Each entry: proto, port, scope
    ('network'/'local'), addresses, user, pid, process, command, job."""
    global _cache
    with _cache_lock:
        if time.time() - _cache[0] < max_age:
            return _cache[1]
        sockets = _sockets()
        owners = _socket_owners({s["inode"] for s in sockets})
        merged: dict[tuple, dict] = {}
        for sock in sockets:
            pid = owners.get(sock["inode"], 0)
            key = (sock["proto"], sock["port"], pid, sock["uid"])
            entry = merged.get(key)
            if entry is None:
                entry = merged[key] = {
                    "proto": sock["proto"], "port": sock["port"], "scope": "local",
                    "addresses": [], "user": _user(sock["uid"]), "pid": pid,
                    "process": _read(PROC / str(pid) / "comm") if pid else "",
                    "command": _read(PROC / str(pid) / "cmdline")[:200] if pid else "",
                    "job": _job_of(pid) if pid else "",
                }
            if sock["address"] not in entry["addresses"]:
                entry["addresses"].append(sock["address"])
            if _scope(sock["address"]) == "network":
                entry["scope"] = "network"
        result = sorted(merged.values(), key=lambda e: (e["port"], e["proto"], e["pid"]))
        _cache = (time.time(), result)
        return result


def by_job(entries: list[dict] | None = None) -> dict[str, list[dict]]:
    """job name -> its ports, as [{proto, port, scope}, ...]."""
    result: dict[str, list[dict]] = {}
    for entry in listening() if entries is None else entries:
        if entry["job"] and not entry["job"].startswith("("):
            ports = result.setdefault(entry["job"], [])
            item = {"proto": entry["proto"], "port": entry["port"], "scope": entry["scope"]}
            if item not in ports:
                ports.append(item)
    return result


def describe(ports: list[dict]) -> str:
    """'8080, 9000/udp (this machine only)' for CLI and GUI."""
    parts = []
    for p in ports:
        text = str(p["port"]) + ("" if p["proto"] == "tcp" else "/" + p["proto"])
        parts.append(text + (" (this machine only)" if p["scope"] == "local" else ""))
    return ", ".join(parts)
