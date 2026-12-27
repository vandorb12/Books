"""Verified private recovery copy of one recognized installation (M12-003).

Standard library only, so the launcher can take and verify a full recovery copy
before Django is consulted, and the approved maintenance job (M12-004) can reuse
the same verified-copy API. Nothing here migrates, serves, or contacts anything.

Contract: UPGRADE_ROADMAP.md §Proposed operator flow step 3 ("Snapshot the full
installation consistently and verify a restore on an isolated copy. Rehearse
migrations and any data transformations there first. Never run reminders or
external actions from the copy") and §Persistent installation ("Keep replaceable
code separate from the complete protected book. Retain the database, original
documents and issued PDFs, installation secret, identity marker, and required
settings and profile ... Inventory any additional document roots when building
backup and restore"), M12_TICKETS.md 003 (detect a truncated archive, missing
evidence, a wrong key and low disk space; source hashes unchanged; the copy
cannot send reminders or serve real traffic), M0_TECHNICAL_PLAN §Backup, restore,
and update gate (SQLite's online backup API, never a raw copy of a live WAL
database; snapshot the database and the document volume together so every
database-referenced file exists in the backup; verify a staging restore before an
update), M0_RETENTION §Product behavior (a rehearsal must prove that database
records and documents match), PERMISSIONS.md §Authority by operation (backup and
recovery are local operator procedures; the web app has no such grant) and
DEC-UPGRADE-001 (Books performs no automatic action).

Mechanics:
- A copy is taken only while an *operator* freeze is recorded (M12-004 tightened
  this from "any recorded hold"): a hold owned by the maintenance job is refused, so
  the job cannot back up its own state and turn itself into a fresh source, and a
  rehearsal copy is never a backup source. It holds the maintenance transition lock
  and the exclusive admission (drain) lock for its whole duration: no request or
  command is admitted mid-copy, and no freeze can be lifted or added underneath it.
- The manifest also records a canonical *source state* measure taken from the live
  book under those locks: every regular file in book storage (the database plus its
  WAL/journal bytes, not the transient -shm or the maintenance record), the applied
  core migration facts, and every recorded evidence row. The approved migration job
  (M12-004) re-measures it before converting, so a copy that no longer matches the
  current source state and evidence is refused as stale even when it belongs to the
  same book.
- The book database travels through the SQLite backup API from a read-only open,
  then integrity-, foreign-key- and migration-check in the copy. Documents, the
  signing key, the initialization record and every document root travel with it;
  the installation profile, the installation record kept outside book storage and
  the packaged release manifest travel in a separate settings part, exactly as
  they live apart on the host.
- The destination must be new, private, outside the book data directory, and
  reachable with enough free space measured before anything is written. Links are
  refused. Every member is hashed as it is written and the written bytes are
  re-hashed, so a short write is a refusal rather than a quiet truncation.
- recovery-manifest.json pins each member (path, bytes, sha256), the release, the
  book identity, the applied migration set, and every database evidence row with
  the member that carries it. verify_copy reads the copy only: it never opens a
  live book path, so a rehearsal cannot read, serve or send from the installation
  it came from.
- The copy carries its own durable *job* maintenance hold, so a rehearsal cannot
  start the application, run a reminder scan, or be reopened by an operator thaw.
"""
import errno
import hashlib
import json
import os
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import installation
import maintenance

COPY_VERSION = "m12-003-copy-1"
BOOKS = "books"
INIT = "init"
SETTINGS = "settings"
RELEASE = "release.json"
MANIFEST_FILE = "recovery-manifest.json"
MIN_FREE_FACTOR = 1.25  # free space must cover the measured copy plus headroom
FIXED_HEADROOM_BYTES = 1 << 20
DATABASE_FILE = installation.DATABASE_FILE
DATABASE_SIDECARS = ({DATABASE_FILE, DATABASE_FILE + "-journal"} | installation.COMPANION_FILES)
SIDE_FILES = (DATABASE_SIDECARS | {maintenance.STATE_FILE, maintenance.JOB_FILE}
              | maintenance.LOCK_FILES)
#: Names that are not book records and so carry no weight in the source state
#: measure or the document comparison: the transient -shm sidecar, the maintenance
#: hold, the maintenance job's progress record and the admission locks. The database
#: itself and its -wal/-journal bytes do count in the source state measure, so a
#: committed change still resident in the WAL changes it.
TRANSIENT_NAMES = ({DATABASE_FILE + "-shm"} | {maintenance.STATE_FILE, maintenance.JOB_FILE}
                   | maintenance.LOCK_FILES)

#: Every record kind that pins bytes stored under the book data directory:
#: (table, locator column, recorded-hash column, recorded-size column, storage
#: directory for a relative key). Names come from the accepted models, never from
#: caller input, and only tables actually present in the book are consulted.
EVIDENCE_TABLES = (
    ("core_invoicepdf", "storage_path", "sha256_hex", "byte_length", None),
    ("core_receiptdocument", "storage_path", "sha256_hex", "byte_length", None),
    ("core_expensereceiptfile", "storage_path", "sha256_hex", "byte_length", None),
    ("core_legacyinvoice", "document_path", "document_sha256", "document_size", None),
    ("ledger_statement_import", "storage_key", "file_sha256", "byte_length",
     "statement-imports"),
    ("ledger_statement_reconciliation_evidence", "storage_key", "file_sha256",
     "byte_length", "statement-reconciliation-evidence"),
)
REHEARSAL_REASON = "recovery copy rehearsal: no service, no reminders, no migration"


class RecoveryError(Exception):
    """The recovery copy is refused, incomplete, or does not verify."""


def _raise(error):
    raise error


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _open_read_only(path):
    try:
        return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error as problem:
        raise RecoveryError("The book database cannot be opened read-only") from problem


def check_database(connection):
    """The copied book database is a complete, consistent Books database."""
    if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise RecoveryError("SQLite integrity check failed")
    if connection.execute("PRAGMA foreign_key_check").fetchone():
        raise RecoveryError("Foreign key check failed")
    if not connection.execute("SELECT 1 FROM django_migrations WHERE app='core'").fetchone():
        raise RecoveryError("Missing Books migrations")


def _database_facts(connection):
    applied = [name for name, in connection.execute(
        "SELECT name FROM django_migrations WHERE app='core'")]
    return {"database_applied": applied, "database_head": max(applied) if applied else "",
            "database_migrations": len(applied),
            "database_anchor": int(connection.execute("PRAGMA user_version").fetchone()[0] or 0)}


def _normalized(path):
    return Path(os.path.normpath(str(path)))


def _refuse_links(destination):
    if destination.is_symlink():
        raise RecoveryError("The recovery copy contains a symlink")
    for parent in destination.parents:
        if parent.is_symlink():
            raise RecoveryError("The recovery copy path passes through a symlink")


def required_space(state):
    """Bytes the book storage itself occupies, links and sidecars excluded."""
    total = 0
    for folder, _directories, files in Path(state).walk(on_error=_raise):
        for name in files:
            path = folder / name
            if not path.is_symlink() and path.is_file():
                total += path.stat().st_size
    return total


def assert_space(directory, needed):
    """Refuse before writing anything when the destination volume is too small."""
    free = shutil.disk_usage(str(directory)).free
    needed = int(needed * MIN_FREE_FACTOR) + FIXED_HEADROOM_BYTES
    if free < needed:
        raise RecoveryError(
            "Insufficient space at the recovery destination: %d bytes needed (copy plus "
            "headroom), %d free" % (needed, free))


def _member_for(source, locator, storage_dir):
    """Map one recorded evidence locator to its member inside the copy. A locator
    that leaves the book data directory, or a key that traverses, is refused: the
    copy cannot carry evidence it does not hold."""
    raw = str(locator).strip()
    if not raw:
        raise RecoveryError("A book evidence record names no stored file")
    candidate = Path(raw)
    if not candidate.is_absolute():
        if ".." in Path(raw.replace("\\", "/")).parts:
            raise RecoveryError("Book evidence names an unsafe path: " + raw)
        candidate = Path(source) / (storage_dir or "") / candidate
    normalized = _normalized(candidate)
    root = _normalized(source)
    if not normalized.is_relative_to(root):
        raise RecoveryError("Book evidence is stored outside the book data directory: " + raw)
    relative = normalized.relative_to(root)
    if not relative.parts or ".." in relative.parts:
        raise RecoveryError("Book evidence names an unsafe path: " + raw)
    return BOOKS + "/" + relative.as_posix()


def _evidence_rows(books):
    """Every evidence row of one book database, ordered deterministically. Read
    only, and only from the database inside the copy."""
    connection = _open_read_only(Path(books) / DATABASE_FILE)
    try:
        tables = {name for name, in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        rows = []
        for table, locator_column, hash_column, size_column, storage_dir in EVIDENCE_TABLES:
            if table not in tables:
                continue
            for locator, digest, size in connection.execute(
                    'SELECT "%s", "%s", "%s" FROM "%s"'
                    % (locator_column, hash_column, size_column, table)):
                if not digest:
                    continue
                rows.append((table, str(locator), str(digest), int(size or 0), storage_dir))
        return sorted(rows, key=lambda row: (row[0], row[1]))
    except sqlite3.Error as problem:
        raise RecoveryError("The book's evidence records cannot be read: " + str(problem)) from problem
    finally:
        connection.close()


def source_state(source):
    """Canonical measure of one quiescent book storage as it is right now.

    Every regular file under the data directory (links refused, transient sidecars
    and the maintenance record excluded), the applied core migration facts and every
    recorded evidence row. The migration job compares this measure taken at backup
    time with the one taken immediately before a conversion: a book that changed in
    any of those respects has a different measure, so its copy is stale even though
    it belongs to the same book.
    """
    source = Path(source)
    if source.is_symlink():
        raise RecoveryError("Book storage is a symlink")
    files = []
    for folder, directories, names in source.walk(on_error=_raise):
        relative = folder.relative_to(source)
        for name in directories:
            path = folder / name
            if path.is_symlink() or path.is_junction():
                raise RecoveryError("Unexpected link in book storage: " + name)
        for name in names:
            path = folder / name
            if path.is_symlink() or path.is_junction():
                raise RecoveryError("Unexpected link in book storage: " + name)
            if not path.is_file():
                raise RecoveryError("Unexpected file type in book storage: " + name)
            if relative == Path(".") and name in TRANSIENT_NAMES:
                continue
            files.append({"path": (relative / name).as_posix(), "bytes": path.stat().st_size,
                          "sha256": _digest(path)})
    files.sort(key=lambda entry: entry["path"])
    evidence = [{"table": table, "locator": locator, "sha256": digest, "bytes": size}
                for table, locator, digest, size, _storage in _evidence_rows(source)]
    with closing(_open_read_only(source / DATABASE_FILE)) as connection:
        facts = _database_facts(connection)
    measure = {"files": files, "evidence": evidence,
               "database_applied": facts["database_applied"], "database_head": facts["database_head"],
               "database_migrations": facts["database_migrations"],
               "database_anchor": facts["database_anchor"]}
    measure["state_sha256"] = hashlib.sha256(
        json.dumps({key: measure[key] for key in
                    ("files", "evidence", "database_applied", "database_head",
                     "database_migrations", "database_anchor")}, sort_keys=True).encode("utf-8")).hexdigest()
    return measure


def _write_file(source, target, member, members):
    expected = source.stat().st_size
    try:
        with source.open("rb") as read, target.open("xb") as write:
            shutil.copyfileobj(read, write)
            write.flush()
            os.fsync(write.fileno())
    except OSError as problem:
        if problem.errno == errno.ENOSPC:
            raise RecoveryError("Insufficient space while writing: " + member) from problem
        raise RecoveryError("The recovery copy could not write " + member + ": " + str(problem)) from problem
    shutil.copystat(source, target)  # keep the recorded timestamps, then force privacy
    os.chmod(target, 0o600)
    if target.stat().st_size != expected:
        raise RecoveryError("The recovery copy truncated: " + member)
    digest = _digest(target)
    if digest != _digest(source):
        raise RecoveryError("The recovery copy did not verify against its source: " + member)
    members[member] = {"path": member, "bytes": expected, "sha256": digest}


def _settle_database(books):
    """Checkpoint the copy's own WAL into its database file and clear the
    transient sidecars, so the pinned db.sqlite3 is the whole record and a later
    hash check compares complete bytes rather than a file plus an unpinned WAL."""
    books = Path(books)
    database = books / DATABASE_FILE
    if database.is_symlink() or not database.is_file():
        raise RecoveryError("The recovery copy has no book database")
    connection = sqlite3.connect(str(database))
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.commit()
    except sqlite3.Error as problem:
        raise RecoveryError("The recovery copy's database cannot be settled: "
                            + str(problem)) from problem
    finally:
        connection.close()
    for name in sorted(installation.COMPANION_FILES):
        sidecar = books / name
        if sidecar.is_symlink():
            raise RecoveryError("Unexpected link in the recovery copy: " + name)
        sidecar.unlink(missing_ok=True)


def _copy_database(source, books, members):
    """One consistent database, taken through the SQLite backup API."""
    database = Path(source) / DATABASE_FILE
    if database.is_symlink() or not database.is_file() or database.stat().st_size == 0:
        raise RecoveryError("Expected a local Books database")
    saved = books / DATABASE_FILE
    with closing(_open_read_only(database)) as live, closing(sqlite3.connect(str(saved))) as copy:
        live.backup(copy)
        check_database(copy)
        facts = _database_facts(copy)
    _settle_database(books)
    os.chmod(saved, 0o600)
    members[BOOKS + "/" + DATABASE_FILE] = {"path": BOOKS + "/" + DATABASE_FILE,
                                            "bytes": saved.stat().st_size, "sha256": _digest(saved)}
    return facts


def _copy_storage(source, books, members, excluded=SIDE_FILES):
    """Every other book file and document root, with per-file verification."""
    source = Path(source)
    for folder, directories, files in source.walk(on_error=_raise):
        relative = folder.relative_to(source)
        for name in directories:
            path = folder / name
            if path.is_symlink() or path.is_junction():
                raise RecoveryError("Unexpected link in book storage: " + name)
            (books / relative / name).mkdir(mode=0o700)
        for name in files:
            path = folder / name
            if path.is_symlink() or path.is_junction():
                raise RecoveryError("Unexpected link in book storage: " + name)
            if not path.is_file():
                raise RecoveryError("Unexpected file type in book storage: " + name)
            if relative == Path(".") and name in excluded:
                continue  # WAL/journal state travels inside the backup, a hold is rewritten
            member = BOOKS + "/" + (relative / name).as_posix()
            _write_file(path, books / relative / name, member, members)


def _collect_evidence(books, source, members):
    """Prove every recorded evidence row has its bytes inside the copy, matching
    the recorded hash and size, before the copy is certified."""
    entries = []
    for table, locator, digest, size, storage_dir in _evidence_rows(books):
        member = _member_for(source, locator, storage_dir)
        saved = members.get(member)
        if saved is None:
            raise RecoveryError("The book records evidence that is not in its storage: " + locator)
        if saved["sha256"] != digest:
            raise RecoveryError("Stored bytes do not match the recorded hash: " + locator)
        if size and saved["bytes"] != size:
            raise RecoveryError("Stored evidence is a different size than recorded: " + locator)
        entries.append({"table": table, "locator": locator, "sha256": digest,
                        "bytes": saved["bytes"], "member": member})
    return entries


def _canonical(members):
    return json.dumps(sorted(members, key=lambda entry: entry["path"]), sort_keys=True).encode("utf-8")


def _content_digest(members):
    return hashlib.sha256(_canonical(members)).hexdigest()


def _read_manifest(destination):
    path = Path(destination) / MANIFEST_FILE
    if path.is_symlink() or not path.is_file():
        raise RecoveryError("The recovery copy has no manifest")
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as problem:
        raise RecoveryError("The recovery manifest cannot be read") from problem
    if not isinstance(manifest, dict) or manifest.get("version") != COPY_VERSION:
        raise RecoveryError("The recovery manifest is not a copy manifest this release understands")
    for name in ("members", "evidence", "content_sha256", "book_identity", "release",
                 "release_migration_head", "installation_id", "installation_record",
                 "database_applied", "database_anchor", "database_head",
                 "database_migrations", "created_at", "source_state"):
        if name not in manifest:
            raise RecoveryError("The recovery manifest is incomplete")
    for name in ("content_sha256", "book_identity", "release", "release_migration_head",
                 "installation_id", "installation_record", "database_head", "created_at"):
        if not isinstance(manifest[name], str):
            raise RecoveryError("The recovery manifest names malformed metadata: " + name)
    if not isinstance(manifest["members"], list) or not isinstance(manifest["evidence"], list):
        raise RecoveryError("The recovery manifest names malformed metadata")
    for entry in manifest["members"]:
        if not isinstance(entry, dict) or not all(key in entry for key in ("path", "bytes", "sha256")):
            raise RecoveryError("The recovery manifest names an incomplete member")
    measure = manifest["source_state"]
    if not isinstance(measure, dict) or not all(key in measure for key in
            ("files", "evidence", "database_applied", "database_head", "database_migrations",
             "database_anchor", "state_sha256")):
        raise RecoveryError("The recovery manifest names malformed metadata: source_state")
    return manifest


def copy_manifest(destination):
    """The manifest of one recovery copy, read from the copy itself."""
    return _read_manifest(destination)


def _write_manifest(destination, manifest):
    path = Path(destination) / MANIFEST_FILE
    temporary = destination / (MANIFEST_FILE + ".new")
    with temporary.open("x", encoding="utf-8") as stream:
        json.dump(manifest, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    if os.name == "posix":
        directory_fd = os.open(str(destination), os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


def copy_staging(source, target, *, omit_lock_files=False):
    """Copy one quiescent data root into a NEW private staging directory: the same
    verified primitives the recovery copy uses (backup API, integrity checks, link
    refusal, per-file hash comparison), without the settings part or a hold. This
    is the daily snapshot helper's path (scripts/snapshot_books.py).

    The local first-backup command holds exclusive locks throughout.
    Exclude only the transient lock anchors in that mode. On Windows
    even the holder cannot read their locked bytes. Never omit the
    maintenance state or job record on this account.
    """
    source, target = Path(source), Path(target)
    _refuse_links(target)
    source = source.resolve(strict=True)
    target = target.resolve()
    if source == target or source in target.parents:
        raise RecoveryError("Choose staging outside the Books data directory")
    if target.exists():
        raise RecoveryError("The staging directory must be new: " + str(target))
    if not target.parent.is_dir():
        raise RecoveryError("Create the staging directory's parent first")
    target.mkdir(mode=0o700)
    members = {}
    try:
        books = target
        _copy_database(source, books, members)
        excluded = DATABASE_SIDECARS
        if omit_lock_files:
            excluded = excluded | maintenance.LOCK_FILES
        _copy_storage(source, books, members, excluded=excluded)
    except RecoveryError:
        shutil.rmtree(target, ignore_errors=True)
        raise
    return {"members": len(members), "bytes": sum(entry["bytes"] for entry in members.values())}


def _check_destination(source, destination):
    _refuse_links(destination)
    if destination.exists():
        raise RecoveryError("The recovery destination must be a new directory; nothing is overwritten")
    if not destination.parent.is_dir():
        raise RecoveryError("Create the destination's parent directory first")
    if installation.private_bits(destination.parent):
        raise RecoveryError("The recovery destination's parent is readable by group or other")
    source, destination_here = _normalized(source), _normalized(destination)
    if source == destination_here or source in destination_here.parents or destination_here in source.parents:
        raise RecoveryError("Choose a recovery destination outside the book data directory")


def create_copy(state, profile_path, ledger_path, manifest_path, destination, timeout=None):
    """Take and verify the full private recovery copy of one frozen installation.

    Returns the verified copy's facts. Raises RecoveryError without leaving a
    partial copy behind when the book is not held, the destination is unsafe or
    too small, evidence is missing or changed, or any member fails to verify.
    """
    state = Path(state)
    destination = Path(destination)
    try:
        hold = maintenance.read_hold(state)
    except maintenance.MaintenanceError as problem:
        raise RecoveryError("The maintenance state is unreadable; the recovery copy refused: "
                            + str(problem)) from problem
    if hold is None:
        raise RecoveryError("Enter maintenance first: the recovery copy is taken while the book is frozen")
    transition = maintenance.transition_lock(timeout, state)
    if transition is None:
        raise RecoveryError("Another maintenance transition is in progress; the recovery copy refused")
    drain = maintenance.drain(timeout, state)
    if drain is None:
        transition.release()
        raise RecoveryError("In-flight work is still draining; the recovery copy refused")
    try:
        return _create_copy(state, profile_path, ledger_path, manifest_path, destination)
    except (installation.InstallationError, maintenance.MaintenanceError, sqlite3.Error,
            OSError) as problem:
        raise RecoveryError("The recovery copy refused: " + str(problem)) from problem
    finally:
        drain.release()
        transition.release()


def _require_held_recognized_source(state, profile, release, ledger_path):
    """Under the maintenance locks, reconfirm the source before anything is copied.

    The hold read before the locks is only an early refusal; between that read and
    the transition/drain locks an operator thaw can reopen the book. So the hold is
    re-read here, inside the locks, and the source must still be a recorded hold (not
    a reopened book), must be an *operator* freeze (M12-004: the maintenance job's own
    hold is not a backup source, so a job can never back up its own state and become a
    fresh source), must not be a rehearsal copy, and must be a recognized, intact,
    exact-compatible installation measured by installation.preflight. The operator
    command adds its own operator-freeze gate (server.py backup), so the maintenance
    job reaches this API only from a book it has not already taken over.
    """
    try:
        hold = maintenance.read_hold(state)
    except maintenance.MaintenanceError as problem:
        raise RecoveryError("The maintenance state is unreadable under the locks; the recovery "
                            "copy refused: " + str(problem)) from problem
    if hold is None:
        raise RecoveryError("The book was reopened while the copy was being prepared: the "
                            "recovery copy is taken only while the book is frozen")
    if hold["actor"] == "recovery-copy":
        raise RecoveryError("A recovery copy is not taken from a rehearsal copy: back up the "
                            "live book, not a rehearsal")
    if hold["kind"] != "operator" or hold["status"] != maintenance.FROZEN:
        raise RecoveryError("The recovery copy is taken only while the book is under an operator "
                            "freeze: this hold (" + hold["status"] + ") is recorded by the "
                            "maintenance job, and a maintenance job cannot become a fresh backup "
                            "source")
    facts = installation.preflight(state, profile, release, ledger_path)
    if not facts["schema_compatible"]:
        reasons = facts["reasons"] or facts["upgrade"] or [facts["guidance"]]
        raise RecoveryError("The recovery copy is taken from a recognized, intact, "
                            "exact-compatible book: " + " ".join(reasons))
    return hold


def _create_copy(state, profile_path, ledger_path, manifest_path, destination):
    identity = installation.identity_of(installation.read_key(state))
    release = installation.load_manifest(manifest_path)
    profile = installation.load_profile(profile_path)
    ledger = installation.load_ledger(ledger_path)
    hold = _require_held_recognized_source(state, profile, release, ledger_path)
    measure = source_state(state)  # taken under the locks, before anything is written
    _check_destination(state, destination)
    assert_space(destination.parent, required_space(state))
    destination.mkdir(mode=0o700)
    members = {}
    try:
        books = destination / BOOKS
        books.mkdir(mode=0o700)
        facts = _copy_database(state, books, members)
        _copy_storage(state, books, members)
        _write_file(Path(profile_path), _part_file(destination, SETTINGS),
                    SETTINGS + "/installation.json", members)
        if ledger is not None:
            _write_file(Path(ledger_path), _part_file(destination, INIT),
                        INIT + "/installation.json", members)
        _write_file(Path(manifest_path), destination / RELEASE, RELEASE, members)
        # The copy carries its own job hold: an operator thaw cannot clear it, and
        # no launcher command or reminder scan can run against the rehearsal.
        maintenance.write_hold(maintenance.HELD, "job", REHEARSAL_REASON, "recovery-copy", source=books)
        rehearsal = books / maintenance.STATE_FILE
        members[BOOKS + "/" + maintenance.STATE_FILE] = {
            "path": BOOKS + "/" + maintenance.STATE_FILE,
            "bytes": rehearsal.stat().st_size, "sha256": _digest(rehearsal)}
        evidence = _collect_evidence(books, state, members)
        copied_rows = [{key: entry[key] for key in ("table", "locator", "sha256", "bytes")}
                       for entry in evidence]
        if (copied_rows != measure["evidence"]
                or facts["database_applied"] != measure["database_applied"]
                or facts["database_anchor"] != measure["database_anchor"]):
            raise RecoveryError("The book changed while its recovery copy was being taken")
        manifest = {"version": COPY_VERSION,
                    "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "release": str(release.get("release", "")),
                    "release_migration_head": str(release["migration_head"]),
                    "book_identity": identity,
                    "installation_id": ledger["installation_id"] if ledger else "",
                    "installation_record": "present" if ledger is not None else "absent",
                    "profile_host": profile["host"],
                    "source_directory": str(_normalized(state)),
                    "source_hold": {name: hold[name] for name in ("status", "kind", "reason", "actor")},
                    "source_state": measure,
                    "members": sorted(members.values(), key=lambda entry: entry["path"]),
                    "content_sha256": _content_digest(members.values()),
                    "evidence": evidence}
        manifest.update(facts)
        _write_manifest(destination, manifest)
        # The final verification is part of the copy: a copy that fails it is removed
        # here, so a refusal never leaves a partial recovery copy on disk.
        return verify_copy(destination, state=state, ledger_path=ledger_path)
    except (RecoveryError, OSError, sqlite3.Error, installation.InstallationError,
            maintenance.MaintenanceError) as problem:
        shutil.rmtree(destination, ignore_errors=True)
        if isinstance(problem, RecoveryError):
            raise
        raise RecoveryError("The recovery copy failed: " + str(problem)) from problem


def _part_file(destination, part, name="installation.json"):
    """A settings part of the copy: its own private directory and the file inside
    it, kept apart from the book part exactly as they live apart on the host."""
    (destination / part).mkdir(mode=0o700)
    return destination / part / name


def _listed_members(destination):
    """Every regular file in the copy, links and other file types refused."""
    found = {}
    for folder, directories, files in Path(destination).walk(on_error=_raise):
        for name in directories:
            path = folder / name
            if path.is_symlink() or path.is_junction():
                raise RecoveryError("Unexpected link in the recovery copy: " + name)
        for name in files:
            path = folder / name
            if path.is_symlink() or path.is_junction():
                raise RecoveryError("Unexpected link in the recovery copy: " + name)
            if not path.is_file():
                raise RecoveryError("Unexpected file type in the recovery copy: " + name)
            member = path.relative_to(destination).as_posix()
            if member != MANIFEST_FILE:
                found[member] = path
    return found


def _verify_members(destination, manifest):
    listed = {entry["path"]: entry for entry in manifest["members"]}
    found = _listed_members(destination)
    missing = sorted(set(listed) - set(found))
    extra = sorted(set(found) - set(listed))
    if missing:
        raise RecoveryError("The recovery copy is missing: " + ", ".join(missing))
    if extra:
        raise RecoveryError("Unexpected file in the recovery copy: " + ", ".join(extra))
    for member, entry in listed.items():
        path = destination / member
        if path.stat().st_size != entry["bytes"]:
            raise RecoveryError("The recovery copy is truncated: " + member)
        if _digest(path) != entry["sha256"]:
            raise RecoveryError("The recovery copy does not match its manifest: " + member)
        if installation.private_bits(path):
            raise RecoveryError("The recovery copy is not private: " + member)
    if _content_digest(listed.values()) != manifest["content_sha256"]:
        raise RecoveryError("The recovery manifest's member list does not match itself")
    return listed


def _verify_evidence(destination, manifest, listed):
    rows = _evidence_rows(destination / BOOKS)
    recorded = manifest["evidence"]
    if len(rows) != len(recorded):
        raise RecoveryError("The recovery copy's evidence rows do not match its manifest")
    for (table, locator, digest, size, _storage), entry in zip(rows, recorded):
        if (table, locator, digest, size) != (entry["table"], entry["locator"],
                                              entry["sha256"], entry["bytes"]):
            raise RecoveryError("A recovery copy evidence record changed: " + locator)
        member = entry["member"]
        saved = listed.get(member)
        if saved is None:
            raise RecoveryError("The recovery copy is missing evidence: " + locator)
        if saved["sha256"] != digest or (size and saved["bytes"] != size):
            raise RecoveryError("The recovery copy's evidence does not match its manifest: " + locator)
    return len(rows)


def _copied_profile(destination):
    """The copy's own installation profile, read from its settings part."""
    try:
        return installation.load_profile(destination / SETTINGS / "installation.json")
    except installation.InstallationError as problem:
        raise RecoveryError("The recovery copy's installation profile is missing or malformed: "
                            + str(problem)) from problem


def _copied_release(destination):
    """The copy's own release manifest, read from the copy."""
    try:
        return installation.load_manifest(destination / RELEASE)
    except installation.InstallationError as problem:
        raise RecoveryError("The recovery copy's release manifest is missing or malformed: "
                            + str(problem)) from problem


def _copied_ledger(destination):
    """The copy's own installation record, read from its init part, or None when the
    book it came from was legacy (no installation record)."""
    try:
        return installation.load_ledger(destination / INIT / "installation.json")
    except installation.InstallationError as problem:
        raise RecoveryError("The recovery copy's installation record is malformed: "
                            + str(problem)) from problem


def _bind_copy_identity(destination, books, manifest, profile, release, ledger):
    """Revalidate the copy as a self-contained installation and bind identity,
    installation and release to the manifest.

    The copy's own signing key, marker, profile, release manifest, installation record
    and database are run through installation.preflight; the identity, installation id
    and release they present must equal the manifest's, and the copy must be a
    recognized, intact, exact-compatible installation on its own. Malformed or missing
    metadata, and an anchored (non-legacy) copy missing its installation record, fail
    cleanly rather than crashing."""
    try:
        identity = installation.identity_of(installation.read_key(books))
    except installation.InstallationError as problem:
        raise RecoveryError("The recovery copy has no readable signing key: "
                            + str(problem)) from problem
    if identity != manifest["book_identity"]:
        raise RecoveryError("The recovery copy's signing key does not match its manifest")
    if str(release.get("release", "")) != manifest["release"]:
        raise RecoveryError("The recovery copy's release manifest does not match its manifest")
    if str(release["migration_head"]) != manifest["release_migration_head"]:
        raise RecoveryError("The recovery copy's release migration head does not match its manifest")
    recorded = manifest["installation_record"]
    copy_installation = ledger["installation_id"] if ledger is not None else ""
    if copy_installation != manifest["installation_id"]:
        raise RecoveryError("The recovery copy's installation record does not match its manifest")
    if recorded == "present" and ledger is None:
        raise RecoveryError("The recovery copy is missing its installation record")
    if ledger is not None and ledger["book_identity"] != identity:
        raise RecoveryError("The recovery copy's installation record does not match its signing key")
    facts = installation.preflight(books, profile, release, destination / INIT / "installation.json")
    if not facts["schema_compatible"]:
        reasons = facts["reasons"] or facts["upgrade"] or [facts["guidance"]]
        raise RecoveryError("The recovery copy is not a recognized, intact, exact-compatible "
                            "installation: " + " ".join(reasons))


def verify_copy(destination, state=None, ledger_path=None):
    """Re-verify one recovery copy from its own bytes only.

    The copy is revalidated as a self-contained installation: its copied signing key,
    marker, profile, release manifest, installation record and database are run through
    installation.preflight, and the identity, installation and release they present are
    bound to the manifest. A copy with malformed or missing manifest metadata, or an
    anchored (non-legacy) copy missing its installation record, is refused cleanly.

    With ``state`` (and optionally ``ledger_path``) the copy is also bound to the
    active installation: a copy whose recorded book identity does not match the live
    signing key, or whose installation record does not match, is refused.
    """
    destination = Path(destination)
    _refuse_links(destination)
    if not destination.is_dir():
        raise RecoveryError("The recovery copy is not a directory")
    if installation.private_bits(destination):
        raise RecoveryError("The recovery copy is not private")
    manifest = _read_manifest(destination)
    books = destination / BOOKS
    _settle_database(books)
    if installation.private_bits(books):
        raise RecoveryError("The recovery copy's book part is not private")
    listed = _verify_members(destination, manifest)
    profile = _copied_profile(destination)
    release = _copied_release(destination)
    copy_ledger = _copied_ledger(destination)
    _bind_copy_identity(destination, books, manifest, profile, release, copy_ledger)
    with closing(_open_read_only(books / DATABASE_FILE)) as connection:
        check_database(connection)
        facts = _database_facts(connection)
    if facts["database_applied"] != manifest["database_applied"]:
        raise RecoveryError("The recovery copy's applied migrations do not match its manifest")
    if facts["database_anchor"] != manifest["database_anchor"]:
        raise RecoveryError("The recovery copy's installation anchor does not match its manifest")
    try:
        hold = maintenance.read_hold(books)
    except maintenance.MaintenanceError as problem:
        raise RecoveryError("The recovery copy's rehearsal hold is unreadable: " + str(problem)) from problem
    if hold is None or hold["kind"] != "job":
        raise RecoveryError("The recovery copy does not carry its rehearsal hold: it could launch "
                            "the application or run reminders")
    evidence_rows = _verify_evidence(destination, manifest, listed)
    if state is not None:
        identity = installation.identity_of(installation.read_key(Path(state)))
        if identity != manifest["book_identity"]:
            raise RecoveryError("This recovery copy does not belong to the active book: its signing "
                                "key does not match the copy manifest")
        if ledger_path is not None:
            ledger = installation.load_ledger(ledger_path)
            if ledger is not None and ledger["installation_id"] != manifest["installation_id"]:
                raise RecoveryError("This recovery copy was taken by a different installation")
    _settle_database(books)  # leave a verified copy clean: no unpinned WAL state left behind
    return {"version": COPY_VERSION, "verified": True, "release": manifest["release"],
            "book_identity": manifest["book_identity"],
            "installation_id": manifest["installation_id"],
            "members": len(listed), "bytes": sum(entry["bytes"] for entry in listed.values()),
            "evidence_rows": evidence_rows, "database_head": facts["database_head"],
            "database_migrations": facts["database_migrations"],
            "rehearsal_hold": hold["status"], "copy_sha256": manifest["content_sha256"],
            "created_at": manifest["created_at"]}


def facts(destination):
    """What the operator records with the copy: identity, size, evidence count and
    the manifest digest, read from the copy's manifest."""
    manifest = _read_manifest(destination)
    return {"version": COPY_VERSION, "release": manifest["release"],
            "book_identity": manifest["book_identity"],
            "installation_id": manifest["installation_id"],
            "members": len(manifest["members"]),
            "bytes": sum(entry["bytes"] for entry in manifest["members"]),
            "evidence_rows": len(manifest["evidence"]),
            "database_head": manifest.get("database_head", ""),
            "rehearsal_hold": maintenance.facts(Path(destination) / BOOKS).get("status", "absent"),
            "copy_sha256": manifest["content_sha256"], "created_at": manifest["created_at"]}
