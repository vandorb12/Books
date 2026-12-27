"""Local host operator commands. DEC-NET-004/010. No Django or book access."""
import argparse
import json
from contextlib import contextmanager
from getpass import getpass
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile

APP = Path(__file__).resolve().parent
sys.path[:0] = [str(APP), str(APP / "vendor")]
import ca_recovery
import installation
import issuer
import maintenance
import network_boot
import network_events
import service_boot


@contextmanager
def locked(control):
    if not control.is_dir() or any(p.is_symlink() for p in (control, *control.parents)):
        raise ValueError("Missing or linked network control directory")
    network_boot._private(control, "network control")
    network_boot._owned(control, "network control")
    lock = maintenance.FileLock.acquire(control / service_boot.LOCK_FILE, "exclusive", timeout=10)
    if lock is None:
        raise ValueError("Another network operation is in progress. Try again.")
    try:
        yield
    finally:
        lock.release()


def services_stopped():
    for name in ("books.service", "books-network-refresh.timer", "books-network-refresh.service"):
        result = subprocess.run(["/usr/bin/systemctl", "show", "--property=ActiveState",
                                 "--value", name], capture_output=True, text=True, timeout=10)
        if result.returncode or result.stdout.strip() not in {"inactive", "failed"}:
            raise ValueError("Stop Books and its network refresh timer and service first.")


def certificate(command, name, *, profile_path, control, ca, runtime,
                prompt=input, secret=getpass, stopped=services_stopped):
    """Read secrets only from the terminal. Confirm replacement against the original pin."""
    profile = installation.load_profile(profile_path)
    ident = profile["installation_id"]
    if profile["mode"] != "builtin" or not ident:
        raise ValueError("This operation requires an initialized built-in HTTPS installation.")
    if command not in {"ca-export", "ca-check", "ca-restore", "ca-replace"}:
        raise ValueError("Unknown certificate operation")
    replacing = command == "ca-replace"
    if not replacing and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name or ""):
        raise ValueError("Choose a short package name using letters, numbers, - or _.")
    writing = command in ("ca-restore", "ca-replace")
    if writing:
        stopped()
        known = prompt("Enter the recorded root SHA-256 from your independent records: ")
        known = known.strip().lower().replace(":", "")
    if replacing:
        if prompt("All devices will need new trust. Type REPLACE ROOT to continue: ") != "REPLACE ROOT":
            raise ValueError("Replacement cancelled.")
    else:
        password = secret("Recovery passphrase: ")
        if not password or (command == "ca-export" and password != secret("Repeat passphrase: ")):
            raise ValueError("Missing or mismatched passphrase.")

    with locked(control):
        if installation.load_profile(profile_path) != profile:
            raise ValueError("The installation changed. Start again.")
        record = network_boot._read_record(control, ident)
        if not record or not record["ca_sha256"] or network_boot._read_fresh(control):
            raise ValueError("The installed root fingerprint is missing or setup is incomplete.")
        pin = record["ca_sha256"]
        if writing:
            stopped()
            if known != pin:
                raise ValueError("The recorded fingerprint differs. Leave this installation isolated.")
            if ca.exists() or any(p.is_symlink() for p in (ca, *ca.parents)):
                raise ValueError("Preserve the current authority separately first. No overwrite allowed.")
        if not replacing:
            package = control / (name + ".books-ca")
        if command == "ca-export":
            ca_recovery.export_ca(ca, ident, package, password, pin)
            print("Encrypted package:", package)
            print("Keep a verified copy off this guest and the passphrase separately.")
        elif command == "ca-check":
            ca_recovery.verify_ca(package, ident, password, pin)
        else:
            with tempfile.TemporaryDirectory(dir=ca.parent) as folder:
                stage = Path(folder) / "authority"
                if replacing:
                    _, cert, _ = issuer.load_or_create_ca(stage, ident)
                    pin = issuer.fingerprint(cert)
                else:
                    ca_recovery.restore_ca(package, ident, password, pin, stage)
                    network_boot._load_ca(stage, ident, record, False)
                network_boot._safe_invalidate(runtime)
                if ca.exists() or ca.is_symlink():
                    raise ValueError("Authority path changed. No overwrite allowed.")
                stage.rename(ca)
                if replacing:
                    try:
                        network_boot._write_record(control, dict(record, ca_sha256=pin))
                    except Exception:
                        ca.rename(stage)
                        raise
                    print("Remove the former root from every device and enroll the new one.")
            print("Keep the guest isolated until its network approvals have been reviewed.")
        network_events.record(control, ident, {"status": command}, record["approvals"],
                              signals={}, actor="console operator", action=command)
        print("Public root SHA-256:", pin)
        return pin


def network_command(argv, *, decide=None, prompt=input):
    """Use the same revision-checked decision as the local web bridge."""
    import network_operator as operator
    decide = decide or operator.decide
    parser = argparse.ArgumentParser(prog="books_admin.py network")
    parser.add_argument("action", nargs="?", default="menu",
                        choices=["menu", "status", "review-restore", *operator.PAIRS, *operator.CHOICES])
    parser.add_argument("values", nargs="*")
    args = parser.parse_args(argv)
    while True:
        view = decide({"action": "status"})
        if args.action == "status":
            print(json.dumps(view, indent=2))
            return
        action, values = args.action, args.values
        if action == "menu":
            print("\nBooks network administration")
            print("Policy", view["policy"], "· Web decisions", "on" if view["web"] else "off",
                  "· Expiry after", view["absence"], "days absent")
            for category in ("approved", "pending", "denied", "missing"):
                for item in view[category]:
                    print(category, repr(item["interface"]), item["subnet"],
                          item.get("last_seen", ""), item.get("expires", ""))
            choices = []
            for verb, category in (("approve", "pending"), ("deny", "pending"),
                                   ("revoke", "approved"), ("reconsider", "denied")):
                choices.extend((verb, [pair["interface"], pair["subnet"]]) for pair in view[category])
            for key, options in operator.CHOICES.items():
                choices.extend((key, [value]) for value in options)
            for index, (verb, fields) in enumerate(choices, 1):
                print(index, verb, *(repr(f) for f in fields))
            pick = prompt("Choose a number or press Enter to exit: ").strip()
            if not pick:
                return
            if not pick.isdecimal() or not 1 <= int(pick) <= len(choices):
                continue
            action, values = choices[int(pick) - 1]
            if prompt("Apply this decision? [y/N] ").lower() != "y":
                continue
        message = dict(action=action, revision=view["revision"])
        if action in operator.PAIRS and len(values) == 2:
            message.update(interface=values[0], subnet=values[1])
        elif action in operator.CHOICES and len(values) == 1:
            message.update(value=values[0])
        elif action == "review-restore" and not values:
            services_stopped()
            print(json.dumps(view, indent=2))
            message.update(value=prompt("Type ISOLATED to withdraw all restored approvals and web access: "))
        else:
            parser.error("Supply an interface and subnet, or a setting value. Run network for a menu.")
        if action == "revoke":
            # DEC-NET-008. Drain the old listener before saving revocation.
            # Never start a service which was deliberately stopped.
            ctl = ["/usr/bin/systemctl"]
            state = subprocess.run(ctl + ["show", "--property=ActiveState", "--value",
                                          "books.service"], capture_output=True,
                                   text=True, check=True, timeout=10).stdout.strip()
            if state not in {"active", "inactive", "failed", "activating"}:
                raise ValueError("Books is changing state. Check the service and retry.")
            resume = state in {"active", "activating"}
            if resume:
                subprocess.run(ctl + ["stop", "books.service"], check=True, timeout=100)
            try:
                decide(message)
            finally:
                if resume:
                    subprocess.run(ctl + ["--no-block", "start", "books.service"],
                                   check=True, timeout=10)
        else:
            decide(message)
        print("Decision saved. Running services refresh within the next timer cycle.")
        if args.action != "menu":
            return


def main(argv):
    if os.name != "posix" or os.geteuid() != 0:
        raise SystemExit("Run from an authenticated root console.")
    if argv[:1] in (["network"], ["access"]):
        try:
            if argv[0] == "access":
                if len(argv) != 1 or not sys.stdin.isatty():
                    raise ValueError("Open access from an authenticated interactive console without arguments.")
                import access_menu
                return access_menu.menu()
            return network_command(argv[1:])
        except (ValueError, OSError, sqlite3.Error, EOFError, maintenance.MaintenanceError,
                installation.InstallationError, network_boot.NetworkBootError,
                network_boot.netsel.NetworkSelectionError, subprocess.SubprocessError) as exc:
            raise SystemExit(str(exc)) from None
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["ca-export", "ca-check", "ca-restore", "ca-replace"])
    parser.add_argument("name", nargs="?", help="package name without extension")
    args = parser.parse_args(argv)
    if not sys.stdin.isatty():
        parser.error("Use an interactive terminal for certificate recovery.")
    if args.command == "ca-replace" and args.name:
        parser.error("Replacement does not take a package name.")
    try:
        certificate(args.command, args.name, profile_path=Path(service_boot.PROFILE),
                    control=Path(service_boot.CONTROL_DIR), ca=Path(service_boot.CA_DIR),
                    runtime=Path(service_boot.RUNTIME_DIR))
    except (ValueError, OSError, sqlite3.Error, EOFError, maintenance.MaintenanceError,
            installation.InstallationError, network_boot.NetworkBootError, issuer.IssuerError,
            ca_recovery.RecoveryError, subprocess.SubprocessError) as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main(sys.argv[1:])
