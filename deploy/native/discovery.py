"""Optional, unprivileged Avahi publisher. One group per Books service lifetime."""
import json
from pathlib import Path
import re
import socket
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import installation

AVAHI = "org.freedesktop.Avahi"


def plan(path, runtime, index=socket.if_nametoindex):
    profile = installation.load_profile(path)
    host = profile["host"]
    if (profile["mode"] != "builtin" or installation.expert_http(path, profile)
            or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.local", host)):
        return ()
    listener, _ = installation.load_listener(runtime, profile["installation_id"], profile["ipv6"])
    if not listener:
        return ()
    target = runtime / "discovery.json"
    if target.is_symlink() or not target.is_file():
        return ()
    pairs = json.loads(target.read_text())
    if pairs["listener"] != listener or pairs["host"] != host:
        return ()
    return tuple((index(name), int(":" in ip), host, ip)
                 for name, ip in pairs["routes"] if ip in listener["addresses"])


def publish(group, entries):
    # Avahi AddAddress, interface index and protocol per record.
    # 16 suppresses reverse aliases for an address already named by the host.
    for interface, protocol, host, address in entries:
        if interface <= 0:
            raise ValueError("Unspecified interface")
        group.AddAddress(interface, protocol, 16, host, address)
    group.Commit()


def main():
    path = Path("/etc/books/installation.json")
    runtime = Path("/run/books-network")
    entries = plan(path, runtime)
    if not entries:
        return
    import dbus
    bus = dbus.SystemBus()
    server = dbus.Interface(bus.get_object(AVAHI, "/"), AVAHI + ".Server")
    group = dbus.Interface(bus.get_object(AVAHI, server.EntryGroupNew()), AVAHI + ".EntryGroup")
    try:
        publish(group, entries)
        while group.GetState() in (1, 2) and entries == plan(path, runtime):
            time.sleep(5)
        if group.GetState() != 2:
            raise RuntimeError("Name collision or discovery unavailable")
    finally:
        group.Free()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit("Local discovery failed or name already taken. Keep using the approved IP link.")
