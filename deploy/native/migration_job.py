"""One-shot local operator migration job for one recognized frozen book (M12-004).

Standard library only, like the other launcher modules, so the launcher can verify,
rehearse and convert a book before Django is consulted. The versioned migrations
themselves run in one child migrate process under the job's exclusive control and never
anywhere else: `manage.py migrate` in a source checkout, or `django.core.management`
against the bundled vendor in the packaged installation, where there is no manage.py.

Contract: UPGRADE_ROADMAP.md §Proposed operator flow step 4 ("On explicit approval run
one versioned migration job under exclusive control. Record progress and completion.
Refuse unsafe retries after interruption. An ordinary restart must never repeat a
conversion") and step 3 ("Rehearse migrations and any data transformations there
first. Never run reminders or external actions from the copy"), M12_TICKETS.md 004
(compatible replacement requires no conversion; a required change waits for approval;
retry and interrupted migration cannot duplicate writes or bypass checks; no silent
migration of initialized books), M0_TECHNICAL_PLAN §Backup, restore, and update gate
("Before an update: take a verified backup; run migrations on a staging restore ..."),
M0_RETENTION §Product behavior (a rehearsal must prove records and documents match),
PERMISSIONS.md §Authority by operation (migrate is a local operator procedure; the web
process has no such grant) and DEC-UPGRADE-001 (Books performs no automatic action).

Mechanics:
- The job starts only from an operator freeze on a recognized, intact installation and
  holds the maintenance transition lock and the exclusive admission (drain) lock for
  its whole duration, so it is the only writer and no thaw can slip in underneath.
- The book's applied core migration set decides what happens. Exactly this release's
  head: no conversion at all. A supported earlier head named in the candidate release
  manifest: a planned conversion. Anything else: refusal that names the downgrade or
  the required intermediate release. The packaged manifest supports no earlier release
  yet (M12_TICKETS.md OPEN row), so a real conversion needs a candidate release that
  declares the pair.
- The conversion requires a verified M12-003 recovery copy whose recorded source-state
  measure still equals the book's current files, evidence and migration state. A copy
  of the same book that no longer matches is stale and is refused.
- The actual migrations are rehearsed first on a private working clone of the verified
  copy, in a directory outside book storage and outside the copy. The clone carries its
  own job hold so it can never serve or send. The copy is re-verified afterwards,
  unchanged.
- The approval digest is sha256 over the source (identity, installation, source-state
  measure, copy digest, source release), the candidate (release manifest bytes, its
  migration set, and the digest of the migration files actually in this tree) and the
  rehearsal (its migration facts, evidence and document digests). The operator supplies
  that digest to authorize the live conversion; without it the job stops after the
  rehearsal. Any change to source, candidate or rehearsal changes the digest.
- Durability: the job's own `job` hold and a phase record inside book storage are
  written and fsynced before the live conversion begins. After conversion the job
  validates the result and the book stays held for the return-to-service comparison
  (M12-005); an operator thaw cannot clear a job hold.
- One-shot: a recorded job in phase converting, converted, validated or failed is
  refused on any later run. There is no automatic resume or retry, and an interrupted
  job keeps the book closed with its diagnostics. A recorded plan that has not converted
  anything is planned afresh when the recovery copy, the source state or the candidate
  release changes, and the digest that plan reported no longer authorizes anything.
  Ordinary startup, `init` and `server.py migrate` still apply nothing.
- A job the return-to-service comparison completed (phase `returned`, M12-005) is not a
  closed phase: the completed record stays for audit, and a later release may plan a
  new job against the same book.
"""
import hashlib
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import installation
import maintenance
import recovery

APP = Path(__file__).resolve().parent
# The packaged launcher installs these modules directly at the application root
# (opt/books/), where core/, config/ and vendor/ sit beside them; the source checkout
# keeps them under deploy/native/ with the repository root one level above. Detect the
# layout from where core/ actually is, so ROOT names the application in both. A packaged
# /opt/books must not resolve ROOT to "/" (APP.parents[1]) and lose core/ and vendor/.
ROOT = APP if (APP / "core").is_dir() else APP.parents[1]
MIGRATIONS = ROOT / "core" / "migrations"
JOB_FILE = maintenance.JOB_FILE
JOB_VERSION = "m12-004-job-1"
JOB_ACTOR = "maintenance-job"
JOB_REASON = "migration job (M12-004): one-shot conversion under exclusive control"
REHEARSAL_ACTOR = "maintenance-job-rehearsal"
REHEARSAL_REASON = "migration job (M12-004): isolated rehearsal clone: no service, no reminders"
PREPARED = "prepared"
REHEARSED = "rehearsed"
CONVERTING = "converting"
CONVERTED = "converted"
VALIDATED = "validated"
FAILED = "failed"
RETURNED = "returned"  # completed by the return-to-service comparison (M12-005)
PHASES = frozenset({PREPARED, REHEARSED, CONVERTING, CONVERTED, VALIDATED, FAILED, RETURNED})
CLOSED_PHASES = frozenset({CONVERTING, CONVERTED, VALIDATED, FAILED})
CLONE_HOLD_NAMES = maintenance.LOCK_FILES | {maintenance.STATE_FILE, maintenance.JOB_FILE}
TIMEOUT = 900
REPORT_TAIL = 1500


class MigrationError(Exception):
    """The migration job is refused, already used, or failed and left the book held."""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _digest_value(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("utf-8")).hexdigest()


def _file_digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _tail(result):
    text = "\n".join(part.strip() for part in (result.stdout, result.stderr) if part and part.strip())
    return text[-REPORT_TAIL:] if text else "the child process reported nothing"


# --- The durable job record inside book storage --------------------------------

def record_path(state):
    return Path(state) / JOB_FILE


def read_record(state):
    """The recorded job progress, or None when no job has been recorded here. A
    dangling or symlinked record is invalid state, not an absent one."""
    path = record_path(state)
    if path.is_symlink():
        raise MigrationError("The migration job record is a symlink")
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as problem:
        raise MigrationError("The migration job record cannot be read: " + str(problem)) from problem
    if not isinstance(raw, dict) or raw.get("version") != JOB_VERSION:
        raise MigrationError("The migration job record is not a job record this release understands")
    if raw.get("phase") not in PHASES or not str(raw.get("job", "")) or not str(raw.get("plan_sha256", "")):
        raise MigrationError("The migration job record is incomplete")
    return raw


def _write_record(state, record):
    """Record progress durably before the next step begins."""
    path = record_path(state)
    if path.is_symlink():
        raise MigrationError("The migration job record is a symlink")
    record = dict(record, updated_at=_now())
    temporary = path.parent / (path.name + "." + secrets.token_hex(6) + ".new")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(record, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except OSError as problem:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise MigrationError("The migration job record cannot be written: " + str(problem)) from problem
    if os.name == "posix":
        directory_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    return record


def summary(state):
    """What the launcher reports beside the maintenance hold."""
    try:
        record = read_record(state)
    except MigrationError as problem:
        return {"job_phase": "invalid", "job_reason": str(problem)}
    if record is None:
        return {"job_phase": "absent"}
    return {"job_phase": record["phase"], "job": record["job"], "job_reason": record.get("reason", ""),
            "job_plan": record["plan_sha256"], "job_source_head": record.get("source_head", ""),
            "job_target_head": record.get("target_head", ""),
            # The durable rollback cutover (M12-005): which staged target took this book's place.
            "job_retired_target": str(record.get("retired_target", "")),
            "job_retired_at": str(record.get("retired_at", ""))}


# --- What this release may do to this book -------------------------------------

def candidate_facts(manifest_path, manifest):
    """Bind the approval to the candidate release and the code that would run it."""
    present = installation.migrations_in(MIGRATIONS)
    if [str(name) for name in manifest["migrations"]] != present:
        raise MigrationError("The candidate release manifest does not match the migrations in this "
                             "release tree; the job refuses a candidate it cannot account for")
    tree = [{"path": "core/migrations/" + name + ".py", "sha256": _file_digest(MIGRATIONS / (name + ".py"))}
            for name in present]
    return {"release": str(manifest.get("release", "")), "migration_head": str(manifest["migration_head"]),
            "manifest_sha256": _file_digest(manifest_path), "migrations_sha256": _digest_value(present),
            "tree_sha256": _digest_value(tree), "supported_sources": [str(name) for name in
                                                                      manifest["supported_sources"]]}


def plan_conversion(facts, manifest):
    """None when no conversion is required; otherwise the planned step. Refuses a
    downgrade and an unsupported jump by naming what is actually required."""
    head = facts["database_head"]
    migrations = [str(name) for name in manifest["migrations"]]
    if head not in migrations:
        raise MigrationError("The book has applied " + head + ", which this release does not contain. "
                             "This job will not downgrade a book: restore the matching release.")
    index = migrations.index(head)
    expected = migrations[:index + 1]
    if sorted(facts["database_applied"]) != sorted(expected):
        raise MigrationError("The book's applied core migrations do not match this release through " + head
                             + "; the job will not migrate from a book whose history it cannot account for.")
    if head == manifest["migration_head"]:
        return None
    supported = [str(name) for name in manifest["supported_sources"]]
    if head not in supported:
        raise MigrationError("Unsupported jump from " + head + ". This release's migration job supports "
                             + (", ".join(supported) if supported else "no earlier release yet")
                             + ". Install the named intermediate release first.")
    return {"source_head": head, "target_head": str(manifest["migration_head"]),
            "planned": migrations[index + 1:]}


def confirm_copy(copy, state, profile_path, ledger_path):
    """The recovery copy must verify on its own, belong to this book, and still match
    the book's current state and evidence. A stale copy of the same book is refused.

    The source-state measure weighs book storage only. The installation profile and the
    installation record live outside that storage, so they are bound here to the copy's
    own recorded bytes, under the job's locks: a profile or record changed after the copy
    is a changed setting the verified copy never saw, and the job refuses rather than
    convert against it."""
    copy = Path(copy)
    try:
        recorded = recovery.copy_manifest(copy)
    except recovery.RecoveryError as problem:
        raise MigrationError("The migration job needs a verified recovery copy (server.py backup): "
                             + str(problem)) from problem
    try:
        verified = recovery.verify_copy(copy, state=state, ledger_path=ledger_path)
        current = recovery.source_state(state)
    except recovery.RecoveryError as problem:
        raise MigrationError("The migration job needs a verified recovery copy that still matches this "
                             "book: " + str(problem)) from problem
    if current["state_sha256"] != recorded["source_state"]["state_sha256"]:
        raise MigrationError("The recovery copy is stale: the book's files, evidence or migration state "
                             "have changed since this copy was taken, even though it belongs to the same "
                             "book. Take a new recovery copy before migrating.")
    if recorded["database_applied"] != current["database_applied"]:
        raise MigrationError("The recovery copy does not record the book's current migration state; "
                             "take a new recovery copy before migrating.")
    members = {entry["path"]: entry["sha256"] for entry in recorded["members"]}
    profile_member = recovery.SETTINGS + "/installation.json"
    if _file_digest(profile_path) != members.get(profile_member):
        raise MigrationError("The installation profile has changed since this recovery copy was taken; "
                             "the job will not migrate against settings the verified copy does not carry. "
                             "Take a new recovery copy before migrating.")
    ledger_member = recovery.INIT + "/installation.json"
    ledger_path = Path(ledger_path)
    if ledger_path.exists():
        if _file_digest(ledger_path) != members.get(ledger_member):
            raise MigrationError("The installation record has changed since this recovery copy was taken; "
                                 "the job will not migrate against a record the verified copy does not "
                                 "carry. Take a new recovery copy before migrating.")
    elif ledger_member in members:
        raise MigrationError("This recovery copy carries an installation record the installation no "
                             "longer has; take a new recovery copy before migrating.")
    return recorded, verified, current


# --- The isolated rehearsal and the live conversion ----------------------------

def _database(books):
    try:
        connection = recovery._open_read_only(Path(books) / installation.DATABASE_FILE)
    except recovery.RecoveryError as problem:
        raise MigrationError(str(problem)) from problem
    try:
        recovery.check_database(connection)
        facts = recovery._database_facts(connection)
    except (recovery.RecoveryError, sqlite3.Error) as problem:
        connection.close()
        raise MigrationError(str(problem)) from problem
    connection.close()
    return {"applied": facts["database_applied"], "head": facts["database_head"],
            "count": facts["database_migrations"], "anchor": facts["database_anchor"]}


def _evidence(books):
    try:
        return [{"table": table, "locator": locator, "sha256": digest, "bytes": size}
                for table, locator, digest, size, _storage in recovery._evidence_rows(books)]
    except recovery.RecoveryError as problem:
        raise MigrationError(str(problem)) from problem


def _documents(books):
    """Digests of every document the book carries: the database family and the
    maintenance records are not documents."""
    books = Path(books)
    found = {}
    for folder, _directories, names in books.walk(on_error=recovery._raise):
        relative = folder.relative_to(books)
        for name in names:
            path = folder / name
            if path.is_symlink() or path.is_junction() or not path.is_file():
                raise MigrationError("Unexpected file in the rehearsal clone: " + name)
            member = (relative / name).as_posix()
            if member in recovery.SIDE_FILES:
                continue
            found[member] = _file_digest(path)
    return found


def _copy_documents(recorded):
    found = {}
    for entry in recorded["members"]:
        member = entry["path"]
        if not member.startswith(recovery.BOOKS + "/"):
            continue
        relative = member[len(recovery.BOOKS) + 1:]
        if relative in recovery.SIDE_FILES:
            continue
        found[relative] = entry["sha256"]
    return found


def _apply(books, profile, key, timeout):
    """Run the real versioned migrations in one child process against one data
    directory. Nothing else in this module writes to a database.

    The child is chosen for the layout the job runs in. A source checkout carries
    manage.py at the repository root and its own interpreter environment supplies
    Django. The packaged installation (opt/books) has no manage.py: its launcher runs
    under the isolated system interpreter, Django comes only from the bundled vendor
    beside the application, and the child is started the same isolated way (-I -B -S)
    with exactly those two directories on its path and django.core.management in place
    of manage.py. Either way the child sees only the settings it needs and never an
    inherited test-database override.
    """
    books = str(Path(books).resolve())
    settings = {"DJANGO_SETTINGS_MODULE": "config.native_settings", "DJANGO_DEBUG": "0",
                "DJANGO_SECRET_KEY": key, "DJANGO_DATA_DIR": books,
                "DJANGO_ALLOWED_HOSTS": profile["host"], "BOOKS_PAIRING_HASH": profile["pairing"],
                "BOOKS_PROXY_IP": profile["proxy"]}
    manage = ROOT / "manage.py"
    if manage.is_file():
        environment = dict(os.environ, PYTHONPATH=str(ROOT), **settings)
        environment.pop("DJANGO_TEST_DB", None)
        command = [sys.executable, str(manage), "migrate", "--no-input", "--verbosity", "0"]
    else:
        # Packaged layout: preserve only what the migration needs. No PYTHONPATH or
        # PYTHONHOME is inherited (the child is isolated anyway), and DJANGO_TEST_DB is
        # never carried in, so the child can only write the book it was pointed at.
        environment = {name: os.environ[name] for name in ("PATH",) if name in os.environ}
        environment.update(settings)
        vendor = ROOT / "vendor"
        paths = [str(ROOT)] + ([str(vendor)] if vendor.is_dir() else [])
        program = ("import sys; sys.path[:0] = " + repr(paths) +
                   "; from django.core.management import execute_from_command_line; "
                   "execute_from_command_line(['manage.py', 'migrate', '--no-input', '--verbosity', '0'])")
        command = [sys.executable, "-I", "-B", "-S", "-c", program]
    try:
        return subprocess.run(command, cwd=str(ROOT), env=environment, capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired as problem:
        raise MigrationError("the migration step timed out: " + str(problem)) from problem


def _rehearse(copy, clone, profile, key, manifest, recorded, timeout):
    """Run the actual migrations on a private working clone of the verified copy."""
    clone = Path(clone)
    if clone.exists():
        raise MigrationError("The rehearsal directory must be new: " + str(clone))
    clone.mkdir(mode=0o700)
    books = clone / recovery.BOOKS
    # Measured before anything is written: the clone needs its own room on the
    # destination volume, and a rehearsal must not squeeze the verified copy.
    recovery.assert_space(clone.parent, recovery.required_space(copy / recovery.BOOKS))
    recovery.copy_staging(copy / recovery.BOOKS, books)  # the same verified primitives
    for name in sorted(CLONE_HOLD_NAMES):
        (books / name).unlink(missing_ok=True)  # the clone carries its own hold, never an inherited one
    maintenance.write_hold(maintenance.HELD, "job", REHEARSAL_REASON, REHEARSAL_ACTOR, source=books)
    result = _apply(books, profile, key, timeout)
    if result.returncode != 0:
        raise MigrationError("the rehearsal migration failed: " + _tail(result))
    facts = _database(books)
    migrations = [str(name) for name in manifest["migrations"]]
    if facts["applied"] != migrations or facts["head"] != manifest["migration_head"]:
        raise MigrationError("The rehearsal did not reach this release's migration head exactly: it recorded "
                             + facts["head"] + " instead of " + str(manifest["migration_head"]))
    evidence = _evidence(books)
    expected = [{name: entry[name] for name in ("table", "locator", "sha256", "bytes")}
                for entry in recorded["evidence"]]
    if evidence != expected:
        raise MigrationError("The rehearsal did not preserve the book's recorded evidence rows")
    documents = _documents(books)
    if documents != _copy_documents(recorded):
        raise MigrationError("The rehearsal did not preserve the documents the recovery copy carries")
    return {"database_applied": facts["applied"], "database_head": facts["head"],
            "database_migrations": facts["count"], "database_anchor": facts["anchor"],
            "evidence": evidence, "documents": documents}


def _validate(state, profile, manifest, ledger_path, before, recorded):
    """Prove the converted book is this release's book, with the same evidence."""
    facts = installation.preflight(state, profile, manifest, ledger_path)
    if not facts["schema_compatible"]:
        raise MigrationError("the converted book is not a recognized, intact, exactly compatible "
                             "installation: " + "; ".join(facts["reasons"] or facts["upgrade"]
                                                          or [facts["guidance"]]))
    database = _database(state)
    migrations = [str(name) for name in manifest["migrations"]]
    if database["applied"] != migrations or database["head"] != manifest["migration_head"]:
        raise MigrationError("the converted book does not record this release's migration set exactly")
    after = recovery.source_state(state)
    expected = [{name: entry[name] for name in ("table", "locator", "sha256", "bytes")}
                for entry in recorded["evidence"]]
    if after["evidence"] != before["evidence"] or after["evidence"] != expected:
        raise MigrationError("a recorded evidence row changed during the conversion")
    if after["database_anchor"] != before["database_anchor"]:
        raise MigrationError("the book's installation anchor changed during the conversion")
    documents = {entry["path"]: entry["sha256"] for entry in after["files"]
                 if entry["path"] not in recovery.DATABASE_SIDECARS}
    before_documents = {entry["path"]: entry["sha256"] for entry in before["files"]
                        if entry["path"] not in recovery.DATABASE_SIDECARS}
    if documents != before_documents:
        raise MigrationError("a document changed during the conversion")
    return {"head": database["head"], "migrations": database["count"], "applied": database["applied"],
            "anchor": database["anchor"], "evidence": after["evidence"], "book_files": documents}


# --- The job ------------------------------------------------------------------

def run(state, profile_path, ledger_path, manifest_path, copy, approval=None, timeout=None):
    """The one-shot operator migration job. Returns the report; raises MigrationError
    and leaves the book closed when any gate is not met."""
    state, copy = Path(state), Path(copy)
    timeout = TIMEOUT if timeout is None else timeout
    existing = read_record(state)
    try:
        hold = maintenance.read_hold(state)
    except maintenance.MaintenanceError as problem:
        raise MigrationError("The maintenance state is unreadable; the migration job refused: "
                             + str(problem)) from problem
    if existing is not None and existing["phase"] in CLOSED_PHASES:
        raise MigrationError("A migration job has already run against this book (recorded phase "
                             + existing["phase"] + "). This job is one-shot: it does not resume or retry "
                             "automatically. Run server.py status, then restore the verified recovery copy "
                             "or complete the return-to-service check.")
    if hold is None:
        raise MigrationError("Enter maintenance first: the migration job runs only while the book is frozen "
                             "(server.py freeze), and an ordinary startup never migrates.")
    if hold["kind"] != "operator" or hold["status"] != maintenance.FROZEN:
        raise MigrationError("The migration job starts only from an operator freeze. This book is already "
                             "held by a maintenance job (" + hold["status"] + "), and a job does not "
                             "re-run itself.")
    transition = maintenance.transition_lock(timeout, state)
    if transition is None:
        raise MigrationError("Another maintenance transition is in progress; the migration job refused")
    drain = maintenance.drain(timeout, state)
    if drain is None:
        transition.release()
        raise MigrationError("In-flight work is still draining; the migration job refused")
    try:
        try:
            reopened = maintenance.read_hold(state)
        except maintenance.MaintenanceError as problem:
            raise MigrationError("The maintenance state changed under the locks: "
                                 + str(problem)) from problem
        if reopened is None or reopened["kind"] != "operator" or reopened["status"] != maintenance.FROZEN:
            raise MigrationError("The book was reopened or retaken under the locks; the job refused")
        try:
            return _run(state, profile_path, ledger_path, manifest_path, copy, approval, timeout, existing)
        except MigrationError:
            raise
        except (installation.InstallationError, maintenance.MaintenanceError, recovery.RecoveryError,
                sqlite3.Error, OSError, subprocess.SubprocessError) as problem:
            # Every other failure is reported as a refusal, with the book left exactly as
            # it was and the hold still in force.
            raise MigrationError("The migration job refused: " + str(problem)) from problem
    finally:
        drain.release()
        transition.release()


def _run(state, profile_path, ledger_path, manifest_path, copy, approval, timeout, existing):
    profile = installation.load_profile(profile_path)
    manifest = installation.load_manifest(manifest_path)
    facts = installation.preflight(state, profile, manifest, ledger_path)
    if not facts["may_maintain"]:
        raise MigrationError("The migration job runs against a recognized, intact installation: "
                             + "; ".join(facts["reasons"] or [facts["guidance"]]))
    candidate = candidate_facts(manifest_path, manifest)
    plan = plan_conversion(facts, manifest)
    if plan is None:
        return {"job": "none", "phase": "absent", "conversion": "not required",
                "release": candidate["release"], "source_head": facts["database_head"],
                "target_head": candidate["migration_head"], "identity": facts["identity"],
                "maintenance": maintenance.FROZEN,
                "guidance": "This release and this book match exactly: no conversion is required. "
                            "Reopen through the return-to-service comparison: run server.py "
                            "return-service <verified recovery copy>, naming the copy taken during "
                            "this freeze (M12-005, M12_RELEASE.md §1 step 8). A plain thaw is the "
                            "operator path for a maintenance freeze, not the upgrade path for a "
                            "release change: it reopens the book without that baseline comparison."}
    recorded, verified, current = confirm_copy(copy, state, profile_path, ledger_path)
    key = installation.read_key(state)
    binding = {"source_identity": facts["identity"], "installation_id": recorded["installation_id"],
               "source_release": recorded["release"], "source_state_sha256": current["state_sha256"],
               "source_head": plan["source_head"], "copy_sha256": verified["copy_sha256"],
               "candidate": candidate, "planned": plan["planned"]}
    binding_sha256 = _digest_value(binding)
    if existing is not None and existing.get("binding_sha256") != binding_sha256:
        # Nothing has been converted under the recorded plan, so it is discarded and a
        # fresh one is made: a new recovery copy or a different candidate release cannot
        # reuse the earlier rehearsal, and its approval digest no longer applies. The
        # approval is always checked against the plan computed here, never against a
        # digest the operator carried over.
        existing = None
    job_id = existing["job"] if existing else secrets.token_hex(8)
    started = existing.get("started_at", _now()) if existing else _now()
    record = _write_record(state, {
        "version": JOB_VERSION, "job": job_id, "phase": PREPARED, "reason": "",
        "binding_sha256": binding_sha256, "plan_sha256": binding_sha256, "release": candidate["release"],
        "candidate": candidate,  # the candidate release manifest bytes, its migration set and the migration
        # code actually in this tree; the return-to-service comparison (M12-005) re-measures candidate_facts
        # against this so a manifest or migration file swapped after the rehearsal is refused, not just a head.
        "source_head": plan["source_head"], "target_head": plan["target_head"], "planned": plan["planned"],
        "copy": str(copy), "copy_sha256": verified["copy_sha256"],
        "source_state_sha256": current["state_sha256"], "identity": facts["identity"],
        "started_at": started})

    clone = copy.parent / (copy.name + "-rehearsal-" + secrets.token_hex(4))
    try:
        rehearsal = _rehearse(copy, clone, profile, key, manifest, recorded, timeout)
    finally:
        shutil.rmtree(clone, ignore_errors=True)  # the clone is disposable; its facts are recorded
    again = recovery.verify_copy(copy)
    if again["copy_sha256"] != verified["copy_sha256"]:
        raise MigrationError("The rehearsal changed the recovery copy; the job stops before converting")
    plan_sha256 = _digest_value({**binding, "rehearsal": rehearsal})
    record = _write_record(state, {**record, "phase": REHEARSED, "reason": "", "plan_sha256": plan_sha256,
                                   "rehearsal_sha256": _digest_value(rehearsal),
                                   "rehearsal_head": rehearsal["database_head"]})
    base = {"job": job_id, "plan_sha256": plan_sha256, "release": candidate["release"],
            "source_head": plan["source_head"], "target_head": plan["target_head"],
            "planned": plan["planned"], "copy_sha256": verified["copy_sha256"], "identity": facts["identity"]}
    if approval is None:
        return {**base, "phase": REHEARSED, "conversion": "awaiting approval", "approval": plan_sha256,
                "rehearsal_head": rehearsal["database_head"], "maintenance": maintenance.FROZEN,
                "guidance": "Nothing was converted. Run the job again with this approval digest to "
                            "authorize the one-shot conversion."}
    if str(approval) != plan_sha256:
        raise MigrationError("The approval digest does not match this source, recovery copy, candidate "
                             "release and rehearsal. Run the job without an approval to see the digest it "
                             "requires; nothing was converted.")

    # Durable job hold and progress, written before the live conversion begins.
    maintenance.write_hold(maintenance.HELD, "job", JOB_REASON, JOB_ACTOR, source=state)
    record = _write_record(state, {**record, "phase": CONVERTING, "reason": ""})
    try:
        result = _apply(state, profile, key, timeout)
        if result.returncode != 0:
            raise MigrationError("the migration step failed: " + _tail(result))
        record = _write_record(state, {**record, "phase": CONVERTED, "reason": ""})
        validation = _validate(state, profile, manifest, ledger_path, current, recorded)
    except (MigrationError, OSError, sqlite3.Error, subprocess.SubprocessError, recovery.RecoveryError,
            installation.InstallationError, maintenance.MaintenanceError) as problem:
        reason = str(problem)[:400]
        try:
            _write_record(state, {**record, "phase": FAILED, "reason": reason})
        except MigrationError:
            pass  # the record could not be written; the job hold still keeps the book closed
        raise MigrationError("The migration job failed and the book stays held: " + reason
                             + ". Do not run it again: keep the diagnostics, restore the verified recovery "
                             "copy or complete the return-to-service check.")
    record = _write_record(state, {**record, "phase": VALIDATED, "reason": "",
                                   "validation_sha256": _digest_value(validation),
                                   "migration_head": validation["head"],
                                   "migrations": validation["migrations"]})
    return {**base, "phase": VALIDATED, "conversion": "converted", "approval": plan_sha256,
            "migration_head": validation["head"], "migrations": validation["migrations"],
            "evidence_rows": len(validation["evidence"]),
            "book_files": len(validation["book_files"]),  # documents plus the key and initialization record
            "maintenance": maintenance.HELD,
            "guidance": "The book is converted and stays held under the maintenance job. Run the "
                        "return-to-service comparison (M12-005) before reopening: an operator thaw cannot "
                        "clear this hold."}
