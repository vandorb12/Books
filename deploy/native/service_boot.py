"""Start the root-side network preparation of a native Books installation (M12-008).

`service_boot.py` is the minimal root helper wired into `books.service` as a
fixed-path `ExecStartPre=+` (no shell, no env overrides): it runs once before
the web service starts, serializes against every other preparation or operator
selection through one lock file in the control directory, and calls
`network_boot.prepare` — or `network_boot.select_networks` for the explicit
operator form `service_boot.py select IFACE ...`, which only root may run.
Paths are fixed constants named in `main`; the unit, not the environment,
decides them.

A proxy installation is passed through unchanged (DEC-NET-001): the profile is
read, the no-op guidance is printed, and nothing is created. A built-in
installation requires the prepared root-only control directory
(`/var/lib/books-network`), creates or validates the runtime directory
(`/run/books-network`) as effective-user-owned, service-group-readable 0o750
for the `books` account, and uses the dedicated CA directory
(`/var/lib/books-ca`). The web service itself stays nonroot with only
CAP_NET_BIND_SERVICE for 443 and never reads the CA directory.

The report goes to stdout — the journal for the service, the console for an
operator run: the status, its guidance, each usable HTTPS link, candidate and
pending interface names, and the public root's SHA-256 beside a plain trust
instruction (DEC-NET-002). No pairing code, bootstrap value, key material or
book data is printed. `waiting`, `closed` and `operator-required` (ambiguous)
exit non-zero, so the unit's existing 10s restart retries a delayed DHCP
lease without a reinstall (DEC-NET-007).

Beside the journal report, at actual built-in `prepare` startup only and only
on a successful preparation that names the public root's SHA-256 and at least
one validated canonical private-IP HTTPS link (IPv6 bracketed), a short
sanitized notice — labeled prepared, never server-ready — is also written
best effort straight to `/dev/console` (DEC-NET-002): a nonblocking,
no-controlling-terminal, no-follow open of a character device, silent on any
failure so a failing or absent console can never block the boot, fail it or
spam it through the 10s restart retries. No guidance, error text or other
status field reaches the console, and nothing is ever written for `proxy`,
`select`, `waiting`, `closed`, `operator-required` or `await-approval`. The
notice is an explicit opt-in from `main` only; `boot` stays silent unless a
console writer is injected, and the device access itself is injectable.

`service_boot.py refresh` (M12-009 round B, DEC-NET-003 and DEC-NET-008) is the
periodic timer path: under the same boot lock it reruns the same approved-pair
matching, expiry stamps and CA handling that `prepare` uses (network_boot), so
a quiet but connected network persists its last-seen stamp on every tick. Only
when the published listener or serving leaf pair actually changed, and only
after the lock is released, it arranges one fixed `systemctl --no-block
try-restart books.service` so the service reruns preparation, start and host
checks. A lost last route or an expired approval fails closed: the listener is
removed and the arranged restart stays failing, and the unit's own RestartSec
retries resume service when the network returns or an operator reapproves.
Unchanged inputs, pending routes, absent initial setup, a transient discovery
failure, a control state needing review and a recorded maintenance hold never
restart anything; a proxy installation stays a no-op. The systemctl call is a
fixed argument list, never a shell, and injectable for tests; the console
notice is never written for `refresh`.

Contract: DEC-NET-001, DEC-NET-002, DEC-NET-003, DEC-NET-007, DEC-NET-008,
DEC-NET-010; M12_TICKETS.md §Guided trust, §First-boot selection,
§Balanced network changes and §Approval expiration. The launcher's
consumption of the published listener and leaf (server.py), the browser
installer slice, the gateway-change warning and the durable change audit are
outside this module.
"""
import sqlite3
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

APP = Path(__file__).resolve().parent
sys.path[:0] = [str(APP), str(APP / "vendor")]
import installation  # noqa: E402  (stdlib only)
import issuer  # noqa: E402  (its cryptography imports happen inside its functions)
import maintenance  # noqa: E402  (stdlib only)
import network_events  # noqa: E402
import network_boot  # noqa: E402  (the preparation contract lives there)

PROFILE = "/etc/books/installation.json"
CONTROL_DIR = "/var/lib/books-network"
RUNTIME_DIR = "/run/books-network"
CA_DIR = "/var/lib/books-ca"
SERVICE_GROUP = "books"
LOCK_FILE = "boot.lock"
LOCK_TIMEOUT_SECONDS = 30.0
USAGE = ("usage: service_boot.py prepare | service_boot.py select IFACE [IFACE ...] "
         "| service_boot.py refresh")
SERVING = ("auto-selected", "approved")
RELOAD_STATUSES = frozenset({"approved", "auto-selected", "await-approval"})
SYSTEMCTL = ("systemctl", "--no-block", "try-restart", "books.service")
SYSTEMCTL_TIMEOUT_SECONDS = 30.0
TRUST_INSTRUCTION = ("Compare this fingerprint with the value the device shows before installing "
                     "the root certificate; if it differs, stop and re-check this installation "
                     "before entering the pairing code.")
CONSOLE_DEVICE = "/dev/console"
CONSOLE_LABEL = "books network prepared"
CONSOLE_FLAGS = (os.O_WRONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
                 | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
CONSOLE_FINGERPRINT = re.compile(r"[0-9a-f]{64}")


class ServiceBootError(Exception):
    """The root-side startup inputs or directories are not valid."""


def _group_id(group):
    """Use the OS group database, or a numeric id for disposable fixtures."""
    if isinstance(group, int):
        return group
    if os.name != "posix":
        return -1
    import grp
    try:
        return grp.getgrnam(group).gr_gid
    except KeyError as exc:
        raise ServiceBootError(f"the service group {group} does not exist") from exc


def _prepare_runtime(runtime_dir, group):
    """Create or validate the runtime directory: owned by the effective user (root for
    the service), service-group-readable 0o750, never reached through a symlink."""
    path = Path(runtime_dir)
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        raise ServiceBootError("the runtime path passes through a symlink")
    if path.is_dir():
        network_boot._check_runtime_dir(path)
        if os.name == "posix" and path.stat().st_gid != _group_id(group):
            raise ServiceBootError("the runtime directory has the wrong service group")
        return
    if path.exists():
        raise ServiceBootError("the runtime path exists but is not a directory")
    gid = _group_id(group)
    path.mkdir(mode=0o750)
    try:
        if os.name == "posix":
            os.chown(path, -1, gid)
        path.chmod(0o750)
    except OSError:
        path.rmdir()
        raise


def _root_fingerprint(ca_dir):
    """The public root's SHA-256 (DEC-NET-002): read-only, printed for the guided trust
    step, empty when this installation has no authority material to name."""
    cert_path = Path(ca_dir) / issuer.CA_CERT
    if cert_path.is_symlink() or not cert_path.is_file():
        return ""
    try:
        from cryptography import x509
        return issuer.fingerprint(x509.load_pem_x509_certificate(cert_path.read_bytes()))
    except (OSError, ValueError, TypeError):
        return ""


def _canonical_link(link):
    """Return the canonical private-IP HTTPS form of `link` (IPv6 bracketed, port 443),
    or None when it is not exactly that: https scheme, a private IPv4 or IPv6 literal,
    default or 443 port, no path beyond `/`, no query, fragment, userinfo or embedded
    control character. Only a returned canonical string may reach the console."""
    if not isinstance(link, str) or not link.isascii() or not link.isprintable():
        return None
    try:
        parts = urlsplit(link)
        port = parts.port
    except ValueError:
        return None
    if (parts.scheme != "https" or parts.path not in ("", "/") or parts.query or parts.fragment
            or parts.username is not None or parts.password is not None or not parts.hostname
            or port not in (None, installation.HTTPS_PORT)):
        return None
    address = installation.private_literal(parts.hostname)
    if not address:
        return None
    host = f"[{address}]" if ":" in address else address
    return f"https://{host}:{installation.HTTPS_PORT}/"


def _console_lines(status, fingerprint):
    """The sanitized console notice lines, or () when nothing may be written: only a
    serving preparation with a valid public-root SHA-256 and at least one validated
    canonical private-IP HTTPS link produces a notice, labeled prepared — never
    server-ready — and it carries no guidance, error text or other status field."""
    if str(status.get("status")) not in SERVING:
        return ()
    if not isinstance(fingerprint, str) or not CONSOLE_FINGERPRINT.fullmatch(fingerprint):
        return ()
    links = [canonical for canonical in (_canonical_link(link) for link in status.get("links", ()))
             if canonical]
    if not links:
        return ()
    return (CONSOLE_LABEL, "public root SHA-256: " + fingerprint,
            *(("usable link: " + link) for link in links))


def _open_console_device(device):
    """Open the console for writing without blocking, without claiming a controlling
    terminal and without following a symlink; injectable so tests never touch a device."""
    return os.open(device, CONSOLE_FLAGS)


def _is_console_device(fd):
    """The opened descriptor must be a character device, never a planted regular file."""
    return stat.S_ISCHR(os.fstat(fd).st_mode)


def _console_notice(lines, device=CONSOLE_DEVICE):
    """Best-effort sanitized notice written straight to the console character device.

    Returns True only when every line landed. Any failure is silent: the notice never
    blocks, never fails the boot and is never retried or reported, so a unit restarting
    every 10s cannot spam a failing or absent console.
    """
    try:
        fd = _open_console_device(device)
    except OSError:
        return False
    try:
        if not _is_console_device(fd):
            return False
        message = "".join(line + "\n" for line in lines).encode("utf-8")
        return os.write(fd, message) == len(message)
    except OSError:
        return False
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _report(status, ca_dir):
    """Print the boot report to stdout (journal and console alike) and map the status
    to an exit code. Only a serving status exits 0; proxy is a clean no-op."""
    kind = str(status["status"])
    print("network status: " + kind, flush=True)
    if status.get("guidance"):
        print(status["guidance"], flush=True)
    for link in status.get("links", ()):
        print("usable link: " + link, flush=True)
    if status.get("candidates"):
        print("candidate interfaces: " + ", ".join(status["candidates"]), flush=True)
    if status.get("pending"):
        print("discovered, awaiting approval: " + ", ".join(
            item["interface"] + " " + item["subnet"] for item in status["pending"]), flush=True)
    if status.get("expired"):
        print("expired approvals: " + ", ".join(
            item["interface"] + " " + item["subnet"] for item in status["expired"]), flush=True)
    if kind in SERVING:
        fingerprint = _root_fingerprint(ca_dir)
        if fingerprint:
            print("public root SHA-256: " + fingerprint, flush=True)
            print(TRUST_INSTRUCTION, flush=True)
        return 0
    return 0 if kind == "proxy" else 1


def _history(control, profile, status, command, runner):
    try:
        ident = profile["installation_id"]
        record = network_boot._read_record(control, ident)
        if not record:
            return
        pairs = record["approvals"]
        names = {item["interface"] for item in pairs}
        signals = network_events.observe(names, ipv6=profile["ipv6"]) if runner is None else {}
        actor = "console operator" if command == "select" else "system"
        changed = network_events.record(control, ident, status, pairs, signals=signals,
                                        action=command, actor=actor)
        if changed:
            print("Network warning: gateway or DHCP server changed for " + ", ".join(changed)
                  + ". Review the network. Existing approvals are unchanged.", flush=True)
    except (OSError, ValueError, sqlite3.Error, network_boot.NetworkBootError) as exc:
        print("Network history unavailable: " + str(exc)[:120], flush=True)


def boot(command, interfaces=(), *, profile_path=PROFILE, control_dir=CONTROL_DIR,
         runtime_dir=RUNTIME_DIR, ca_dir=CA_DIR, group=SERVICE_GROUP,
         runner=None, now=None, lock_timeout=LOCK_TIMEOUT_SECONDS, console_writer=None):
    """Run one root-side preparation (or operator selection) and print its report.

    Returns the exit code: 0 for `proxy`, `auto-selected` and `approved`; non-zero for
    `waiting`, `closed`, `operator-required` and `await-approval`, so the unit's
    RestartSec=10s retries a delayed DHCP lease. The paths, group, runner and clock are
    injectable for synthetic fixtures; `main` never passes anything but its constants,
    apart from its explicit console-writer opt-in. The console notice only ever fires on
    a successful built-in `prepare`, never on `select`, and a failing injected writer
    cannot change the boot result.
    """
    try:
        profile = installation.load_profile(profile_path)
    except installation.InstallationError as problem:
        print("network preparation refused: " + str(problem), flush=True)
        return 1
    if profile["mode"] == "proxy":
        print(network_boot.PROXY_GUIDANCE, flush=True)
        return 0
    control = Path(control_dir)
    if control.is_symlink() or not control.is_dir():
        print("network preparation refused: no root-only control directory is prepared at "
              + str(control) + "; the installer prepares it outside book storage.", flush=True)
        return 1
    try:
        network_boot._private(control, "control directory")
        network_boot._owned(control, "control directory")
    except network_boot.NetworkBootError as problem:
        print("network preparation refused: " + str(problem), flush=True)
        return 1
    lock = None
    try:
        lock = maintenance.FileLock.acquire(control / LOCK_FILE, "exclusive", timeout=lock_timeout)
        if lock is None:
            print("network preparation refused: another network preparation or operator "
                  "selection already holds the lock.", flush=True)
            return 1
        _prepare_runtime(runtime_dir, group)
        if command == "prepare":
            status = network_boot.prepare(profile_path, control, Path(runtime_dir), Path(ca_dir),
                                          runner=runner, now=now)
        else:
            status = network_boot.select_networks(profile_path, control, Path(runtime_dir),
                                                  Path(ca_dir), list(interfaces),
                                                  runner=runner, now=now)
        _history(control, profile, status, command, runner)
    except (ServiceBootError, maintenance.MaintenanceError, network_boot.NetworkBootError,
            installation.InstallationError, OSError, ValueError) as problem:
        print("network preparation refused: " + str(problem), flush=True)
        return 1
    finally:
        if lock is not None:
            lock.release()
    if str(status["status"]) in SERVING and installation.expert_http(profile_path, profile):
        print("WARNING Expert HTTP exposes passwords and financial records.", flush=True)
        for link in status["links"]:
            safe = _canonical_link(link)
            if safe:
                print(safe.replace("https://", "http://").replace(":443/", ":8081/"), flush=True)
        return 0
    code = _report(status, ca_dir)
    if command == "prepare" and code == 0 and console_writer is not None:
        lines = _console_lines(status, _root_fingerprint(ca_dir))
        if lines:
            try:
                console_writer(lines)
            except OSError:
                pass
    return code


def _run_systemctl(argv):
    """One fixed systemctl invocation through a safe subprocess (a fixed argument list,
    never a shell); injectable so tests never run a real command."""
    return subprocess.run(list(argv), capture_output=True, text=True,
                          timeout=SYSTEMCTL_TIMEOUT_SECONDS)


def _published(runtime_dir):
    """A safe read-only view of what is published for the launcher: the listener's
    addresses and the serving pair's digests, each None when absent, unreadable or
    planted as a symlink. Used only to decide whether a graceful reload is warranted;
    it never follows a link and never writes."""
    directory = Path(runtime_dir)
    listener = directory / installation.LISTENER_FILE
    addresses = None
    if not listener.is_symlink() and listener.is_file():
        try:
            addresses = tuple(json.loads(listener.read_text(encoding="utf-8")).get("addresses", ()))
        except (OSError, ValueError, AttributeError):
            addresses = None
    pair = []
    for name in (installation.LEAF_CERT, installation.LEAF_KEY):
        path = directory / name
        if path.is_symlink() or not path.is_file():
            pair.append(None)
            continue
        try:
            pair.append(hashlib.sha256(path.read_bytes()).hexdigest())
        except OSError:
            pair.append(None)
    return (addresses, tuple(pair))


def refresh(*, profile_path=PROFILE, control_dir=CONTROL_DIR, runtime_dir=RUNTIME_DIR,
            ca_dir=CA_DIR, group=SERVICE_GROUP, runner=None, now=None,
            lock_timeout=LOCK_TIMEOUT_SECONDS, systemctl=_run_systemctl, hold_reader=None):
    """Run one periodic private-address refresh and print its journal report.

    The refresh reuses the prepared control and runtime directories, the same boot lock
    and `network_boot.prepare` unchanged: approved pair matching, DEC-NET-008 expiry and
    the installation's CA decide, and a present approved network refreshes its last-seen
    stamp even when nothing else changes. A reload is arranged only when the published
    listener or serving pair actually changed and the new status is conclusive
    (`approved`, `auto-selected`, `await-approval`); `waiting` (transient discovery) and
    `closed` (control state for operator review) never restart a serving book from the
    timer, and absent initial setup creates nothing. A recorded maintenance hold defers
    the reload: the refreshed material waits for the next service start. The exit code
    is 0 for every normal status — including `await-approval`, whose fail-closed effect
    is the removed listener plus the arranged restart — and 1 only when the invocation
    itself is refused. Paths, group, runner, clock, lock timeout, systemctl runner and
    hold reader are injectable for synthetic fixtures; `main` passes only its constants.
    """
    try:
        profile = installation.load_profile(profile_path)
    except installation.InstallationError as problem:
        print("network refresh refused: " + str(problem), flush=True)
        return 1
    if profile["mode"] == "proxy":
        print(network_boot.PROXY_GUIDANCE, flush=True)
        return 0
    control = Path(control_dir)
    if control.is_symlink() or not control.is_dir():
        print("network refresh refused: no root-only control directory is prepared at "
              + str(control) + "; initial setup prepares it outside book storage.", flush=True)
        return 1
    try:
        network_boot._private(control, "control directory")
        network_boot._owned(control, "control directory")
    except network_boot.NetworkBootError as problem:
        print("network refresh refused: " + str(problem), flush=True)
        return 1
    if not (control / network_boot.APPROVALS_FILE).is_file():
        print("network refresh: this installation has no recorded network approvals yet; "
              "initial setup prepares them when the service starts.", flush=True)
        return 0
    lock = None
    try:
        lock = maintenance.FileLock.acquire(control / LOCK_FILE, "exclusive", timeout=lock_timeout)
        if lock is None:
            print("network refresh refused: another network preparation or operator selection "
                  "already holds the lock.", flush=True)
            return 1
        _prepare_runtime(runtime_dir, group)
        before = _published(runtime_dir)
        status = network_boot.prepare(profile_path, control, Path(runtime_dir), Path(ca_dir),
                                      runner=runner, now=now)
        after = _published(runtime_dir)
        _history(control, profile, status, "refresh", runner)
        pending = control / "restart-pending"
        if before != after and status["status"] in RELOAD_STATUSES:
            network_boot._atomic_write(pending, "changed", 0o600)
        retry = pending.is_file()
    except (ServiceBootError, maintenance.MaintenanceError, network_boot.NetworkBootError,
            installation.InstallationError, OSError, ValueError) as problem:
        print("network refresh refused: " + str(problem), flush=True)
        return 1
    finally:
        if lock is not None:
            lock.release()
    kind = str(status["status"])
    print("network refresh: " + kind, flush=True)
    if status.get("guidance"):
        print(status["guidance"], flush=True)
    # An invalid operator file must never prevent withdrawal of a lost route.
    if Path(profile_path).with_name(installation.HTTP_FILE).exists():
        print("WARNING Expert HTTP configuration present. Check the service journal.", flush=True)
    else:
        for link in status.get("links", ()):
            print("usable link: " + link, flush=True)
    if status.get("pending"):
        print("discovered, awaiting approval: " + ", ".join(
            item["interface"] + " " + item["subnet"] for item in status["pending"]), flush=True)
    if status.get("expired"):
        print("expired approvals: " + ", ".join(
            item["interface"] + " " + item["subnet"] for item in status["expired"]), flush=True)
    if not retry or kind not in RELOAD_STATUSES:
        return 0
    try:
        hold = (hold_reader or maintenance.read_hold)()
    except maintenance.MaintenanceError as problem:
        print("reload deferred: the maintenance record cannot be read: " + str(problem), flush=True)
        return 0
    if hold is not None:
        print("reload deferred: a maintenance hold is recorded; the refreshed listener and leaf "
              "wait for the next service start.", flush=True)
        return 0
    try:
        completed = systemctl(list(SYSTEMCTL))
    except (OSError, subprocess.SubprocessError) as problem:
        print("Reload failed, will retry: " + str(problem)[:120], flush=True)
        return 1
    if completed.returncode == 0:
        pending.unlink(missing_ok=True)
        print("reload arranged: " + " ".join(SYSTEMCTL), flush=True)
    else:
        print("reload attempt failed (exit " + str(completed.returncode) + "): "
              + (completed.stderr or completed.stdout or "").strip()[:200]
              + "; the next refresh retries.", flush=True)
        return 1
    return 0


def main(argv):
    if os.name == "posix" and os.geteuid() != 0:
        print("service_boot.py runs only as root.", file=sys.stderr, flush=True)
        return 1
    if (not argv or argv[0] not in ("prepare", "select", "refresh")
            or (argv[0] == "select" and len(argv) < 2)):
        print(USAGE, file=sys.stderr, flush=True)
        return 1
    if argv[0] == "refresh":
        return refresh()
    return boot(argv[0], argv[1:], console_writer=_console_notice)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
