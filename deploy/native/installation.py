"""Installation identity for the private native Books installation (M12-001).

Standard library only, so the launcher can inspect an installation before
Django starts. Preflight reads: it never creates storage, never migrates and
never opens the book database for writing. Explicit initialization is a
separate deliberate act that consumes the one-time installer authorization
held outside book storage.

Contract: UPGRADE_ROADMAP.md §Persistent installation ("Replacement must check
identity, permissions and supported schema before allowing writes. Missing,
empty, wrong or incomplete replacement storage must stop with recovery
guidance. Never mistake a missing mount for an invitation to create another
owner.") and NATIVE_INSTALL.md §Operations.
"""
import hashlib
import ipaddress
import json
import os
import re
import secrets
import ssl
import stat
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import maintenance

KEY_FILE = ".signing-key"
MARKER_FILE = ".initialized"
DATABASE_FILE = "db.sqlite3"
COMPANION_FILES = frozenset({DATABASE_FILE + "-wal", DATABASE_FILE + "-shm"})
MAINTENANCE_FILES = frozenset({maintenance.STATE_FILE, maintenance.JOB_FILE}) | maintenance.LOCK_FILES
ANCHOR_MASK = 0x7FFF_FFFF
HEX32 = re.compile(r"[0-9a-f]{32}")
HEX64 = re.compile(r"[0-9a-f]{64}")
MIGRATION_NAME = re.compile(r"\d{4}_[A-Za-z0-9_]+")
RELEASE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}")

# Built-in HTTPS serving (M12-008). A profile that names no mode is the existing
# reverse-proxy installation and is validated exactly as before, so an installed
# book, a recovery copy and an Administrator Upgrade keep reading it
# (DEC-NET-001: "The present single-host proxy profile remains valid for existing
# installs"). The listener and leaf are prepared by root outside book storage; the
# launcher only reads them.
SERVE_MODES = ("proxy", "builtin")
NETWORK_POLICIES = ("personal", "managed")
LISTENER_FILE = "listener.json"
LEAF_CERT = "leaf.pem"
LEAF_KEY = "leaf.key"
HTTPS_PORT = 443
PRIVATE_V4 = tuple(ipaddress.ip_network(name) for name in
                   ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
ULA_V6 = ipaddress.ip_network("fc00::/7")
IPV4_LITERAL = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")

BLANK_GUIDANCE = ("No book is installed. Initialize explicitly with a prepared installer "
                  "profile; startup will not create one.")
MOUNT_GUIDANCE = ("Book storage is missing. Check the mount and restore the whole book, or "
                  "prepare a new installer for a genuinely empty installation.")
INIT_GUIDANCE = ("Blank installation authorized by a prepared installer. Run the explicit "
                 "initialization.")
SERVE_GUIDANCE = ("Book storage is present and recognized as this release's book. Normal service "
                  "may start; explicit initialization is not needed.")
LEGACY_GUIDANCE = ("Book storage is present and recognized as a book initialized before M12. Normal "
                   "service may start; explicit initialization is not needed.")
HELD_GUIDANCE = ("Book storage is present and recognized. Normal service stays closed while the "
                 "recorded maintenance hold is in force; reopen only through the authorized thaw.")
SCHEMA_GUIDANCE = ("Book storage is present but its applied core migrations do not match this "
                   "release. Restore the matching release or run the approved maintenance job "
                   "before service.")
SCHEMA_HELD_GUIDANCE = ("Book storage is present, but its applied core migrations do not match this "
                        "release and the book is held. Restore the matching release or run the "
                        "approved maintenance job; the authorized thaw stays refused until they match.")
RECORD_GUIDANCE = ("Book storage is present but the maintenance record cannot be verified. Service "
                   "stays closed until the record is verified.")
UNRECOGNIZED_GUIDANCE = ("Book storage is present but this installation is not recognized as intact. "
                         "Restore the whole book, including the installation record kept outside it; "
                         "startup will not repair or replace them.")


class InstallationError(Exception):
    """The installation state is not safe to start, maintain or initialize."""


def identity_of(key):
    return hashlib.sha256(key.encode("ascii")).hexdigest()


def _anchor(identity):
    """A value stored in the database itself, so a swapped file is visible."""
    return int(identity[:8], 16) & ANCHOR_MASK


# --- Inputs that live outside the book ------------------------------------

def load_profile(path):
    """Read the installation profile. It is supplied by the installer and kept
    separately from book storage (NATIVE_INSTALL.md §Operations).

    A profile that names no mode is the existing single-host proxy installation:
    its hostname and trusted proxy are validated exactly as before, and every
    legacy key stays in the record, so an installed book, a recovery copy and a
    compatible replacement keep recognizing it. A profile that says
    `"mode": "builtin"` is the built-in HTTPS installation (M12-008): the IPv6
    switch is a boolean defaulting to true, the network policy is `personal`
    (default) or `managed` (DEC-NET-005, DEC-NET-006), it names no proxy, and the
    hostname is optional until the certificate slice gives one (DEC-NET-013).
    """
    try:
        config = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as problem:
        raise InstallationError("Missing or unreadable installation profile") from problem
    if not isinstance(config, dict):
        raise InstallationError("Invalid installation profile")
    mode = str(config.get("mode", "")).lower() or "proxy"
    if mode not in SERVE_MODES:
        raise InstallationError("Invalid installation profile: unknown serving mode " + mode)
    ipv6 = config.get("ipv6", True)
    if not isinstance(ipv6, bool):
        raise InstallationError("Invalid installation profile: the IPv6 switch must be true or false")
    policy = str(config.get("policy", "personal")).lower()
    if policy not in NETWORK_POLICIES:
        raise InstallationError("Invalid installation profile: unknown network policy " + policy)
    host = str(config.get("host", "")).lower()
    if mode == "builtin":
        if host and not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", host):
            raise InstallationError("Supply just the private DNS hostname")
        if str(config.get("proxy", "")).strip():
            raise InstallationError("Built-in HTTPS uses no proxy; select proxy mode to keep one")
        proxy = ""
    else:
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", host):
            raise InstallationError("Supply just the private DNS hostname")
        try:
            proxy_address = ipaddress.IPv4Address(config.get("proxy", ""))
        except (TypeError, ValueError):
            raise InstallationError("Expected one trusted proxy IP")
        if proxy_address.is_unspecified or proxy_address.is_multicast:
            raise InstallationError("Expected one trusted proxy IP")
        proxy = str(proxy_address)
    profile = {"mode": mode, "ipv6": ipv6, "policy": policy,
               "host": host, "proxy": proxy,
               "pairing": str(config.get("pairing", "")),
               "installation_id": str(config.get("installation_id", "")),
               "bootstrap": str(config.get("bootstrap", "")),
               "release": str(config.get("release", ""))}
    if not HEX64.fullmatch(profile["pairing"]):
        raise InstallationError("Invalid installation profile")
    if profile["installation_id"] and not HEX32.fullmatch(profile["installation_id"]):
        raise InstallationError("Invalid installation profile")
    if profile["bootstrap"] and not re.fullmatch(r"[0-9a-f]{32,128}", profile["bootstrap"]):
        raise InstallationError("Invalid installation profile")
    if profile["release"] and not RELEASE_NAME.fullmatch(profile["release"]):
        raise InstallationError("Invalid installation profile")
    return profile


# --- The built-in HTTPS listener and leaf (M12-008) -------------------------

def private_literal(text):
    """One strict private address literal, as the listener must carry it: unbracketed,
    dotted-quad IPv4 or colon IPv6 text (never a packed integer string, never a `%zone`
    scope id — a scoped literal names a kernel route, not an address a listener can bind
    or a host check can match), loopback, link-local, unspecified and multicast excluded,
    RFC1918 or ULA only. Canonical `str()` form: the listener carries the address exactly
    as a socket needs it, and the launcher brackets an IPv6 one where a host name is
    written."""
    if not isinstance(text, str) or not text or text.startswith("[") or text.endswith("]"):
        return None
    if "%" in text:
        return None
    if ":" not in text and not IPV4_LITERAL.fullmatch(text):
        return None
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return None
    if getattr(address, "scope_id", ""):
        return None
    if (address.is_loopback or address.is_unspecified or address.is_multicast
            or address.is_link_local):
        return None
    scopes = PRIVATE_V4 if address.version == 4 else (ULA_V6,)
    if not any(address in private for private in scopes):
        return None
    return str(address)


def load_listener(directory, installation_id, ipv6_enabled):
    """Read and validate the root-prepared listener for built-in HTTPS.

    The launcher never creates it: root prepares `<directory>/listener.json`
    holding `{"installation_id": ..., "addresses": [unbracketed private IP strings]}`
    from the operator's approved networks, and the issuer writes the leaf beside it
    (M12-009). This installation's id must match the record, every address must be a
    strict private literal, and an IPv6 address is refused while the IPv6 switch is
    off (DEC-NET-001). Returns `(record, "")` or `(None, refusal)`.
    """
    path = Path(directory) / LISTENER_FILE
    if path.is_symlink():
        return None, "The network listener is a symlink; nothing is served."
    if not path.is_file():
        return None, ("No network listener is prepared at " + str(path)
                      + "; built-in HTTPS stays closed until an operator approves the networks.")
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as problem:
        return None, "The network listener cannot be read: " + str(problem)
    if not isinstance(record, dict):
        return None, "The network listener is not an object."
    unexpected = sorted(set(record) - {"installation_id", "addresses"})
    if unexpected:
        return None, "The network listener names unknown fields: " + ", ".join(unexpected)
    identity = str(record.get("installation_id", ""))
    if not HEX32.fullmatch(identity):
        return None, "The network listener names no valid installation id."
    if not HEX32.fullmatch(str(installation_id or "")):
        return None, ("This installation profile carries no installation id; built-in HTTPS serves "
                      "only an installation with a recorded id.")
    if identity != str(installation_id):
        return None, "The network listener belongs to a different installation."
    addresses = record.get("addresses")
    if not isinstance(addresses, list) or not addresses:
        return None, "The network listener names no approved address."
    approved = []
    for entry in addresses:
        literal = private_literal(entry)
        if literal is None:
            return None, ("The network listener names an address that is not a strict private "
                          "unbracketed literal: " + repr(entry))
        address = ipaddress.ip_address(literal)
        if address.version == 6 and not ipv6_enabled:
            return None, ("The network listener carries the IPv6 address " + literal
                          + " while the IPv6 switch is off.")
        approved.append((address.version, int(address), literal))
    ordered = [literal for _, _, literal in sorted(set(approved))]
    return {"installation_id": identity, "addresses": ordered}, ""


def load_tls_pair(directory):
    """Check the fixed built-in HTTPS certificate and key (M12-008).

    Both must be present, regular, not symlinks, not readable by other, and must
    load as one pair. There is no HTTP fallback, not even for the maintenance page:
    a missing or unusable pair closes service (DEC-NET-012, "Never fall back to HTTP
    on a TLS failure"). Returns `(pair, "")` or `(None, refusal)`.
    """
    directory = Path(directory)
    cert, key = directory / LEAF_CERT, directory / LEAF_KEY
    for path in (cert, key):
        if path.is_symlink():
            return None, "The built-in HTTPS leaf is a symlink: " + path.name
        if not path.is_file():
            return None, ("No built-in HTTPS " + path.name + " at " + str(path)
                          + "; service stays closed rather than falling back to HTTP.")
        if os.name == "posix" and stat.S_IMODE(path.stat().st_mode) & 0o004:
            return None, "The built-in HTTPS leaf is readable by other: " + path.name
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(str(cert), str(key))
    except (ssl.SSLError, OSError, ValueError) as problem:
        return None, ("The built-in HTTPS certificate and key do not form a usable TLS pair ("
                      + str(problem)[:120] + "); service stays closed rather than falling back "
                      "to HTTP.")
    return {"cert": str(cert), "key": str(key)}, ""


def load_manifest(path):
    """Read the packaged release manifest and check that it is self-consistent."""
    try:
        manifest = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as problem:
        raise InstallationError("Missing or unreadable release manifest") from problem
    migrations = [str(name) for name in manifest.get("migrations", [])]
    if (not migrations or any(not MIGRATION_NAME.fullmatch(name) for name in migrations)
            or migrations != sorted(set(migrations))):
        raise InstallationError("Release manifest migration set is unusable")
    if str(manifest.get("migration_head", "")) != migrations[-1]:
        raise InstallationError("Release manifest migration head does not match its migration set")
    sources = [str(name) for name in manifest.get("supported_sources", [])]
    if any(not MIGRATION_NAME.fullmatch(name) or name not in migrations for name in sources):
        raise InstallationError("Release manifest names an unsupported starting migration")
    if manifest.get("release") and not RELEASE_NAME.fullmatch(str(manifest["release"])):
        raise InstallationError("Release manifest names an unusable release")
    return manifest


def migrations_in(directory):
    """The migration set actually present in the source tree."""
    names = sorted(path.name[:-3] for path in Path(directory).glob("[0-9][0-9][0-9][0-9]_*.py"))
    if not names or any(not MIGRATION_NAME.fullmatch(name) for name in names):
        raise InstallationError("Unexpected migration files in the source tree")
    return names


def private_bits(path):
    """Group/other permission bits on POSIX; 0 on platforms with no such model.
    Private key material and its directories must not be reachable by group or
    other (M0_TECHNICAL_PLAN §Authentication and private data)."""
    if os.name != "posix":
        return 0
    try:
        return Path(path).stat().st_mode & 0o077
    except OSError as problem:
        raise InstallationError("The permissions of private storage cannot be read") from problem


def load_ledger(path):
    """Read the installation record kept OUTSIDE book storage, or None when this
    installer has not been used yet. A dangling symlink is a present-but-broken
    record, not an absent one, and a symlinked parent directory is refused."""
    path = Path(path)
    if path.is_symlink():
        raise InstallationError("The installation record is a symlink")
    for parent in path.parents:
        if parent.is_symlink():
            raise InstallationError("The installation record path passes through a symlink")
    if not path.exists():
        return None
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as problem:
        raise InstallationError("The installation record cannot be read") from problem
    fields = {name: str(record.get(name, "")) for name in
              ("installation_id", "bootstrap", "book_identity", "migration_head")}
    if (not HEX32.fullmatch(fields["installation_id"]) or not HEX64.fullmatch(fields["bootstrap"])
            or not HEX64.fullmatch(fields["book_identity"])
            or not MIGRATION_NAME.fullmatch(fields["migration_head"])):
        raise InstallationError("The installation record is incomplete")
    if private_bits(path) or private_bits(path.parent):
        raise InstallationError("The installation record is not private")
    fields["release"] = str(record.get("release", ""))
    fields["initialized_at"] = str(record.get("initialized_at", ""))
    return fields


# --- The book itself, read only -------------------------------------------

def _read_text(path):
    try:
        return Path(path).read_text(encoding="ascii")
    except (OSError, UnicodeDecodeError) as problem:
        raise InstallationError("Incomplete installation. Restore the book before starting.") from problem


def read_key(state):
    path = Path(state) / KEY_FILE
    if path.is_symlink() or not path.is_file():
        raise InstallationError("Incomplete installation. Restore the book before starting.")
    key = _read_text(path)
    if len(key) < 64:
        raise InstallationError("Incomplete installation. Restore the book before starting.")
    return key


def read_database(path):
    """Verify the database file itself: integrity, the applied migration set and
    the installation anchor. Opened read-only so preflight cannot write."""
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
        raise InstallationError("Incomplete installation. Restore the book before starting.")
    try:
        # Resolved Path.as_uri percent-encodes spaces and other characters that
        # would otherwise break the sqlite URI.
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error as problem:
        raise InstallationError("The book database cannot be opened read-only") from problem
    try:
        if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise InstallationError("The book database failed its integrity check")
        tables = {name for name, in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "django_migrations" not in tables:
            raise InstallationError("The database is not a Books database")
        applied = [name for name, in connection.execute(
            "SELECT name FROM django_migrations WHERE app='core'")]
        anchor = int(connection.execute("PRAGMA user_version").fetchone()[0] or 0)
    except sqlite3.Error as problem:
        raise InstallationError("The book database cannot be read") from problem
    finally:
        connection.close()
    if not applied or any(not MIGRATION_NAME.fullmatch(name) for name in applied):
        raise InstallationError("The book database records no Books migrations")
    return {"applied": applied, "head": max(applied), "count": len(applied), "anchor": anchor}


def inspect_state(state, manifest):
    """Classify book storage without writing anything to it."""
    state = Path(state)
    facts = _facts(storage="missing", guidance=MOUNT_GUIDANCE)
    if state.is_symlink():
        facts["reasons"] = ["Book storage is a symlink. Restore the real directory."]
        return facts
    if not state.exists():
        return facts
    if not state.is_dir():
        facts["storage"], facts["reasons"], facts["guidance"] = "incomplete", [
            "Book storage is not a directory."], "Restore the whole book data directory."
        return facts

    entries = sorted(state.iterdir(), key=lambda path: path.name)
    links = [path.name for path in entries if path.is_symlink()]
    files = [path.name for path in entries if not path.is_dir() and not path.is_symlink()]
    roots = [path.name for path in entries if path.is_dir() and not path.is_symlink()]
    facts["files"], facts["document_roots"] = files, roots
    for name in links:
        facts["reasons"].append("Refusing symlink in book storage: " + name)
    known = {KEY_FILE, MARKER_FILE, DATABASE_FILE} | COMPANION_FILES | MAINTENANCE_FILES
    for name in files:
        if name not in known:
            facts["reasons"].append("Unmanaged file in book storage: " + name)
    missing = [name for name in (KEY_FILE, MARKER_FILE, DATABASE_FILE) if name not in files]
    if not entries:
        # Truly empty storage. A directory holding only dangling links is not
        # blank: it is broken storage, and blank initialization must not claim it.
        facts["storage"], facts["guidance"] = "blank", BLANK_GUIDANCE
    elif files and set(files).issubset(MAINTENANCE_FILES) and not links:
        # Only a maintenance hold is recorded. The storage is still blank; the
        # preflight reports the inconsistent pair and refuses to initialize.
        facts["storage"], facts["guidance"] = "blank", BLANK_GUIDANCE
    elif not missing:
        facts["storage"] = "book"
    else:
        facts["storage"] = "incomplete"
        facts["guidance"] = "Restore the whole book data directory, or initialize a blank installation."
        facts["reasons"].append("Incomplete installation: missing " + ", ".join(missing))

    if facts["storage"] in ("book", "book-legacy"):
        try:
            if private_bits(state):
                raise InstallationError("Book storage is not private")
            key = read_key(state)
            facts["identity"] = identity_of(key)
            if private_bits(state / KEY_FILE) or private_bits(state / MARKER_FILE):
                raise InstallationError(
                    "The signing key or initialization record is readable by group or other")
            for name in sorted(MAINTENANCE_FILES):
                if (state / name).is_file() and private_bits(state / name):
                    raise InstallationError("The maintenance record is readable by group or other")
            marker = state / MARKER_FILE
            if marker.is_symlink() or _read_text(marker) != facts["identity"]:
                facts["reasons"].append(
                    "The initialization record does not match this signing key.")
            database = read_database(state / DATABASE_FILE)
            facts["database_head"], facts["database_migrations"] = database["head"], database["count"]
            facts["database_anchor"] = database["anchor"]
            facts["database_applied"] = database["applied"]
            if database["anchor"]:
                if database["anchor"] != _anchor(facts["identity"]):
                    facts["reasons"].append(
                        "The book database belongs to a different installation.")
            else:
                # A book initialized before M12: recognized, never rewritten.
                facts["storage"] = "book-legacy"
        except InstallationError as problem:
            facts["reasons"].append(str(problem) + ".")
        _check_migrations(facts, manifest)
    return facts


def _check_migrations(facts, manifest):
    """Compare the applied core migration names, duplicates included, with the
    expected ordered prefix through the recorded head. Never migrates."""
    head = facts["database_head"]
    if not head:
        return
    migrations = [str(name) for name in manifest["migrations"]]
    if head not in migrations:
        facts["upgrade"].append(
            f"The book has applied {head}, which this release does not contain. Restore the "
            "matching release; this release will not run against a newer schema.")
        return
    expected = migrations[:migrations.index(head) + 1]
    applied = facts["database_applied"]
    if len(applied) != len(set(applied)):
        facts["reasons"].append(
            "The book database records the same core migration more than once.")
        return
    missing = sorted(set(expected) - set(applied))
    foreign = sorted(set(applied) - set(expected))
    if missing or foreign:
        facts["reasons"].append(
            "The book's applied core migrations do not match this release through " + head
            + (": missing " + ", ".join(missing) if missing else "")
            + ("; foreign " + ", ".join(foreign) if foreign else ""))
    if head != manifest["migration_head"]:
        supported = [str(name) for name in manifest["supported_sources"]]
        if head in supported:
            facts["upgrade"].append(
                f"Upgrade required from {head}. Run the approved migration job before service.")
        else:
            facts["upgrade"].append(
                f"Unsupported jump from {head}. This release supports "
                + (", ".join(supported) if supported else "no earlier release yet")
                + ". Install the intermediate release first.")


# --- Preflight and explicit initialization ---------------------------------

def _facts(storage, guidance=""):
    return {"storage": storage, "guidance": guidance, "identity": "", "ledger": "absent",
            "maintenance": maintenance.OPEN, "database_head": "", "database_migrations": 0,
            "database_anchor": 0, "database_applied": [], "files": [], "document_roots": [],
            "reasons": [], "upgrade": [], "schema_compatible": False,
            "may_start": False, "may_maintain": False, "may_initialize": False}


def blocked(reason):
    facts = _facts("blocked", "See the recovery notes in NATIVE_INSTALL.md.")
    facts["reasons"] = [reason]
    return facts


def _apply_guidance(facts):
    """Say what the storage actually is. The guidance a genuinely absent mount needs was written
    once, at the start of inspect_state, and never revised: a healthy, a held and an incompatible
    book each kept "Book storage is missing" (the December 2026 Ubuntu 26.04 guest reported
    storage=book, may_start=True, reasons=[] beside that guidance). Each state now names the storage
    the preflight found, and a missing, blank, incomplete or blocked installation keeps the guidance
    inspect_state gave it (UPGRADE_ROADMAP.md §Persistent installation: stop with recovery guidance).
    """
    if facts["may_initialize"]:
        facts["guidance"] = INIT_GUIDANCE
        return
    if facts["storage"] in ("blank", "missing") and facts["maintenance"] != maintenance.OPEN:
        facts["guidance"] = ("Book storage is " + facts["storage"] + " while a maintenance hold is "
                             "recorded. Check the mount and restore the whole book; initialization "
                             "will not clear a hold.")
        return
    if facts["storage"] not in ("book", "book-legacy"):
        return
    if facts["maintenance"] == "invalid":
        facts["guidance"] = RECORD_GUIDANCE
        return
    held = facts["maintenance"] != maintenance.OPEN
    if facts["reasons"]:
        facts["guidance"] = UNRECOGNIZED_GUIDANCE
    elif held and not facts["schema_compatible"]:
        facts["guidance"] = SCHEMA_HELD_GUIDANCE
    elif held:
        facts["guidance"] = HELD_GUIDANCE
    elif facts["upgrade"]:
        facts["guidance"] = SCHEMA_GUIDANCE
    else:
        facts["guidance"] = LEGACY_GUIDANCE if facts["storage"] == "book-legacy" else SERVE_GUIDANCE


def preflight(state, profile, manifest, ledger_path):
    """Offline installation identity check. Reads only; writes nothing."""
    facts = inspect_state(state, manifest)
    try:
        ledger = load_ledger(ledger_path)
    except InstallationError as problem:
        facts["reasons"].append(str(problem) + ".")
        ledger = None
    if ledger is None:
        facts["ledger"] = "absent"
        if facts["storage"] == "book":
            # An anchored M12 book is only fully identified together with its
            # installation record. A missing record is incomplete state.
            facts["ledger"] = "missing"
            facts["reasons"].append(
                "This book was initialized by an installer whose installation record is missing. "
                "Restore the record; startup will not re-arm a new one.")
        elif facts["storage"] == "book-legacy" and (profile.get("installation_id")
                                                    or profile.get("bootstrap")):
            # Legacy recognition is only for a genuinely legacy profile (no new
            # installation id or bootstrap authorization) against an unanchored
            # historical database. A new installer is for empty storage only.
            facts["reasons"].append(
                "This installer carries a new initialization authorization, but the book has no "
                "installation anchor. A new installer is only for a genuinely empty installation.")
    elif profile.get("installation_id", "") != ledger["installation_id"]:
        facts["ledger"] = "foreign"
        facts["reasons"].append("This installer belongs to a different installation.")
    elif hashlib.sha256(profile.get("bootstrap", "").encode("ascii")).hexdigest() != ledger["bootstrap"]:
        facts["ledger"] = "mismatch"
        facts["reasons"].append(
            "This installer's initialization authorization does not match the recorded installation.")
    elif facts["identity"] and ledger["book_identity"] != facts["identity"]:
        facts["ledger"] = "mismatch"
        facts["reasons"].append("The installed book does not match the recorded installation.")
    elif facts["storage"] == "book-legacy":
        facts["ledger"] = "mismatch"
        facts["reasons"].append(
            "The book database has no installation anchor, but this installer recorded one.")
    elif facts["storage"] in ("blank", "missing", "incomplete", "blocked"):
        facts["ledger"] = "consumed"
        facts["reasons"].append(
            "This installer already initialized a book. Restore the book; a new installer is "
            "required for a genuinely empty installation.")
    else:
        facts["ledger"] = "match"

    # Recognized identity and exact schema compatibility, measured before the
    # maintenance block adds its own hold note to "upgrade" (M12-002 thaw
    # preflight): a book this release can safely serve has a recognized identity
    # and an applied core migration set that matches exactly, with no pending
    # upgrade or unsupported jump. This fact is deliberately independent of the
    # operational hold so an authorized thaw can consult it while frozen.
    facts["schema_compatible"] = (facts["storage"] in ("book", "book-legacy")
                                   and not facts["reasons"] and not facts["upgrade"])

    try:
        facts["maintenance"] = maintenance.status(state)
    except maintenance.MaintenanceError as problem:
        facts["maintenance"] = "invalid"
        facts["reasons"].append(str(problem) + ". The maintenance record must be verified.")
    if facts["maintenance"] != maintenance.OPEN and facts["storage"] in ("book", "book-legacy"):
        facts["upgrade"].append(
            "The book is under a recorded maintenance hold (" + facts["maintenance"]
            + "); normal service is closed until an authorized thaw.")
    if facts["maintenance"] != maintenance.OPEN and facts["storage"] in ("blank", "missing"):
        facts["reasons"].append(
            "A maintenance hold is recorded while the book storage is " + facts["storage"]
            + ". Restore the book; initialization will not clear a hold.")
    recognized = facts["storage"] in ("book", "book-legacy") and not facts["reasons"]
    facts["may_maintain"] = recognized
    facts["may_start"] = recognized and not facts["upgrade"]
    facts["may_initialize"] = (facts["storage"] in ("blank", "missing") and not facts["reasons"]
                               and ledger is None and bool(profile.get("bootstrap"))
                               and bool(profile.get("installation_id")))
    if facts["maintenance"] == "invalid":
        facts["may_initialize"] = False
    _apply_guidance(facts)
    # The notes that close service stay in "upgrade" alone. They used to be copied into "reasons"
    # here, which made the two names the same list: every report that prints reasons beside upgrade
    # (server.py _summary, the rollback comparison in return_service) printed the maintenance-hold
    # note twice, and a command that inserted its own refusal into "reasons" wrote into "upgrade" as
    # well. Each consumer already names the notes it needs - facts["upgrade"] or facts["guidance"] -
    # so a held or incompatible book is now explained exactly once.
    return facts


def prepare_new(state, profile, manifest, ledger_path):
    """Explicit initialization, step 1 (no Django, no database): create the
    storage directory and signing key for a truly blank installation."""
    facts = preflight(state, profile, manifest, ledger_path)
    if not facts["may_initialize"]:
        raise InstallationError(" ".join(facts["reasons"] or [facts["guidance"]]))
    state = Path(state)
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if any(state.iterdir()):
        raise InstallationError("Book storage is not blank. Nothing was created.")
    key = state / KEY_FILE
    try:
        with key.open("x", encoding="ascii") as stream:
            stream.write(secrets.token_urlsafe(64))
    except FileExistsError as problem:
        raise InstallationError("Book storage is not blank. Nothing was created.") from problem
    os.chmod(key, 0o600)
    return key.read_text(encoding="ascii")


def finalize_new(state, profile, manifest, ledger_path, identity):
    """Explicit initialization, step 2, after the migrations have run: bind the
    database to this installation, record the initialization and consume the
    installer authorization outside book storage."""
    state, ledger_path = Path(state), Path(ledger_path)
    database = state / DATABASE_FILE
    if database.is_symlink() or not database.is_file() or database.stat().st_size == 0:
        raise InstallationError("No book database was created. The installation was not finished.")
    if ledger_path.is_symlink() or any(parent.is_symlink() for parent in ledger_path.parents):
        raise InstallationError("The installation record path passes through a symlink")
    if ledger_path.exists():
        raise InstallationError("This installer has already been used.")
    anchor = _anchor(identity)
    connection = sqlite3.connect(str(database))
    try:
        connection.execute(f"PRAGMA user_version = {anchor}")
        connection.commit()
    finally:
        connection.close()
    marker = state / MARKER_FILE
    try:
        with marker.open("x", encoding="ascii") as stream:
            stream.write(identity)
    except FileExistsError as problem:
        raise InstallationError("Book storage is not blank. Nothing was created.") from problem
    os.chmod(marker, 0o600)
    record = {"installation_id": profile["installation_id"],
              "bootstrap": hashlib.sha256(profile["bootstrap"].encode("ascii")).hexdigest(),
              "book_identity": identity, "release": profile["release"] or str(manifest.get("release", "")),
              "migration_head": str(manifest["migration_head"]),
              "initialized_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    ledger_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = ledger_path.parent / (ledger_path.name + ".new")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(record, stream, sort_keys=True)
        os.chmod(temporary, 0o600)
    except FileExistsError as problem:
        raise InstallationError("This installer has already been used.") from problem
    os.replace(temporary, ledger_path)
    return record

# DEC-NET-012. This is deliberately outside the installer profile and backups.
HTTP_ACK = "I ACCEPT UNENCRYPTED PASSWORDS AND FINANCIAL DATA"
HTTP_FILE = "expert-http.json"
HTTP_PORT = 8081


def expert_http(profile_path, profile, *, owner=0):
    path = Path(profile_path).with_name(HTTP_FILE)
    try:
        meta = path.lstat()
    except FileNotFoundError:
        return False
    parent = path.parent.stat()
    if (os.name != "posix" or not stat.S_ISREG(meta.st_mode) or meta.st_size > 512
            or path.parent.is_symlink() or parent.st_uid != owner or meta.st_uid != owner
            or (meta.st_mode | parent.st_mode) & 0o022):
        raise InstallationError("Unsafe expert HTTP configuration. Check ownership and permissions.")
    try:
        value = json.loads(path.read_text(encoding="utf8"))
    except ValueError as exc:
        raise InstallationError("Unreadable expert HTTP acknowledgement.") from exc
    if (profile["mode"] != "builtin" or not profile.get("installation_id")
            or value != {"installation_id": profile["installation_id"], "acknowledgement": HTTP_ACK}):
        raise InstallationError("Remove the invalid or foreign expert HTTP configuration.")
    return True
