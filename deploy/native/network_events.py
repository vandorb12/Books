"""DEC-NET-003. Administrative network history, outside the financial book.

The root preparer holds the network lock. Observations are advisory only.
Without systemd-networkd lease metadata, DHCP server changes are unknown.
"""
import ipaddress
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
from datetime import datetime, timezone


def _routes(family):
    result = subprocess.run(["/usr/sbin/ip", "-j", family, "route", "show", "default"],
                            capture_output=True, timeout=3, check=True)
    return json.loads(result.stdout)


def _server(interface):
    index = socket.if_nametoindex(interface)
    lease = Path("/run/systemd/netif/leases") / str(index)
    for line in lease.read_text(encoding="utf8").splitlines():
        if line.startswith("SERVER_ADDRESS="):
            return str(ipaddress.IPv4Address(line.split("=", 1)[1]))
    return None


def observe(interfaces, *, routes=_routes, server=_server, ipv6=True):
    """Keep only gateway and DHCP server addresses on approved interfaces."""
    signals = {}
    for family in (("-4", "-6") if ipv6 else ("-4",)):
        try:
            found = {}
            for row in routes(family):
                name = row.get("dev")
                if name in interfaces and row.get("gateway"):
                    gateway = str(ipaddress.ip_address(row["gateway"]))
                    found.setdefault(name, set()).add(gateway)
            for name, values in found.items():
                signals[f"{name}/gateway{family}"] = sorted(values)
        except (OSError, ValueError, subprocess.SubprocessError, TypeError, AttributeError):
            continue
    for name in interfaces:
        try:
            value = server(name)
            if value:
                signals[f"{name}/dhcp"] = [str(ipaddress.IPv4Address(value))]
        except (OSError, ValueError):
            continue
    return signals


def record(control, installation_id, status, approvals, *, signals, actor, action):
    """Append changes only. Missing optional observations never erase a baseline."""
    def pairs(items):
        return sorted([item["interface"], item["subnet"]] for item in items)

    path = Path(control) / "events.sqlite3"
    if path.is_symlink():
        raise ValueError("Refusing a linked network history")
    if not path.exists():
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    info = path.stat()
    if (not path.is_file() or info.st_nlink != 1 or
            (os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
        raise ValueError("Network history must be a private operator file")
    db = sqlite3.connect(path, timeout=1)
    try:
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS event(
                id INTEGER PRIMARY KEY, installation TEXT, at TEXT, actor TEXT,
                action TEXT, snapshot TEXT, warnings TEXT)""")
            row = db.execute("SELECT installation,snapshot FROM event ORDER BY id DESC LIMIT 1").fetchone()
            if row and row[0] != installation_id:
                raise ValueError("Network history belongs to another installation")
            previous = json.loads(row[1]) if row else {}
            active = pairs(approvals)
            names = {name for name, subnet in active}
            known = {key: val for key, val in previous.get("signals", {}).items()
                     if key.partition("/")[0] in names}
            changes = sorted(k for k in signals if k in known and signals[k] != known[k])
            kind = "approved" if status["status"] == "auto-selected" else status["status"]
            current = {"approved": active, "pending": pairs(status.get("pending", [])),
                       "links": sorted(status.get("links", [])), "status": kind,
                       "signals": {**known, **signals}}
            if current == previous and action in ("prepare", "refresh"):
                return []
            db.execute("INSERT INTO event VALUES(NULL,?,?,?,?,?,?)", (
                installation_id, datetime.now(timezone.utc).isoformat(), actor, action,
                json.dumps(current, sort_keys=True), json.dumps(changes)))
            return changes
    finally:
        db.close()
