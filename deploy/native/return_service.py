"""Return one verified book to service, or guide a clean rollback (M12-005).

Standard library only, like the other launcher modules, so the launcher can compare a
converted book against its verified baseline and reopen it, or stage a rollback, before
Django is consulted. Nothing here migrates, serves, contacts anything, or switches the
installation by itself.

Contract: UPGRADE_ROADMAP.md §Proposed operator flow step 5 ("Check database integrity,
migration state, account balances, receivables, work and invoice counts, document hashes,
owner access and reminder schedule against the baseline. Explain any expected differences.
Reopen only after validation. Reject stale forms across the change") and step 6 ("On
failure keep writes closed and preserve diagnostics. Before new writes, restore the
matching old application, configuration and verified snapshot into clean storage and
recheck. Never run an old app against a newer unsupported schema. Invalidate old sessions
on restore. If new work exists, preserve both states and require reconciliation before
switching. Never silently roll back over someone's work"), M12_TICKETS.md 005 ("Failed
check holds freeze. Restore matching old files and state, invalidate sessions and stale
forms. Preserve both versions if writes resumed"), M0_TECHNICAL_PLAN §Backup, restore,
and update gate (verify a staging restore before an update; keep a documented rollback
route), M0_RETENTION §Product behavior (a restore rehearsal must prove that database
records and documents match), PERMISSIONS.md §Authority by operation (restore and
recovery are local operator procedures; enforcement: "Verify a restore invalidates
sessions and stale submissions") and DEC-UPGRADE-001 (Books performs no automatic
action).

Mechanics:
- Operator gate. Return to service runs only while the book is held. The conversion
  path reopens only the recorded job phase `validated` — the actual gate for a verified
  conversion — and re-checks the job's exclusive binding: the recovery copy the job
  verified (its digest), the job record (plan, source state, source identity) and the
  target (this release's migration head). A prepared, rehearsed, converting, converted
  or failed record is refused with the restore guidance; a failed check holds the freeze.
- A compatible replacement (no conversion was required) has its own path: under the
  operator freeze the book is compared against the recovery copy taken during the
  freeze, and only an exactly compatible book reopens. A book whose recorded job still
  shows a conversion planned, rehearsed, in progress, completed but not yet returned, or
  failed is held to the conversion gate instead, even under an operator freeze, so an
  unconverted prior-release book is refused by name and pointed at the rollback drill
  rather than mistaken for a compatible book.
- Under the maintenance transition lock and the exclusive drain, so nothing is admitted
  mid-comparison and no thaw can slip in underneath.
- Comparison against the original (the verified copy): database integrity, migration
  state, account balances and receivables, invoice and work counts, every document,
  the signing key and the initialization record, the owner login records and the
  reminder schedule. The only expected difference is the book database's own bytes —
  the conversion rewrote the schema; the operational facts must match exactly. The held
  book's database is settled (its WAL checkpointed into the file, the transient sidecars
  cleared) before it is measured, so the baseline a completed reopen records is stable
  rather than a database plus whatever WAL state happened to be resident.
- Stale forms: every stored session is invalidated on reopen and on a rollback restore
  (including sessions a restored copy carries), so a form opened before the change
  cannot post after it.
- Resume once: the reopen clears the hold exactly once — the maintenance job's hold on the
  conversion path, the operator freeze on the compatible path — and records the completion
  (phase `returned`); a later run finds no hold and refuses. A `returned` record is not
  a closed phase, so a future release may plan a new migration job against the book.
- Clean rollback drill (before reopening): `restore` stages the verified copy's book,
  settings, installation record and release manifest into a NEW private target outside
  book storage, invalidates the restored sessions, holds the target for the matching
  prior-release checks, and rechecks it against the copy's own release manifest. It
  never overwrites, never switches the installation, and preserves the live book and
  its recorded failed state untouched. A book installed before this workflow carries no
  installation anchor (storage `book-legacy`), so `restore` refuses to stage it and names
  the missing anchor explicitly: keep the freeze, preserve the frozen book and the verified
  copy untouched, switch nothing, and use no manual bypass that points an old release at the
  verified copy or serves it — a pre-M12 book requires a separately tested restore into clean
  isolated storage. After a reopen, a rollback is refused once new writes have resumed: both
  states are preserved for reconciliation.
- Explicit return of the staged target: `return_restored` reopens ONLY a staged rollback
  target, and only after re-binding it to the exact verified copy it was staged from and
  the prior release that copy carries — never to this release's candidate, and never by
  switching the installation. It reads the target's own restore receipt, re-verifies the
  copy, checks the target's settings, release manifest and installation record against the
  copy, and requires the release actually executing this command to be that prior release: its
  manifest must match the copy's release manifest byte for byte, and
  `migration_job.candidate_facts` must find the migration set that manifest declares in the
  tree actually running here. A rollback target is returned to service by the matching prior
  release's own launcher, never by the release that failed to upgrade. Its `state` argument is
  the original held source: the matching prior release runs this command while it is still
  pointed at that held source, with the staged target as its argument, and only after a
  successful return does the operator switch the settings, installation record and state to the
  target — never before, and never by pointing the old release at the verified copy. It then runs
  `preflight` against the copy's own profile/release/record (matching prior code only),
  re-invalidates sessions, settles and re-measures, and refuses a wrong copy, a rehearsal or
  already-open target, a modified staged state, evidence or document drift, or mismatched
  settings. On success it clears only the target's `restoring` hold.
- Exclusive cutover: exactly one book derived from one identity comes back to service. After
  every check has passed and BEFORE the target's hold is cleared, the original book is durably
  retired: its hold moves from the job's `held` to the job's `retired` naming the target, and
  its job record is annotated with that target, the copy and the time. Its data, documents and
  recorded job are preserved; only the hold changes. The hold and the record are re-read under
  the locks, and a mismatch fails closed with both books closed. Afterwards no path reopens the
  retired source: `return-service` refuses it, `restore` refuses to stage a further target, and
  `return-restored` refuses any target other than the one that retirement names. A repeat of
  `return-restored` after an interruption completes that same cutover; a repeat after it
  completed finds no hold. A failed check leaves the target held.
"""
import hashlib
import json
import os
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import installation
import maintenance
import migration_job
import recovery

RETURN_ACTOR = "return-service"
RESTORE_ACTOR = "return-service-restore"
RESTORE_REASON = "return service (M12-005): rollback restore held for the matching prior-release checks"
RETIRE_ACTOR = "return-service-cutover"
#: The durable hold that retires the original book's release when a rollback target takes service.
#: Its reason names the target, so the retirement is self-describing: no later command can reopen
#: the retired book or return a second staged target (UPGRADE_ROADMAP.md step 6: exactly one book
#: derived from one identity returns to service).
RETIRE_REASON = ("return service (M12-005): rollback cutover; this book's release is retired and the"
                 " book returned to service is the staged target ")
#: The self-contained record a staged rollback target carries (outside its book part), so an
#: explicit return can re-check the target against the exact verified copy it was staged from.
RESTORE_RECEIPT = "restore-receipt.json"
RECEIPT_VERSION = "m12-005-restore-1"

#: Operational measures compared with the verified baseline. The selected tables and
#: columns exist in both releases of a supported pair (the conversion may change the
#: database's bytes, never these facts), and every amount is an exact integer minor unit.
MEASURE_QUERIES = (
    ("balances", "SELECT a.code, l.direction, SUM(l.amount_cents) FROM ledger_journal_line l"
                 " JOIN core_ledgeraccount a ON a.id = l.account_id"
                 " GROUP BY a.code, l.direction ORDER BY a.code, l.direction"),
    ("receivables", "SELECT i.id, COALESCE(i.number, ''), i.frozen_total_cents,"
                    " (SELECT COALESCE(SUM(p.amount_cents), 0) FROM core_paymentapplication p"
                    " WHERE p.invoice_id = i.id AND p.status = 'applied') FROM core_invoice i"
                    " WHERE i.status = 'issued' AND i.superseded_by_id IS NULL ORDER BY i.id"),
    ("invoices_work", "SELECT 'invoice', status, COUNT(*) FROM core_invoice GROUP BY status"
                      " UNION ALL SELECT 'payment', status, COUNT(*) FROM core_clientpayment"
                      " UNION ALL SELECT 'application', status, COUNT(*) FROM core_paymentapplication"
                      " UNION ALL SELECT 'workweek', status, COUNT(*) FROM core_workweek"
                      " UNION ALL SELECT 'allocation', '', COUNT(*) FROM core_invoiceworkallocation"
                      " UNION ALL SELECT 'adjustment', '', COUNT(*) FROM core_workadjustment"
                      " UNION ALL SELECT 'client', '', COUNT(*) FROM core_client"
                      " UNION ALL SELECT 'engagement', '', COUNT(*) FROM core_engagement"
                      " ORDER BY 1, 2"),
    ("owner_authentication", "SELECT id, username, password, is_active, is_staff, is_superuser"
                             " FROM auth_user ORDER BY id"),
    ("reminder_settings", "SELECT id, confirmation_weekday, confirmation_time, followup_weekday,"
                          " followup_time, billing_cadence, review_from, default_payment_term,"
                          " currency FROM core_business ORDER BY id"),
)


class ReturnError(Exception):
    """Return to service is refused, a comparison failed, or the rollback is unsafe."""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _digest_value(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("utf-8")).hexdigest()


def business_measures(books):
    """The operational facts of one book database, read-only: balances and
    receivables, invoice and work counts, owner login records and the reminder
    schedule. Integrity-checked first, so a corrupt database never compares equal."""
    try:
        connection = recovery._open_read_only(Path(books) / installation.DATABASE_FILE)
    except recovery.RecoveryError as problem:
        raise ReturnError(str(problem)) from problem
    try:
        recovery.check_database(connection)
        return {name: [list(row) for row in connection.execute(sql).fetchall()]
                for name, sql in MEASURE_QUERIES}
    except (recovery.RecoveryError, sqlite3.Error) as problem:
        raise ReturnError("The book's business measures cannot be read: " + str(problem)) from problem
    finally:
        connection.close()


def _invalidate_sessions(books):
    """Reject stale forms: no session established before the change survives the
    change (PERMISSIONS.md enforcement: a restore invalidates sessions and stale
    submissions). Django keeps the CSRF token in a cookie, not in the session, so
    deleting the stored sessions is not a CSRF-token wipe: it is what makes a
    pre-change submission fail. A form opened before the change posts against a
    session row that no longer exists, so the browser is anonymous and the action
    is refused; re-authentication then rotates the session key (login token
    rotation), so the old session cookie cannot be reused. The stored sessions and
    the login records they authenticated are the durable state this clears."""
    database = Path(books) / installation.DATABASE_FILE
    try:
        connection = sqlite3.connect(str(database))
    except sqlite3.Error as problem:
        raise ReturnError("The book database cannot be opened to invalidate sessions") from problem
    try:
        cleared = connection.execute("SELECT COUNT(*) FROM django_session").fetchone()[0]
        connection.execute("DELETE FROM django_session")
        connection.commit()
    except sqlite3.Error as problem:
        raise ReturnError("Stored sessions could not be invalidated: " + str(problem)) from problem
    finally:
        connection.close()
    return int(cleared)


def _settle(state):
    """Checkpoint the held book's own WAL into its database file and clear the transient
    sidecars before it is measured (the same primitive the recovery copy uses). A committed
    change still resident in a WAL would otherwise make the same quiescent book measure
    differently a moment later, and a completed reopen would not record a stable baseline."""
    try:
        recovery._settle_database(state)
    except recovery.RecoveryError as problem:
        raise ReturnError("The book's database cannot be settled for measurement: "
                          + str(problem)) from problem


def _document_digests(entries):
    return {entry["path"]: entry["sha256"] for entry in entries
            if entry["path"] not in recovery.DATABASE_SIDECARS}


def _file_digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _bind_settings_to_copy(recorded, profile_path, ledger_path):
    """Bind the live installation's profile and installation record to the verified
    recovery copy at the return. The profile and the record live outside book storage,
    so the source-state measure never weighs them: a setting changed after the copy is a
    change the verified baseline never saw, and the return refuses rather than reopen
    against it (the same binding the migration job applies before converting)."""
    members = {entry["path"]: entry["sha256"] for entry in recorded["members"]}
    profile_member = recovery.SETTINGS + "/installation.json"
    if _file_digest(profile_path) != members.get(profile_member):
        raise ReturnError("The installation profile has changed since this recovery copy was taken; the"
                          " book does not return to service against settings the verified copy does not"
                          " carry. Take a new recovery copy.")
    ledger_member = recovery.INIT + "/installation.json"
    ledger_path = Path(ledger_path)
    if ledger_path.exists():
        if _file_digest(ledger_path) != members.get(ledger_member):
            raise ReturnError("The installation record has changed since this recovery copy was taken; the"
                              " book does not return to service against a record the verified copy does not"
                              " carry. Take a new recovery copy.")
    elif ledger_member in members:
        raise ReturnError("This recovery copy carries an installation record the installation no longer"
                          " has; the book does not return to service. Take a new recovery copy.")


def _staged_measure(books):
    """The operational facts a staged rollback target must still present when it is returned:
    balances, receivables, counts, owner authentication and reminder schedule, every evidence
    row, every document (with the key and initialization record), and the migration head and
    anchor. Like the converted return, the database's own bytes may settle differently a moment
    later, so the target is judged by these facts, not by a byte-for-byte database hash."""
    measures = business_measures(books)
    after = recovery.source_state(books)
    return {"measures": measures, "evidence": after["evidence"],
            "documents": _document_digests(after["files"]),
            "anchor": after["database_anchor"], "head": after["database_head"]}


def _compare(state, copy_path, recorded):
    """Compare the live book against the verified baseline and return the facts.
    The only expected difference is the book database's own bytes."""
    baseline = business_measures(copy_path / recovery.BOOKS)
    current = business_measures(state)
    if baseline != current:
        changed = sorted(name for name in baseline if baseline[name] != current[name])
        raise ReturnError("The book does not match its verified baseline: " + ", ".join(changed)
                          + " differ from the recovery copy. Writes stay closed; run server.py"
                          " status, keep the diagnostics, and restore the verified recovery copy")
    after = recovery.source_state(state)
    expected = [{key: entry[key] for key in ("table", "locator", "sha256", "bytes")}
                for entry in recorded["evidence"]]
    if after["evidence"] != expected:
        raise ReturnError("A recorded evidence row changed since the verified copy; the book"
                          " does not return to service")
    if _document_digests(after["files"]) != _document_digests(recorded["source_state"]["files"]):
        raise ReturnError("A document, the signing key or the initialization record changed"
                          " since the verified copy; the book does not return to service")
    if after["database_anchor"] != recorded["database_anchor"]:
        raise ReturnError("The book's installation anchor changed since the verified copy")
    return baseline, current, after


# --- The durable rollback cutover ----------------------------------------------

def _retirement_target(hold):
    """The staged target a recorded retirement names, or None when this hold records none."""
    if hold is None or hold["status"] != maintenance.RETIRED:
        return None
    if not hold["reason"].startswith(RETIRE_REASON):
        raise ReturnError("The recorded retirement does not name the target it retired this book"
                          " for; run server.py status and keep the diagnostics")
    return hold["reason"][len(RETIRE_REASON):]


def _retired_refusal(hold, action):
    """Every refusal that a completed cutover makes permanent, in one place."""
    return ReturnError("This book's release was retired by a completed rollback cutover to "
                       + (_retirement_target(hold) or "an unnamed target") + "; " + action
                       + " refused. The book that returned to service is that staged target, not"
                         " this one. Preserve both states and reconcile with the owner before"
                         " switching (UPGRADE_ROADMAP.md step 6); nothing was written.")


def _retire_source(state, target_books, verified, record):
    """Retire the original book's release durably, BEFORE the staged target's hold is cleared, so
    exactly one book derived from this identity returns to service. The book's data, documents and
    recorded job are preserved: only the hold changes, from the job's `held` to the job's `retired`,
    and it names the target taking service. The record is annotated first and the hold second, so an
    interruption between the two leaves a book still held by its job that the same command can
    complete; the hold and the record are then re-read under the locks and anything unexpected fails
    closed with both books closed.
    """
    named = str(recovery._normalized(target_books))
    if record is not None:
        migration_job._write_record(state, {**record, "retired_by": RETIRE_ACTOR,
                                            "retired_at": _now(), "retired_target": named,
                                            "retired_copy_sha256": verified["copy_sha256"]})
    maintenance.write_hold(maintenance.RETIRED, "job", RETIRE_REASON + named, RETIRE_ACTOR, source=state)
    try:
        hold = maintenance.read_hold(state)
        again = migration_job.read_record(state)
    except (maintenance.MaintenanceError, migration_job.MigrationError) as problem:
        raise ReturnError("The rollback cutover could not be confirmed under the locks; the staged"
                          " target was not opened and both books stay closed: "
                          + str(problem)) from problem
    if hold is None or hold["kind"] != "job" or hold["status"] != maintenance.RETIRED:
        raise ReturnError("The rollback cutover did not durably retire this book's release; the"
                          " staged target was not opened and both books stay closed. Run server.py"
                          " status, then return-restored with the same target")
    if again is not None and str(again.get("retired_target", "")) != named:
        raise ReturnError("The recorded retirement names " + str(again.get("retired_target", ""))
                          + ", not the target this command is opening; both books stay closed."
                          " Return the target the job record names")
    return hold


# --- Return to service -------------------------------------------------------

def run(state, profile_path, ledger_path, manifest_path, copy=None, timeout=None):
    """The return-to-service comparison and the single authorized reopen. Returns the
    report; raises ReturnError and leaves the book held when any gate is not met."""
    state = Path(state)
    timeout = 900 if timeout is None else timeout
    try:
        record = migration_job.read_record(state)
    except migration_job.MigrationError as problem:
        raise ReturnError("The maintenance job record is unreadable; return to service refused: "
                          + str(problem)) from problem
    try:
        hold = maintenance.read_hold(state)
    except maintenance.MaintenanceError as problem:
        raise ReturnError("The maintenance state is unreadable; return to service refused: "
                          + str(problem)) from problem
    if hold is None:
        if record is not None and record["phase"] == migration_job.RETURNED:
            raise ReturnError("This book was already returned to service. Jobs resume exactly once"
                              " at the reopen; a later upgrade runs a new migration job, not this"
                              " command.")
        raise ReturnError("Return to service runs only while the book is held. Run server.py status"
                          " and follow the recorded guidance.")
    transition = maintenance.transition_lock(timeout, state)
    if transition is None:
        raise ReturnError("Another maintenance transition is in progress; return to service refused")
    drain = maintenance.drain(timeout, state)
    if drain is None:
        transition.release()
        raise ReturnError("In-flight work is still draining; return to service refused")
    try:
        try:  # re-read under the locks, like the job and the backup do
            hold = maintenance.read_hold(state)
            record = migration_job.read_record(state)
        except (maintenance.MaintenanceError, migration_job.MigrationError) as problem:
            raise ReturnError("The maintenance state changed under the locks: "
                              + str(problem)) from problem
        if hold is None:
            raise ReturnError("The book was reopened under the locks; return to service refused")
        if hold["status"] == maintenance.RETIRED:
            raise _retired_refusal(hold, "return to service")
        try:
            # The hold and the recorded job together name the path. The maintenance job's own
            # hold always means a conversion happened or was attempted here. An operator freeze
            # on a book whose job record still shows a planned, rehearsed, converting, converted,
            # validated or failed conversion is the same conversion gate — the book is not a
            # compatible replacement while a conversion is open. Only a book with no open
            # conversion (no record, or a completed `returned` one) is compared as one.
            if hold["kind"] == "job" or (record is not None
                                         and record["phase"] != migration_job.RETURNED):
                return _return_converted(state, profile_path, ledger_path, manifest_path,
                                         copy, hold, record)
            return _return_compatible(state, profile_path, ledger_path, manifest_path, copy, hold)
        except ReturnError:
            raise
        except (installation.InstallationError, maintenance.MaintenanceError, recovery.RecoveryError,
                migration_job.MigrationError, sqlite3.Error, OSError) as problem:
            raise ReturnError("Return to service refused: " + str(problem)) from problem
    finally:
        drain.release()
        transition.release()


def _return_converted(state, profile_path, ledger_path, manifest_path, copy, hold, record):
    """The conversion path: the operator gate is the job's validated record, and the
    reopen is bound to the exact backup, job plan and target the job recorded."""
    if record is None:
        raise ReturnError("A book held by a maintenance job must carry its job record;"
                          " run server.py status before returning it to service.")
    if record["phase"] == migration_job.RETURNED:
        raise ReturnError("The recorded job was already returned to service, yet a hold is"
                          " recorded again. Jobs resume exactly once per conversion; run"
                          " server.py status and follow the recovery notes in NATIVE_INSTALL.md.")
    if record["phase"] != migration_job.VALIDATED:
        raise ReturnError("Only a validated conversion returns this book to service. The recorded"
                          " job phase is " + record["phase"] + "; writes stay closed and the"
                          " diagnostics are preserved. Run server.py restore <verified recovery"
                          " copy> <new target> for the clean rollback drill.")
    copy_path = Path(record["copy"])
    if copy is not None and Path(copy).resolve() != copy_path.resolve():
        raise ReturnError("The migration job's verified recovery copy is " + str(copy_path)
                          + "; return to service compares against that copy")
    verified = recovery.verify_copy(copy_path, state=state, ledger_path=ledger_path)
    recorded = recovery.copy_manifest(copy_path)
    if verified["copy_sha256"] != record["copy_sha256"]:
        raise ReturnError("The recovery copy no longer matches the copy the migration job"
                          " verified; return to service refuses and the book stays held")
    if recorded["source_state"]["state_sha256"] != record["source_state_sha256"]:
        raise ReturnError("The recovery copy's recorded source state does not match the job's"
                          " plan; return to service refuses")
    profile = installation.load_profile(profile_path)
    manifest = installation.load_manifest(manifest_path)
    if record["target_head"] != manifest["migration_head"]:
        raise ReturnError("The job's recorded target head " + record["target_head"]
                          + " is not this release's " + manifest["migration_head"]
                          + "; the matching release must serve the book it converted")
    # The head alone is not enough: re-measure the candidate the job planned against — the migration
    # set its manifest declares and the migration files actually in this tree — and refuse a candidate
    # whose declared set or code changed after the rehearsal approved the conversion. (manifest_sha256
    # and the release name are job-planning facts, not return facts: the installed release manifest and
    # a candidate manifest that declare the same migration pair must agree here.)
    candidate = migration_job.candidate_facts(manifest_path, manifest)
    recorded_candidate = record.get("candidate") or {}
    if any(candidate.get(key) != recorded_candidate.get(key)
           for key in ("migration_head", "migrations_sha256", "tree_sha256")):
        raise ReturnError("The candidate release manifest or the migration code in this release tree no"
                          " longer matches the candidate the migration job planned against; the book does"
                          " not return to service under a candidate it cannot account for")
    # The profile and installation record live outside book storage, so the source-state
    # comparison never weighed them: bind them to the verified copy the job recorded.
    _bind_settings_to_copy(recorded, profile_path, ledger_path)
    facts = installation.preflight(state, profile, manifest, ledger_path)
    if not facts["schema_compatible"]:
        raise ReturnError("The converted book is not a recognized, intact, exactly compatible"
                          " installation: " + "; ".join(facts["reasons"] or facts["upgrade"]
                                                        or [facts["guidance"]]))
    if facts["identity"] != record["identity"] or facts["identity"] != verified["book_identity"]:
        raise ReturnError("The book's identity does not match the recorded job and the verified"
                          " copy; return to service refuses")
    baseline, current, after = _compare(state, copy_path, recorded)
    sessions = _invalidate_sessions(state)
    _settle(state)  # the reopened baseline is recorded against the settled database
    comparison = _digest_value({"baseline": baseline, "book": current,
                                "evidence": after["evidence"]})
    reopened = recovery.source_state(state)
    migration_job._write_record(state, {**record, "phase": migration_job.RETURNED, "reason": "",
                                        "returned_by": RETURN_ACTOR, "returned_at": _now(),
                                        "sessions_invalidated": sessions,
                                        "comparison_sha256": comparison,
                                        "reopened_state_sha256": reopened["state_sha256"]})
    maintenance.end_hold("job", state)
    return {"return": "reopened", "conversion": "converted", "phase": migration_job.RETURNED,
            "release": str(manifest.get("release", "")), "migration_head": manifest["migration_head"],
            "identity": facts["identity"], "copy": str(copy_path),
            "copy_sha256": verified["copy_sha256"], "comparison_sha256": comparison,
            "evidence_rows": len(after["evidence"]),
            "book_files": len(_document_digests(after["files"])),
            "sessions_invalidated": sessions, "maintenance": maintenance.OPEN,
            "guidance": "Integrity, migration state, balances, receivables, invoice and work"
                        " counts, document bytes, owner authentication and reminder settings match"
                        " the verified baseline; the expected difference is the converted database's"
                        " own bytes. Pre-change sessions are invalidated, so stale forms cannot"
                        " post. Reminder scans and normal service resume exactly once with this"
                        " reopen; a second return-service run finds no hold and refuses, and a"
                        " future release may plan a new migration job against this book."}


def _return_compatible(state, profile_path, ledger_path, manifest_path, copy, hold):
    """The compatible replacement path: this release and this book match exactly, so no
    conversion ran; the book still returns only after the baseline comparison."""
    if hold["kind"] != "operator" or hold["status"] != maintenance.FROZEN:
        raise ReturnError("A compatible replacement returns to service from the operator freeze"
                          " it was taken under; this hold (" + hold["status"] + ") names no"
                          " completed comparison.")
    if copy is None:
        raise ReturnError("A compatible replacement compares against the recovery copy taken"
                          " during the freeze: return-service <verified recovery copy>")
    copy_path = Path(copy)
    verified = recovery.verify_copy(copy_path, state=state, ledger_path=ledger_path)
    recorded = recovery.copy_manifest(copy_path)
    profile = installation.load_profile(profile_path)
    manifest = installation.load_manifest(manifest_path)
    _bind_settings_to_copy(recorded, profile_path, ledger_path)
    facts = installation.preflight(state, profile, manifest, ledger_path)
    if not facts["schema_compatible"]:
        raise ReturnError("This book's schema is not exactly compatible with this release;"
                          " a compatible replacement reopens only an exactly compatible book."
                          " Run the approved migration job or restore the matching release.")
    current = recovery.source_state(state)
    if recorded["source_state"]["state_sha256"] != current["state_sha256"]:
        raise ReturnError("The recovery copy is stale: the book's files, evidence or migration"
                          " state changed during maintenance; take a new recovery copy before"
                          " returning to service")
    baseline, _current, after = _compare(state, copy_path, recorded)
    if baseline != business_measures(state):  # the state measure already proves it; state it anyway
        raise ReturnError("The book does not match its verified baseline measures")
    sessions = _invalidate_sessions(state)
    _settle(state)  # leave the reopened book measured the same way it was compared
    comparison = _digest_value({"baseline": baseline, "book": business_measures(state),
                                "evidence": after["evidence"]})
    maintenance.end_hold("operator", state)
    return {"return": "reopened", "conversion": "not required", "phase": "absent",
            "release": str(manifest.get("release", "")), "migration_head": manifest["migration_head"],
            "identity": facts["identity"], "copy": str(copy_path),
            "copy_sha256": verified["copy_sha256"], "comparison_sha256": comparison,
            "evidence_rows": len(after["evidence"]),
            "book_files": len(_document_digests(after["files"])),
            "sessions_invalidated": sessions, "maintenance": maintenance.OPEN,
            "guidance": "No conversion was required: the book is byte-identical to its verified"
                        " baseline and every measure matches. Pre-change sessions are invalidated."
                        " Normal service and reminder scans resume exactly once with this reopen;"
                        " a second return-service run finds no hold and refuses."}


# --- The clean rollback drill -------------------------------------------------

def restore(state, profile_path, ledger_path, manifest_path, copy, target, timeout=None):
    """Stage the verified copy into a NEW clean target for the matching prior release,
    before reopening. Never overwrites, never switches the installation, and preserves
    the live book and its recorded state. Refuses once new writes have resumed, and refuses a
    further target once a rollback cutover has retired this book's release."""
    state, copy, target = Path(state), Path(copy), Path(target)
    timeout = 900 if timeout is None else timeout
    try:
        record = migration_job.read_record(state)
        hold = maintenance.read_hold(state)
    except (migration_job.MigrationError, maintenance.MaintenanceError) as problem:
        raise ReturnError("The maintenance state or job record is unreadable; the rollback"
                          " restore refused: " + str(problem)) from problem
    if hold is None:
        raise ReturnError("Rollback is a maintenance action taken before reopening. The book is"
                          " in service: freeze first. If new work exists, preserve both states and"
                          " reconcile with the owner before switching (UPGRADE_ROADMAP.md step 6).")
    transition = maintenance.transition_lock(timeout, state)
    if transition is None:
        raise ReturnError("Another maintenance transition is in progress; the rollback refused")
    drain = maintenance.drain(timeout, state)
    if drain is None:
        transition.release()
        raise ReturnError("In-flight work is still draining; the rollback refused")
    try:
        try:
            hold = maintenance.read_hold(state)
            record = migration_job.read_record(state)
        except (maintenance.MaintenanceError, migration_job.MigrationError) as problem:
            raise ReturnError("The maintenance state changed under the locks: "
                              + str(problem)) from problem
        if hold is None:
            raise ReturnError("The book was reopened under the locks; the rollback refused")
        try:
            return _restore(state, ledger_path, copy, target, hold, record)
        except ReturnError:
            raise
        except (installation.InstallationError, maintenance.MaintenanceError, recovery.RecoveryError,
                migration_job.MigrationError, sqlite3.Error, OSError) as problem:
            raise ReturnError("The rollback restore refused: " + str(problem)) from problem
    finally:
        drain.release()
        transition.release()


def _check_target(state, copy, target):
    for path in (target, *target.parents):
        if path.is_symlink() or path.is_junction():
            raise ReturnError("The rollback target path passes through a link")
    if target.exists():
        raise ReturnError("The rollback target must be a new directory; nothing is overwritten")
    if not target.parent.is_dir():
        raise ReturnError("Create the rollback target's parent directory first")
    if installation.private_bits(target.parent):
        raise ReturnError("The rollback target's parent is readable by group or other")
    state_here, copy_here, target_here = (recovery._normalized(p) for p in (state, copy, target))
    for root, other, label in ((state_here, target_here, "book storage"),
                               (copy_here, target_here, "the verified recovery copy")):
        if root == other or root in other.parents or other in root.parents:
            raise ReturnError("Choose a rollback target outside " + label)


def _restore(state, ledger_path, copy, target, hold, record):
    if hold["status"] == maintenance.RETIRED:
        raise _retired_refusal(hold, "staging a further rollback target")
    verified = recovery.verify_copy(copy, state=state, ledger_path=ledger_path)
    recorded = recovery.copy_manifest(copy)
    if record is not None:
        if record["copy_sha256"] != verified["copy_sha256"]:
            raise ReturnError("Restore the recovery copy the migration job verified ("
                              + record["copy"] + "); this copy is a different set of bytes")
        if recorded["source_state"]["state_sha256"] != record["source_state_sha256"]:
            raise ReturnError("This copy is not the source state the job planned against; restore"
                              " the verified recovery copy the job recorded")
        if record["phase"] == migration_job.RETURNED:
            _settle(state)  # the recorded reopened baseline is a settled measure
            current = recovery.source_state(state)
            if current["state_sha256"] != str(record.get("reopened_state_sha256", "")):
                raise ReturnError("Unsafe rollback refused: new writes have resumed after the"
                                  " return to service. Preserve both the current book and the"
                                  " verified copy and reconcile with the owner before switching"
                                  " (UPGRADE_ROADMAP.md step 6). Nothing was written.")
    elif recorded["source_state"]["state_sha256"] != recovery.source_state(state)["state_sha256"]:
        raise ReturnError("This copy does not match this book's current state; take a verified"
                          " recovery copy of the frozen book before restoring it")
    _check_target(state, copy, target)
    recovery.assert_space(target.parent, recovery.required_space(copy / recovery.BOOKS))
    target.mkdir(mode=0o700)
    try:
        books = target / recovery.BOOKS
        recovery.copy_staging(copy / recovery.BOOKS, books)  # the same verified primitives
        for name in sorted(maintenance.LOCK_FILES | {maintenance.STATE_FILE, maintenance.JOB_FILE}):
            (books / name).unlink(missing_ok=True)  # the target carries its own hold, never an inherited one
        members = {entry["path"]: entry for entry in recorded["members"]}
        ledger_member = recovery.INIT + "/installation.json"
        parts = {recovery.SETTINGS + "/installation.json": recovery._part_file(target, recovery.SETTINGS),
                 recovery.RELEASE: target / recovery.RELEASE}
        if ledger_member in members:  # a legacy copy carries no installation record
            parts[ledger_member] = recovery._part_file(target, recovery.INIT)
        ledger_target = target / recovery.INIT / "installation.json"
        for member, destination in parts.items():
            recovery._write_file(copy / member, destination, member, {})
        sessions = _invalidate_sessions(books)  # restored sessions are stale forms too
        recovery._settle_database(books)
        maintenance.write_hold(maintenance.RESTORING, "job", RESTORE_REASON, RESTORE_ACTOR,
                               source=books)  # the target is held for the checks, never serviceable
        profile_copy = recovery._copied_profile(copy)
        release_copy = recovery._copied_release(copy)
        facts = installation.preflight(books, profile_copy, release_copy, ledger_target)
        # A book installed before this maintenance workflow carries no installation anchor, so its
        # storage is book-legacy and this release cannot stage a rollback target for it. Name the
        # missing anchor explicitly and stop: the frozen book and the verified copy are preserved
        # untouched, nothing is switched, and there is no manual bypass that points an old release
        # at the verified copy or serves it. A pre-M12 book requires a separately tested restore
        # into clean isolated storage, never this drill (UPGRADE_ROADMAP.md step 6: "restore the
        # matching old application, configuration and verified snapshot into clean storage and
        # recheck ... Never run an old app against a newer unsupported schema").
        if facts["storage"] == "book-legacy":
            raise ReturnError("The verified copy carries a book installed before this maintenance"
                              " workflow: its database has no installation anchor, so its storage is"
                              " book-legacy and this release stages rollback targets only for a book"
                              " that carries one. Stop and keep the freeze: the frozen book and the"
                              " verified copy are preserved untouched, nothing is switched, and there"
                              " is no manual bypass that points an old release at the verified copy or"
                              " serves it. A pre-M12 book requires a separately tested restore into"
                              " clean isolated storage, not this drill. The staged target was removed.")
        # The target deliberately carries the restore hold, and preflight reports a held book
        # in its closing guidance. schema_compatible is the fact measured before that note.
        if facts["storage"] != "book" or not facts["schema_compatible"]:
            notes = [note for note in facts["reasons"] + facts["upgrade"]
                     if "recorded maintenance hold" not in note]
            raise ReturnError("The restored book is not recognized and exactly compatible with"
                              " the release its verified copy carries: "
                              + "; ".join(notes or facts["reasons"] or facts["upgrade"]
                                          or [facts["guidance"]]))
        again = recovery.verify_copy(copy)
        if again["copy_sha256"] != verified["copy_sha256"]:
            raise ReturnError("The restore disturbed the verified copy; it is reported unchanged"
                              " from its manifest and the staged target was removed")
        staged = _staged_measure(books)  # the settled, session-cleared staged facts
        _write_receipt(target, {
            "version": RECEIPT_VERSION, "copy_sha256": verified["copy_sha256"],
            "release": str(release_copy.get("release", "")), "migration_head": facts["database_head"],
            "identity": verified["book_identity"], "staged_measure": staged, "staged_at": _now()})
    except ReturnError:
        shutil.rmtree(target, ignore_errors=True)  # a refusal never leaves a partial restore behind
        raise
    except (recovery.RecoveryError, maintenance.MaintenanceError, installation.InstallationError,
            sqlite3.Error, OSError) as problem:
        shutil.rmtree(target, ignore_errors=True)
        raise ReturnError("The rollback restore refused: " + str(problem)) from problem
    return {"restore": "staged", "target": str(target), "books": str(books),
            "release": str(release_copy.get("release", "")), "database_head": facts["database_head"],
            "prior_release_check": "recognized and exactly compatible with the release the"
                                   " verified copy carries",
            "sessions_invalidated": sessions, "identity": verified["book_identity"],
            "copy_sha256": verified["copy_sha256"],
            "live_book": "preserved unchanged under its recorded hold (" + hold["status"] + ")",
            "guidance": "Books does not switch the installation. Keep the matching prior release"
                        " pointed at the original held source and run `server.py return-restored"
                        " <verified recovery copy> " + str(target) + "` from that prior release; only"
                        " after it returns this target successfully switch the settings, installation"
                        " record and state to the staged target " + str(books) + ", then route traffic."
                        " Never point the old release at the verified copy or serve the copy directly."
                        " The live book, its recorded job state and the verified copy are preserved;"
                        " nothing was overwritten. Never run the old release against a newer schema;"
                        " the target carries its own hold so this release cannot serve it."}


# --- Returning a staged rollback target to service -----------------------------

def _write_receipt(target, receipt):
    """Record what a staged target must still look like when it is returned to service."""
    path = Path(target) / RESTORE_RECEIPT
    if path.is_symlink():
        raise ReturnError("The staged target's restore receipt path is a symlink")
    temporary = path.parent / (path.name + ".new")
    with temporary.open("x", encoding="utf-8") as stream:
        json.dump(receipt, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def _read_receipt(target):
    """The staged target's own record, read from the target. A target with no receipt was
    not staged by this command and cannot be returned to service."""
    path = Path(target) / RESTORE_RECEIPT
    if path.is_symlink():
        raise ReturnError("The staged target's restore receipt is a symlink")
    if not path.is_file():
        raise ReturnError("The staged target has no restore receipt; stage the verified copy with"
                          " server.py restore before returning the target to service")
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as problem:
        raise ReturnError("The staged target's restore receipt cannot be read: " + str(problem)) from problem
    if not isinstance(receipt, dict) or receipt.get("version") != RECEIPT_VERSION:
        raise ReturnError("The staged target's restore receipt is not one this release understands")
    for name in ("copy_sha256", "release", "migration_head", "identity", "staged_measure", "staged_at"):
        if name not in receipt:
            raise ReturnError("The staged target's restore receipt is incomplete")
    if not isinstance(receipt["staged_measure"], dict) or not all(
            key in receipt["staged_measure"] for key in ("measures", "evidence", "documents", "anchor", "head")):
        raise ReturnError("The staged target's restore receipt names malformed staged facts")
    return receipt


def return_restored(state, profile_path, ledger_path, manifest_path, copy, target, timeout=None):
    """Explicitly return a staged rollback target to service, bound to the exact verified copy
    it was staged from and the prior release that copy carries - never to this release's
    candidate, and never by switching the installation. `state` is the original held source: the
    matching prior release runs this command while it is still pointed at that held source, with
    the staged target as its argument, and only after a successful return does the operator switch
    the settings, installation record and state to the target - never before, and never by pointing
    the old release at the verified copy. The release executing it must be that prior
    release: its manifest must match the copy's and its migration tree must be the code that
    manifest declares. Reopens only the target, and only after retiring the original book's release
    durably (its hold names the target; its data and recorded job are preserved), so no later
    command reopens the retired book or returns a second staged target. Raises ReturnError and
    leaves both books held when any gate is not met."""
    state, copy, target = Path(state), Path(copy), Path(target)
    timeout = 900 if timeout is None else timeout
    try:
        record = migration_job.read_record(state)
        hold = maintenance.read_hold(state)
    except (migration_job.MigrationError, maintenance.MaintenanceError) as problem:
        raise ReturnError("The maintenance state or job record is unreadable; the rollback return"
                          " refused: " + str(problem)) from problem
    if hold is None:
        raise ReturnError("The rollback return runs while the live book is still held. The live book is"
                          " in service: stage and return the target before reopening the live book.")
    transition = maintenance.transition_lock(timeout, state)
    if transition is None:
        raise ReturnError("Another maintenance transition is in progress; the rollback return refused")
    drain = maintenance.drain(timeout, state)
    if drain is None:
        transition.release()
        raise ReturnError("In-flight work is still draining; the rollback return refused")
    try:
        try:
            hold = maintenance.read_hold(state)
            record = migration_job.read_record(state)
        except (maintenance.MaintenanceError, migration_job.MigrationError) as problem:
            raise ReturnError("The maintenance state changed under the locks: "
                              + str(problem)) from problem
        if hold is None:
            raise ReturnError("The live book was reopened under the locks; the rollback return refused")
        try:
            return _return_restored(state, ledger_path, manifest_path, copy, target, hold, record, timeout)
        except ReturnError:
            raise
        except (installation.InstallationError, maintenance.MaintenanceError, recovery.RecoveryError,
                migration_job.MigrationError, sqlite3.Error, OSError) as problem:
            raise ReturnError("The rollback return refused: " + str(problem)) from problem
    finally:
        drain.release()
        transition.release()


def _return_restored(state, ledger_path, manifest_path, copy, target, hold, record, timeout):
    target_books = target / recovery.BOOKS
    # Exclusive cutover. A book whose release has already been retired returns exactly one target:
    # the one that retirement names. Re-running this command against that target completes a cutover
    # an interruption stopped between the retirement and the reopen; any other target is refused, so
    # a second staged target can never take service beside the first.
    retired = _retirement_target(hold)
    if retired is not None and retired != str(recovery._normalized(target_books)):
        raise _retired_refusal(hold, "returning this staged target")
    verified = recovery.verify_copy(copy, state=state, ledger_path=ledger_path)
    recorded = recovery.copy_manifest(copy)
    if record is not None and record["copy_sha256"] != verified["copy_sha256"]:
        raise ReturnError("Return the target staged from the recovery copy the migration job verified ("
                          + record["copy"] + "); this copy is a different set of bytes")
    receipt = _read_receipt(target)
    if receipt["copy_sha256"] != verified["copy_sha256"]:
        raise ReturnError("The staged target was staged from a different recovery copy; the rollback"
                          " return refuses and the target stays held")
    if record is not None:
        # A rollback returns to the prior release the copy carries, never forward to this release's
        # candidate: the copy must be the pre-conversion state the job planned to roll back to.
        if recorded["database_head"] != str(record.get("source_head", "")):
            raise ReturnError("This copy is not the pre-conversion state the migration job planned to roll"
                              " back to (its head is " + recorded["database_head"] + ", the job's source head"
                              " is " + str(record.get("source_head", "")) + "); the rollback return refuses")
        if str(recorded["release"]) == str(record.get("release", "")):
            raise ReturnError("The rollback returns to the prior release, not this release's candidate ("
                              + str(recorded["release"]) + "); a wrong candidate is refused")
    members = {entry["path"]: entry["sha256"] for entry in recorded["members"]}
    # The release actually executing this command must be the prior release the verified copy
    # carries, and its migration tree must be the code that manifest declares: candidate_facts
    # measures the migration files really present in the tree running here and refuses a manifest it
    # cannot account for, and its facts must be the copy's own release, head, manifest bytes and
    # applied migration set. A rollback target is returned to service by the matching prior release's
    # own launcher, never reopened by the release that failed to upgrade (UPGRADE_ROADMAP.md step 6:
    # "Never run an old app against a newer unsupported schema" holds in both directions).
    manifest = installation.load_manifest(manifest_path)
    executing = migration_job.candidate_facts(manifest_path, manifest)
    if (executing["release"] != str(recorded["release"])
            or executing["migration_head"] != str(recorded["release_migration_head"])
            or executing["manifest_sha256"] != members.get(recovery.RELEASE)
            or executing["migrations_sha256"] != _digest_value(sorted(recorded["database_applied"]))):
        raise ReturnError("return-restored runs under the release the verified copy carries: the"
                          " release executing here is " + executing["release"] + " (migration head "
                          + executing["migration_head"] + ", manifest " + executing["manifest_sha256"]
                          + "), not the prior release " + str(recorded["release"]) + " (migration head "
                          + str(recorded["release_migration_head"]) + ") this copy carries and whose"
                          " migrations this book has applied. Install the matching prior release and run"
                          " return-restored from it")
    target_transition = maintenance.transition_lock(timeout, target_books)
    if target_transition is None:
        raise ReturnError("Another transition is in progress on the staged target; the rollback return refused")
    target_drain = maintenance.drain(timeout, target_books)
    if target_drain is None:
        target_transition.release()
        raise ReturnError("In-flight work is still draining on the staged target; the rollback return refused")
    try:
        target_hold = maintenance.read_hold(target_books)
        if target_hold is None:
            raise ReturnError("The staged target carries no hold; it was already returned to service or is"
                              " not a staged rollback target")
        if target_hold["kind"] != "job" or target_hold["status"] != maintenance.RESTORING:
            raise ReturnError("The staged target must carry its own job/restoring hold; this hold ("
                              + target_hold["status"] + ") names a rehearsal or an already-open book, not a"
                              " staged rollback target")
        # Bind the target's settings, release manifest and installation record to the copy's own bytes.
        for member, path in ((recovery.SETTINGS + "/installation.json",
                              target / recovery.SETTINGS / "installation.json"),
                             (recovery.RELEASE, target / recovery.RELEASE),
                             (recovery.INIT + "/installation.json",
                              target / recovery.INIT / "installation.json")):
            if path.exists():
                if _file_digest(path) != members.get(member):
                    raise ReturnError("The staged target's " + member + " does not match the verified copy's "
                                      + member + "; the target is not the copy it was staged from")
            elif member in members:
                raise ReturnError("The staged target is missing the copy's " + member)
        # Matching prior code only: preflight against the copy's own profile, release and record.
        profile_copy = recovery._copied_profile(copy)
        release_copy = recovery._copied_release(copy)
        ledger_target = target / recovery.INIT / "installation.json"
        facts = installation.preflight(target_books, profile_copy, release_copy, ledger_target)
        if facts["storage"] == "book-legacy":
            raise ReturnError("The staged target carries a book installed before this maintenance"
                              " workflow: its database has no installation anchor, so its storage is"
                              " book-legacy. Only the matching prior release returns a target this"
                              " release staged, and this release stages targets only for a book that"
                              " carries an anchor. Stop and keep the freeze: the frozen book and the"
                              " verified copy are preserved untouched, nothing is switched, and there"
                              " is no manual bypass that points an old release at the verified copy or"
                              " serves it. A pre-M12 book requires a separately tested restore into"
                              " clean isolated storage, not this drill.")
        if facts["storage"] != "book" or not facts["schema_compatible"]:
            notes = [note for note in facts["reasons"] + facts["upgrade"]
                     if "recorded maintenance hold" not in note]
            raise ReturnError("The staged target is not recognized and exactly compatible with the release"
                              " its verified copy carries: " + "; ".join(notes or facts["reasons"]
                              or facts["upgrade"] or [facts["guidance"]]))
        if facts["database_head"] != recorded["database_head"] or facts["database_head"] != receipt["migration_head"]:
            raise ReturnError("The staged target's migration head " + facts["database_head"]
                              + " is not the prior head " + recorded["database_head"] + " the copy carries")
        if facts["identity"] != verified["book_identity"] or facts["identity"] != receipt["identity"]:
            raise ReturnError("The staged target's identity does not match the verified copy")
        # Stale forms again, then settle and re-measure the staged facts.
        sessions = _invalidate_sessions(target_books)
        recovery._settle_database(target_books)
        staged = _staged_measure(target_books)
        if staged != receipt["staged_measure"]:
            raise ReturnError("The staged target changed since it was staged; stage the verified copy into a"
                              " new target and return that instead")
        expected_evidence = [{key: entry[key] for key in ("table", "locator", "sha256", "bytes")}
                             for entry in recorded["evidence"]]
        if staged["evidence"] != expected_evidence:
            raise ReturnError("The staged target's evidence rows do not match the verified copy")
        if staged["documents"] != _document_digests(recorded["source_state"]["files"]):
            raise ReturnError("A document, the signing key or the initialization record in the staged target"
                              " does not match the verified copy")
        # Exclusive cutover: retire the original book's release durably, then reopen only the target.
        retired_hold = _retire_source(state, target_books, verified, record)
        maintenance.end_hold("job", target_books)
        return {"return": "restored", "phase": maintenance.OPEN, "target": str(target),
                "books": str(target_books), "release": str(release_copy.get("release", "")),
                "migration_head": facts["database_head"], "identity": facts["identity"],
                "copy": str(copy), "copy_sha256": verified["copy_sha256"],
                "sessions_invalidated": sessions, "evidence_rows": len(staged["evidence"]),
                "book_files": len(staged["documents"]), "source_hold": maintenance.RETIRED,
                "retired_source": str(state),
                "retired_target": retired_hold["reason"][len(RETIRE_REASON):],
                "live_book": "retired: its release stays closed under the recorded retirement naming "
                             + str(target_books) + "; its data, documents and recorded job are preserved"
                             " and it was not reopened",
                "guidance": "The staged target is recognized and exactly compatible with the prior release"
                            " its verified copy carries; its evidence and documents match the copy and its"
                            " staged state is unchanged since staging; the release executing this command is"
                            " that prior release and this tree carries the migration code its manifest"
                            " declares. The original book's release is retired and names this target: only"
                            " the target's restoring hold is cleared, and no command reopens the retired"
                            " book or returns a second staged target. Books does not switch the"
                            " installation: this return ran under the matching prior release while it was"
                            " still pointed at the original held source, with this target as its argument;"
                            " now point that prior release at " + str(target_books) + " with the copy's"
                            " settings and installation record, then route traffic. Never point the old"
                            " release at the verified copy or serve the copy directly. A repeat after an"
                            " interruption completes this cutover; a repeat after it completed finds no"
                            " hold."}
    finally:
        target_drain.release()
        target_transition.release()
