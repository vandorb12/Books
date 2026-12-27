"""Prepare the built-in HTTPS private listener (M12-008, root side).

`prepare` is the root-side boot routine that turns live network discovery
(network_selection) and this installation's certificate authority (issuer)
into a published listener for the launcher to read. It is called from root
tooling at installation and at boot, never from the web application, and it
opens no book, binds no socket and starts no service: the launcher keeps
reading `listener.json` and the leaf pair through `installation.load_listener`
and `installation.load_tls_pair` (M12-009).

State lives in one root-only control directory, separate from book storage.
`fresh` names the installation id once — the installer creates it, and the
first automatic or operator selection consumes it. `approvals.json` records
approved (interface, subnet) pairs with the wall time each was last present,
the configured absence period (DEC-NET-008: 7, 14, 30 (default) or 60 days)
and this installation's certificate-authority fingerprint (DEC-NET-002).
Elapsed calendar time since an approved network was last present counts
toward expiry, including shutdown time (DEC-NET-009); an expired approval
moves to history and never renews itself. A restore with neither marker nor
record is refused rather than guessed, and a missing or changed issuer fails
closed rather than replacing the authority (DEC-NET-010).

First boot (DEC-NET-007): one eligible interface is selected automatically
exactly once; several stay closed until an authenticated operator calls
`select_networks` from the console; none keeps waiting and retries on a
later invocation. Selection is recorded, so an existing installation never
repeats automatic selection when its approved network disappears, and a
newly discovered interface stays pending until explicit approval
(DEC-NET-003). An existing listener and leaf pair are kept only when the
leaf verifies as issued by this installation's authority, its subject
alternative names match the issuer coverage exactly (a changed hostname or
a foreign issuer reissues) and it is more than seven days from expiry on
the actual UTC clock; the injected clock governs approval expiry only. A
first-boot marker never re-runs automatic selection while any record is
persisted. The listener is published only after a validated leaf issue and
is removed only when that removal is safe — never through a symlinked,
foreign-owned or group-writable runtime directory or parent — whenever an
error or a missing approval leaves nothing to serve. Control and runtime
directories are refused unless private (group-readable for the runtime
directory) and owned by the effective user, even when material is reused. Proxy profiles are a no-op (DEC-NET-001). The returned status carries
links, guidance and candidate names only: no pairing code, bootstrap value,
key material or book data.

Contract: DEC-NET-001, DEC-NET-002, DEC-NET-003, DEC-NET-007, DEC-NET-008,
DEC-NET-009 and DEC-NET-010; M12_TICKETS.md §First-boot selection,
§Approval expiration and §Disaster recovery. Console authentication, the
pending-network menu and automatic leaf renewal inside an approved pair are
M12-010.
"""
import ipaddress
import json
import os
import re
import stat
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import installation
import issuer
import network_selection as netsel

FRESH_FILE = "fresh"
APPROVALS_FILE = "approvals.json"
ABSENCE_DAYS = (7, 14, 30, 60)
DEFAULT_ABSENCE_DAYS = 30
HEX64 = re.compile(r"[0-9a-f]{64}")
REASONS = frozenset({"expired", "revoked"})
RENEW_WINDOW_DAYS = 7
RECORD_FIELDS = frozenset({"installation_id", "absence_days", "ca_sha256",
                           "selection", "approvals", "history", "administration"})

PROXY_GUIDANCE = ("This installation serves behind its existing external proxy; "
                  "no built-in listener is prepared.")
RESTORE_GUIDANCE = ("Neither a first-boot marker nor a recorded approvals file was found. "
                    "A restored installation is never guessed: an operator must review the "
                    "recovery and select networks explicitly.")
NO_ISSUER_GUIDANCE = ("This installation's certificate authority is missing from its dedicated "
                      "directory; restoring it from the recovery package or re-enrolling every "
                      "device is a deliberate operator decision, not a boot-time one.")
CHANGED_ISSUER_GUIDANCE = ("This installation's certificate authority fingerprint no longer "
                           "matches the recorded approvals; access stays closed until an "
                           "operator reviews the authority.")
NO_FINGERPRINT_GUIDANCE = ("The recorded approvals name no certificate authority fingerprint; "
                           "an operator must review the control state before any network is served.")
INCONSISTENT_GUIDANCE = ("A first-boot marker and recorded approvals are both present; an "
                         "operator must review the control state before any network is served.")
DISCOVERY_GUIDANCE = ("Network discovery is unavailable; access stays closed and a later "
                      "invocation retries.")
SELECT_GUIDANCE = ("The operator-selected networks are approved; addresses update "
                   "automatically within each approved pair.")


class NetworkBootError(Exception):
    """The control state, runtime directory or selection inputs are not valid."""


def _aware(value):
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise NetworkBootError("the clock must be one timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _read_time(text, label):
    try:
        value = datetime.fromisoformat(str(text))
    except ValueError as exc:
        raise NetworkBootError(f"the {label} names no valid time") from exc
    return _aware(value)


def _private(path, label):
    if os.name == "posix" and Path(path).stat().st_mode & 0o077:
        raise NetworkBootError(f"the {label} is not root-only")


def _owned(path, label):
    if os.name == "posix" and os.stat(path).st_uid != os.geteuid():
        raise NetworkBootError(f"the {label} is not owned by the effective user preparing it")


def _read_plain(path, label):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise NetworkBootError(f"the {label} is not a regular file")
    return path.is_file()


def _read_fresh(control_dir):
    path = Path(control_dir) / FRESH_FILE
    if not _read_plain(path, "first-boot marker"):
        return ""
    _private(path, "first-boot marker")
    text = path.read_text(encoding="utf-8").strip()
    if not installation.HEX32.fullmatch(text):
        raise NetworkBootError("the first-boot marker names no installation id")
    return text


def _read_pair_entry(entry, label):
    if not isinstance(entry, dict) or set(entry) != {"interface", "subnet", "last_seen"}:
        raise NetworkBootError(f"an {label} must name exactly interface, subnet and last_seen")
    pair = netsel.normalize_approvals([entry])[0]
    pair["last_seen"] = _read_time(entry["last_seen"], label)
    return pair


def _read_record(control_dir, installation_id):
    path = Path(control_dir) / APPROVALS_FILE
    if not _read_plain(path, "approvals record"):
        return None
    _private(path, "approvals record")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as problem:
        raise NetworkBootError("the approvals record cannot be read: " + str(problem)[:120])
    if not isinstance(raw, dict):
        raise NetworkBootError("the approvals record is not an object")
    unexpected = sorted(set(raw) - RECORD_FIELDS)
    if unexpected:
        raise NetworkBootError("the approvals record names unknown fields: " + ", ".join(unexpected))
    if str(raw.get("installation_id", "")) != installation_id:
        raise NetworkBootError("the approvals record belongs to a different installation")
    days = raw.get("absence_days", DEFAULT_ABSENCE_DAYS)
    if isinstance(days, bool) or days not in ABSENCE_DAYS:
        raise NetworkBootError("the approvals record offers an absence period outside "
                               "7, 14, 30 or 60 days")
    fingerprint = raw.get("ca_sha256", "")
    if not isinstance(fingerprint, str) or (fingerprint and not HEX64.fullmatch(fingerprint)):
        raise NetworkBootError("the approvals record names no valid certificate authority fingerprint")
    selection = raw.get("selection", "")
    if selection not in ("", "operator-required"):
        raise NetworkBootError("the approvals record names an unknown selection state")
    approvals = raw.get("approvals", [])
    history = raw.get("history", [])
    if not isinstance(approvals, list) or not isinstance(history, list):
        raise NetworkBootError("the approvals record's lists are not lists")
    kept = [_read_pair_entry(entry, "approval") for entry in approvals]
    remembered = []
    for entry in history:
        if not isinstance(entry, dict) or set(entry) != {"interface", "subnet", "last_seen",
                                                          "ended", "reason"}:
            raise NetworkBootError("a history entry must name exactly interface, subnet, "
                                   "last_seen, ended and reason")
        item = _read_pair_entry({key: entry[key] for key in ("interface", "subnet", "last_seen")},
                                "history entry")
        item["ended"] = _read_time(entry["ended"], "history entry")
        reason = str(entry.get("reason", ""))
        if reason not in REASONS:
            raise NetworkBootError("a history entry names an unknown reason")
        item["reason"] = reason
        remembered.append(item)
    if selection == "operator-required" and kept:
        raise NetworkBootError(INCONSISTENT_GUIDANCE)
    admin = raw.get("administration", {})
    if "administration" in raw:
        if (not isinstance(admin, dict) or set(admin) != {"revision", "policy", "web", "denied"}
                or admin["policy"] not in ("personal", "managed")
                or type(admin["web"]) is not bool or type(admin["revision"]) is not int
                or admin["revision"] < 1 or not isinstance(admin["denied"], list)
                or netsel.normalize_approvals(admin["denied"]) != admin["denied"]):
            raise NetworkBootError("Network administration settings require operator review")
        if any(item in admin["denied"] for item in netsel.normalize_approvals(kept)):
            raise NetworkBootError("A network is both denied and approved")
    return {"installation_id": installation_id, "absence_days": days, "ca_sha256": fingerprint,
            "selection": selection, "approvals": kept, "history": remembered,
            "administration": admin}


def _atomic_write(path, text, mode, directory_gid=None):
    """Publish one control or listener file by rename; a symlink final component is
    refused, never followed, and nothing is ever truncated in place."""
    if path.is_symlink():
        raise NetworkBootError("refusing to write through a symlink: " + path.name)
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".tmp-") as stage:
        staged = Path(stage) / path.name
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        if os.name == "posix":
            flags |= os.O_NOFOLLOW
        fd = os.open(str(staged), flags, mode)
        try:
            if os.name == "posix":
                os.fchmod(fd, mode)
                if directory_gid is not None:
                    os.fchown(fd, -1, directory_gid)
            data = text.encode("utf-8")
            written = 0
            while written < len(data):
                count = os.write(fd, data[written:])
                if not count:
                    raise OSError("no write progress on network control material")
                written += count
        finally:
            os.close(fd)
        os.replace(staged, path)


def _write_record(control_dir, record):
    payload = {"installation_id": record["installation_id"],
               "absence_days": record["absence_days"],
               "approvals": [{"interface": item["interface"], "subnet": item["subnet"],
                              "last_seen": item["last_seen"].isoformat()}
                             for item in record["approvals"]],
               "history": [{"interface": item["interface"], "subnet": item["subnet"],
                            "last_seen": item["last_seen"].isoformat(),
                            "ended": item["ended"].isoformat(), "reason": item["reason"]}
                           for item in record["history"]]}
    if record.get("administration"):
        payload["administration"] = record["administration"]
    if record["ca_sha256"]:
        payload["ca_sha256"] = record["ca_sha256"]
    if record["selection"]:
        payload["selection"] = record["selection"]
    _atomic_write(Path(control_dir) / APPROVALS_FILE,
                  json.dumps(payload, indent=2, sort_keys=True) + "\n", 0o600)


def _new_record(installation_id, approvals, now, selection=""):
    return {"installation_id": installation_id, "absence_days": DEFAULT_ABSENCE_DAYS,
            "ca_sha256": "", "selection": selection,
            "approvals": [dict(pair, last_seen=now) for pair in approvals], "history": []}


def _status(kind, guidance, links=(), candidates=(), pending=(), expired=()):
    return {"status": kind, "guidance": guidance, "links": list(links),
            "candidates": list(candidates),
            "pending": [{"interface": route["interface"], "subnet": route["subnet"]}
                        for route in pending],
            "expired": [{"interface": item["interface"], "subnet": item["subnet"],
                         "last_seen": item["last_seen"].isoformat()} for item in expired]}


def _closed(guidance):
    return _status("closed", guidance)


def _safe_invalidate(runtime_dir):
    """Remove the published listener only when doing so is safe: never through a
    symlinked runtime directory or symlinked parent, never a foreign-owned or
    group/other-writable runtime directory, and never a symlinked listener. An
    unsafe listener is left untouched; the caller's status still fails closed."""
    try:
        directory = Path(runtime_dir)
        if directory.is_symlink() or not directory.is_dir():
            return
        if any(parent.is_symlink() for parent in directory.parents):
            return
        if os.name == "posix":
            info = os.stat(directory)
            if stat.S_IMODE(info.st_mode) & 0o022 or info.st_uid != os.geteuid():
                return
        path = directory / installation.LISTENER_FILE
        if path.is_symlink() or not path.is_file():
            return
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _check_runtime_dir(runtime_dir):
    """Root-owned, operator-prepared, and readable by the directory's own service
    group (M12-009): the launcher account reads the published listener and leaf."""
    if os.name != "posix":
        return
    info = os.stat(runtime_dir)
    mode = stat.S_IMODE(info.st_mode)
    if info.st_uid != os.geteuid():
        raise NetworkBootError("the runtime directory is not owned by the effective user "
                               "preparing it")
    if mode & 0o022:
        raise NetworkBootError("the runtime directory is writable by group or other; "
                               "the operator must prepare it root:books at 0o750")
    if mode & 0o050 != 0o050:
        raise NetworkBootError("the runtime directory is not readable and traversable by "
                               "its service group; the operator must prepare it at 0o750")


def _load_ca(ca_dir, installation_id, record, fresh):
    """The installation's own authority, created exactly once on a genuinely fresh
    first boot. An existing installation never creates one (DEC-NET-002 and
    DEC-NET-010: losing the issuer means every device enrolls again, so a missing
    or changed authority is an operator recovery decision, never a boot-time repair)."""
    key_path, cert_path = Path(ca_dir) / issuer.CA_KEY, Path(ca_dir) / issuer.CA_CERT
    if (not fresh or record.get("ca_sha256")) and not key_path.exists() and not cert_path.exists():
        raise NetworkBootError(NO_ISSUER_GUIDANCE)
    private_key, certificate, _created = issuer.load_or_create_ca(ca_dir, installation_id)
    fingerprint = issuer.fingerprint(certificate)
    stored = str((record or {}).get("ca_sha256") or "")
    if stored and not HEX64.fullmatch(stored):
        raise NetworkBootError("the approvals record names no valid certificate authority "
                               "fingerprint")
    if stored and stored != fingerprint:
        raise NetworkBootError(CHANGED_ISSUER_GUIDANCE)
    if not fresh and not stored:
        raise NetworkBootError(NO_FINGERPRINT_GUIDANCE)
    return private_key, certificate, fingerprint


def _apply_expiry(record, present, now):
    """DEC-NET-008 and DEC-NET-009: elapsed calendar time since each approval was
    last *present* counts toward the absence period, shutdown time included. A
    route that returns before the period ends resumes and refreshes its last-seen
    time; at or after the period it expires even when it is present now, and only
    an explicit operator selection renews it."""
    period = timedelta(days=record["absence_days"])
    kept, expired = [], []
    for entry in record["approvals"]:
        if now - entry["last_seen"] >= period:
            expired.append(entry)
        elif (entry["interface"], entry["subnet"]) in present:
            kept.append(dict(entry, last_seen=now))
        else:
            kept.append(entry)
    return kept, expired


def _desired_addresses(routes):
    ordered = set()
    for route in routes:
        for text in route["addresses"]:
            literal = installation.private_literal(text)
            if literal is None:
                raise NetworkBootError("an approved address is not a strict private literal: "
                                       + repr(text))
            address = ipaddress.ip_address(literal)
            ordered.add((address.version, int(address), literal))
    return [literal for _, _, literal in sorted(ordered)]


def _leaf_is_current(pair, certificate, profile, listener):
    """Keep the published pair only when this authority issued the leaf, its subject
    alternative names cover exactly the names issuer.coverage will name (a changed
    hostname or a foreign issuer reissues) and it is not expiring within the renewal
    window on the actual UTC clock; the injected clock governs approval expiry only."""
    from cryptography import x509
    from cryptography.exceptions import InvalidSignature
    try:
        leaf = x509.load_pem_x509_certificate(Path(pair["cert"]).read_bytes())
        leaf.verify_directly_issued_by(certificate)
        san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        covered = sorted([str(name) for name in san.get_values_for_type(x509.DNSName)]
                         + [str(address) for address in san.get_values_for_type(x509.IPAddress)])
        finish = (leaf.not_valid_after_utc if hasattr(leaf, "not_valid_after_utc")
                  else leaf.not_valid_after.replace(tzinfo=timezone.utc))
    except (OSError, ValueError, TypeError, InvalidSignature, x509.ExtensionNotFound):
        return False
    return (issuer._valid_now(leaf)
            and covered == sorted(str(name) for name in issuer.coverage(profile, listener))
            and finish - datetime.now(timezone.utc) >= timedelta(days=RENEW_WINDOW_DAYS))


def _serve(profile, control_dir, runtime_dir, ca_dir, routes, record, fresh, now,
           kind, guidance, links, candidates=(), pending=(), expired=()):
    """Issue under this installation's authority, then publish the strict listener,
    then record the state and consume the first-boot marker — in that order, so a
    listener only ever names addresses a validated leaf already covers."""
    addresses = _desired_addresses(routes)
    listener = {"installation_id": profile["installation_id"], "addresses": addresses}
    private_key, certificate, fingerprint = _load_ca(ca_dir, profile["installation_id"],
                                                      record, fresh)
    _check_runtime_dir(runtime_dir)
    current, _refusal = installation.load_listener(runtime_dir, profile["installation_id"],
                                                   profile["ipv6"])
    pair, _pair_refusal = installation.load_tls_pair(runtime_dir)
    if (current is None or current["addresses"] != addresses or pair is None
            or not _leaf_is_current(pair, certificate, profile, listener)):
        issuer.issue_leaf(ca_dir, runtime_dir, profile, listener, private_key, certificate)
        _atomic_write(Path(runtime_dir) / installation.LISTENER_FILE,
                      json.dumps(listener, indent=2, sort_keys=True) + "\n", 0o640,
                      os.stat(runtime_dir).st_gid if os.name == "posix" else None)
    if profile["host"].endswith(".local"):
        # Only the optional operator-enabled service publishes these addresses.
        data = dict(listener=listener, host=profile["host"],
                    routes=[[r["interface"], ip] for r in routes for ip in r["addresses"]])
        target = Path(runtime_dir) / "discovery.json"
        try:
            _atomic_write(target, json.dumps(data), 0o640,
                          os.stat(runtime_dir).st_gid if os.name == "posix" else None)
        except (OSError, NetworkBootError):
            # Optional discovery cannot prevent private IP access.
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
            print("Local discovery unavailable. Keep using the IP link.", flush=True)
    record = dict(record, ca_sha256=fingerprint, selection="")
    _write_record(control_dir, record)
    if fresh:
        (Path(control_dir) / FRESH_FILE).unlink(missing_ok=True)
    return _status(kind, guidance, links, candidates, pending, expired)


def _control_state(control_dir, runtime_dir, installation_id):
    if any(parent.is_symlink() for directory in (control_dir, runtime_dir)
           for parent in directory.parents):
        raise NetworkBootError("network control or runtime path passes through a symlink")
    if control_dir.is_symlink() or not control_dir.is_dir():
        raise NetworkBootError("no root-only control directory is prepared; the installer "
                               "creates one outside book storage")
    if runtime_dir.is_symlink() or not runtime_dir.is_dir():
        raise NetworkBootError("no operator-prepared runtime directory exists for the "
                               "built-in listener")
    _private(control_dir, "control directory")
    _owned(control_dir, "control directory")
    _owned(runtime_dir, "runtime directory")
    fresh_id = _read_fresh(control_dir)
    record = _read_record(control_dir, installation_id)
    if fresh_id and fresh_id != installation_id:
        raise NetworkBootError("the first-boot marker belongs to a different installation")
    if fresh_id and record is not None and record["approvals"]:
        raise NetworkBootError(INCONSISTENT_GUIDANCE)
    return bool(fresh_id), record


def _routes_for(interfaces, names, ipv6_enabled):
    """Every currently eligible (interface, subnet) route on each named interface."""
    plan = netsel.plan_from_interfaces(interfaces, [], first_boot=False, ipv6_enabled=ipv6_enabled)
    return [route for route in plan["pending"] if route["interface"] in names]


def _prepare(profile, control_dir, runtime_dir, ca_dir, runner, now):
    installation_id = profile["installation_id"]
    if not installation.HEX32.fullmatch(installation_id):
        raise NetworkBootError("built-in HTTPS serves only an installation profile with "
                               "a recorded installation id")
    fresh, record = _control_state(control_dir, runtime_dir, installation_id)
    ipv6_enabled = profile["ipv6"]
    if fresh and record is None:
        plan = netsel.plan_network_selection([], first_boot=True, ipv6_enabled=ipv6_enabled,
                                             runner=runner)
        if plan["kind"] == "no-address":
            _safe_invalidate(runtime_dir)
            return _status("waiting", plan["guidance"])
        if plan["kind"] == "operator-required":
            _write_record(control_dir, _new_record(installation_id, [], now,
                                                   selection="operator-required"))
            _safe_invalidate(runtime_dir)
            return _status("operator-required", plan["guidance"], candidates=plan["candidates"])
        approvals = [{"interface": route["interface"], "subnet": route["subnet"]}
                     for route in plan["selected"]]
        return _serve(profile, control_dir, runtime_dir, ca_dir, plan["selected"],
                      _new_record(installation_id, approvals, now), fresh, now,
                      "auto-selected", plan["guidance"], plan["links"])
    if record is None:
        _safe_invalidate(runtime_dir)
        return _closed(RESTORE_GUIDANCE)
    plan = netsel.plan_network_selection(record["approvals"], first_boot=False,
                                         ipv6_enabled=ipv6_enabled, runner=runner)
    denied = record.get("administration", {}).get("denied", [])
    plan["pending"] = [r for r in plan["pending"] if netsel.normalize_approvals([r])[0] not in denied]
    present = {(route["interface"], route["subnet"]) for route in plan["approved"]}
    kept, expired = _apply_expiry(record, present, now)
    expired_keys = {(item["interface"], item["subnet"]) for item in expired}
    approved = [route for route in plan["approved"]
                if (route["interface"], route["subnet"]) not in expired_keys]
    record = dict(record, approvals=kept,
                  history=record["history"] + [dict(item, ended=now, reason="expired")
                                               for item in expired])
    _write_record(control_dir, record)
    candidates = sorted({route["interface"] for route in plan["pending"]}
                        | {item["interface"] for item in expired
                           if (item["interface"], item["subnet"]) in present})
    if not approved:
        _safe_invalidate(runtime_dir)
        if fresh:
            return _status("operator-required", netsel.OPERATOR_GUIDANCE,
                           candidates=plan["candidates"] or candidates, pending=plan["pending"],
                           expired=expired)
        return _status("await-approval", netsel.AWAIT_APPROVAL_GUIDANCE, candidates=candidates,
                       pending=plan["pending"], expired=expired)
    return _serve(profile, control_dir, runtime_dir, ca_dir, approved, record, fresh,
                  now, "approved", plan["guidance"], netsel.https_links(approved, ipv6_enabled),
                  candidates=candidates, pending=plan["pending"], expired=expired)


def _select(profile, control_dir, runtime_dir, ca_dir, interfaces, runner, now):
    installation_id = profile["installation_id"]
    if not installation.HEX32.fullmatch(installation_id):
        raise NetworkBootError("built-in HTTPS serves only an installation profile with "
                               "a recorded installation id")
    if not isinstance(interfaces, (list, tuple)) or not interfaces:
        raise NetworkBootError("an operator selection must name at least one interface")
    names = []
    for name in interfaces:
        if not isinstance(name, str) or not name.strip() or name.strip() in names:
            raise NetworkBootError("an operator selection must name distinct interfaces")
        names.append(name.strip())
    fresh, record = _control_state(control_dir, runtime_dir, installation_id)
    ipv6_enabled = profile["ipv6"]
    discovered = netsel.discover(runner)
    if fresh and record is None:
        plan = netsel.plan_from_interfaces(discovered, [], first_boot=True,
                                           ipv6_enabled=ipv6_enabled)
        candidates = plan["candidates"]
        if not candidates:
            _safe_invalidate(runtime_dir)
            return _status("waiting", netsel.NO_ADDRESS_GUIDANCE)
        record = _new_record(installation_id, [], now)
        selected = _routes_for(discovered, names, ipv6_enabled)
        approved, kept, expired = [], [], []
    else:
        plan = netsel.plan_from_interfaces(discovered, record["approvals"], first_boot=False,
                                           ipv6_enabled=ipv6_enabled)
        present = {(route["interface"], route["subnet"]) for route in plan["approved"]}
        kept, expired = _apply_expiry(record, present, now)
        expired_keys = {(item["interface"], item["subnet"]) for item in expired}
        approved = [route for route in plan["approved"]
                    if (route["interface"], route["subnet"]) not in expired_keys]
        candidates = sorted({route["interface"] for route in plan["pending"]}
                            | {item["interface"] for item in expired
                               if (item["interface"], item["subnet"]) in present})
        selected = _routes_for(discovered, names, ipv6_enabled)
        if any(pair in record.get("administration", {}).get("denied", [])
               for pair in netsel.normalize_approvals(selected)):
            raise NetworkBootError("Use the network menu to clear a denial before approving")
    unknown = sorted(set(names) - set(candidates))
    if unknown:
        _safe_invalidate(runtime_dir)
        raise NetworkBootError("the selected interfaces are not eligible candidates: "
                               + ", ".join(unknown))
    pairs = {(item["interface"], item["subnet"]) for item in kept}
    for route in selected:
        if (route["interface"], route["subnet"]) not in pairs:
            kept.append({"interface": route["interface"], "subnet": route["subnet"],
                         "last_seen": now})
            pairs.add((route["interface"], route["subnet"]))
    record = dict(record, approvals=kept, selection="",
                  history=record["history"] + [dict(item, ended=now, reason="expired")
                                               for item in expired])
    seen = {(route["interface"], route["subnet"]) for route in approved}
    routes = approved + [route for route in selected
                         if (route["interface"], route["subnet"]) not in seen]
    links = netsel.https_links(routes, ipv6_enabled)
    return _serve(profile, control_dir, runtime_dir, ca_dir, routes, record, fresh, now,
                  "approved", SELECT_GUIDANCE, links,
                  pending=[route for route in plan["pending"]
                           if (route["interface"], route["subnet"]) not in pairs],
                  expired=expired)


def prepare(profile_path, control_dir, runtime_dir, ca_dir, *, runner=None, now=None):
    """Prepare (or re-check) the built-in HTTPS listener for one installation boot.

    Returns one status dict: `status`, `guidance`, `links`, `candidates`, `pending`
    and `expired`. Statuses: `proxy` (no-op), `auto-selected`, `approved`,
    `operator-required`, `await-approval`, `waiting` and `closed`. Nothing secret
    is returned and no book is opened.
    """
    now = _aware(now) if now is not None else datetime.now(timezone.utc)
    runtime_dir = Path(runtime_dir)
    try:
        profile = installation.load_profile(profile_path)
        if profile["mode"] == "proxy":
            return _status("proxy", PROXY_GUIDANCE)
        return _prepare(profile, Path(control_dir), runtime_dir, Path(ca_dir), runner, now)
    except netsel.NetworkDiscoveryError as problem:
        _safe_invalidate(runtime_dir)
        return _status("waiting", DISCOVERY_GUIDANCE + " " + str(problem)[:200])
    except (installation.InstallationError, NetworkBootError, issuer.IssuerError,
            netsel.NetworkSelectionError, OSError, ValueError) as problem:
        _safe_invalidate(runtime_dir)
        return _closed(str(problem))


def select_networks(profile_path, control_dir, runtime_dir, ca_dir, interfaces, *,
                    runner=None, now=None):
    """The authenticated operator's console path (DEC-NET-007 and DEC-NET-003):
    approve the named eligible interfaces — resolving an ambiguous first boot or
    reapproving expired and pending networks. Console authentication itself is
    the operator shell (DEC-NET-004), not this module."""
    now = _aware(now) if now is not None else datetime.now(timezone.utc)
    runtime_dir = Path(runtime_dir)
    try:
        profile = installation.load_profile(profile_path)
        if profile["mode"] == "proxy":
            return _status("proxy", PROXY_GUIDANCE)
        return _select(profile, Path(control_dir), runtime_dir, Path(ca_dir), interfaces,
                       runner, now)
    except netsel.NetworkDiscoveryError as problem:
        _safe_invalidate(runtime_dir)
        return _status("waiting", DISCOVERY_GUIDANCE + " " + str(problem)[:200])
    except (installation.InstallationError, NetworkBootError, issuer.IssuerError,
            netsel.NetworkSelectionError, OSError, ValueError) as problem:
        _safe_invalidate(runtime_dir)
        return _closed(str(problem))
