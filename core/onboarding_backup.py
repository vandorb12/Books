"""M13-005 slice B: the first Books backup as a local operator action (DEC-ONBOARD-008).

Controlling documents: DECISIONS.md DEC-ONBOARD-008 ("Offer a first Books backup at the end
of setup. Explain what it covers, where to keep a copy and how certificate recovery differs
(DEC-NET-010). Allow the owner to skip and finish. Keep a separate reminder on Overview
until the first successful Books backup"), ONBOARDING_ROADMAP.md step 7 and §Save and
recovery rules, M13_TICKETS.md M13-005 (test success, skip, failure and retry), and
PERMISSIONS.md §Authority by operation, where "Enter maintenance, run backup, restore,
migrate, recover login" is a **local procedure** for the operator and the Owner column and
every web grant carry a dash. This slice adds no view, form, route, template or browser
action, and no web permission can reach it: the durable saved marker below comes only from
the local `server.py first-backup` command, so the later wizard slice can show the offer and
the Overview reminder without the browser gaining backup authority (DEC-NET-005/012 keep
host actions outside the web grants).

What this slice reuses, and what it does not:
- the snapshot is `deploy/native/recovery.py copy_staging` — the same verified primitive the
  daily snapshot helper uses (scripts/snapshot_books.py, docs/manuals/Administrator.md
  §Backup · Take a daily snapshot): the SQLite online backup API from a read-only open, the
  integrity, foreign-key and migration checks in the copy, link refusal, per-file hashing
  with the written bytes re-hashed, a new private destination directory, and refusal when the
  staging path is inside the book data directory. Like the daily snapshot it writes no
  recovery manifest, no settings part and no hold, and it measures no free space. It runs in the
   primitive's `omit_lock_files` mode, which exists for exactly this case: the transient lock
   anchors are the locks this command itself holds, so they are not book records to copy, while
   the durable maintenance state and job records stay inside the snapshot;
- it is not `server.py backup`. That command is the manifest-pinned maintenance copy taken
  while the book is frozen, for the controlled rollback procedure. Nothing here changes it,
  `verify-backup`, `restore`, `return-service`, `migrate-job` or any maintenance transition;
- the book must be **open** and matched: the command re-runs `installation.preflight` after
  it holds the locks and requires recognized book storage, no recorded hold of any kind
  (an operator freeze or the maintenance job's own hold is refused, never bypassed), the
  installation record that matches this book, and a schema exactly compatible with this
  release. While a hold is recorded the operator uses `server.py backup` instead;
- the whole run holds the existing maintenance **transition lock** and the **exclusive drain
  (admission) lock** for its duration, with a bounded timeout: no request or command is
  admitted mid-snapshot, and no freeze or thaw can start or lift underneath it. The locks
  are released on every path, including a refusal.

Evidence rule (rule 5, no silent overwrite): the snapshot is verified from its own bytes
before any book record is written, and only then does the command record the durable
`BookSetupStep` marker for the existing `BookSetup`. A refusal writes no book record. A refusal
before or during the copy — a held book, a busy transition, a still-draining book, an existing
or linked or protected destination, a failed copy — leaves no destination at all, because
`copy_staging` removes its own partial staging directory. A refusal after the copy has verified
keeps that verified snapshot for the operator and records nothing, so the recording can be
retried into a new directory. Either way a retry is safe. The marker's `data` carries a timestamp and nothing else: no destination path, no
institution, no credential, no financial fact. Progress position and revision
(`BookSetup.stage`, `current_step`, `revision`) are never touched, and no model or migration
is added: the marker is one row in the accepted M13-001 `BookSetupStep` table, whose unique
`(setup, key)` pair is the duplicate guard.

Marker contract the Overview reminder consumes:
- key `"first_backup"`, one row per book and key;
- `status = "saved"` (`BookSetupStep.STATUS_SAVED`) means a first Books backup succeeded;
- `status = "skipped"` is the guide's own **Skip for now** marker (DEC-ONBOARD-008). A later
  successful backup replaces that one row's status with `saved`; a saved marker is never
  rewritten, so a repeated run records no second receipt and keeps the original evidence;
- `data = {"completed_at": "<ISO 8601 timestamp>"}` only.

Honesty boundary: a local staging snapshot is not off-site storage and this command proves
no restore. It reports what it verified — the copy's integrity, foreign keys, migration set
and per-file hashes — and Administrator.md §Backup still owns off-host copies, retention and
recovery drills. DEC-ONBOARD-008's certificate-recovery distinction (DEC-NET-010) stays a
separate package: this snapshot carries the book's own signing key with the book data, and
the installation's certificate authority under `server.py network-root` is not part of it.
"""
import os
import sqlite3
from contextlib import closing
from pathlib import Path

#: Stable step key. It never changes meaning between releases (M13-001 marker rule).
STEP_KEY = "first_backup"

#: Bounded wait for the maintenance transition and drain locks. This is an operator action
#: against an open book: long enough for a normal request or reminder scan to finish, short
#: enough that a stuck writer cannot hold the operator's backup indefinitely. A refusal is
#: safe: nothing was written and the command is retried.
LOCK_TIMEOUT = 20.0

#: What the command reports about the marker, so a retry never looks like a new receipt.
MARKER_RECORDED = "recorded"
MARKER_ALREADY = "already_recorded"
MARKER_AFTER_SKIP = "saved_after_skip"
MARKER_ABSENT = "absent"


class BackupRefused(Exception):
    """The first backup refused: nothing was written, and a retry is safe."""


def _native_modules():
    """The matching release tree's stdlib-only installation, maintenance and recovery
    modules, reached the same way scripts/snapshot_books.py reaches them."""
    import sys
    native = Path(__file__).resolve().parents[1] / "deploy" / "native"
    if str(native) not in sys.path:
        sys.path.append(str(native))  # appended, so the repository packages win
    try:
        import installation  # noqa: E402  (stdlib only)
        import maintenance  # noqa: E402
        import recovery  # noqa: E402
    except ImportError as problem:  # the service travels with its matching release tree
        raise BackupRefused("The first backup needs its matching release tree "
                            "(deploy/native/recovery.py): " + str(problem)) from problem
    return installation, maintenance, recovery


def _normalized(path):
    return Path(os.path.normcase(os.path.normpath(str(path))))


def _refuse_destination(destination, protected, installation):
    """Destination shape, checked before anything is opened or written.

    New, absolute, private, outside the book and outside the operator storage the ticket
    names: the book data directory, the installation record outside storage, the settings
    profile, the network directory that carries the installation's certificate authority and
    its leaf keys (DEC-NET-010 keeps that recovery package separate), and the release tree.
    A link anywhere in the path is refused, and nothing is ever overwritten: `copy_staging`
    re-checks the same rules when it writes.
    """
    if not destination.is_absolute():
        raise BackupRefused("The first backup destination must be an absolute directory")
    if destination.is_symlink():
        raise BackupRefused("The first backup destination is a symlink")
    for parent in destination.parents:
        if parent.is_symlink():
            raise BackupRefused("The first backup destination path passes through a symlink")
    here = _normalized(destination)
    for path in protected:
        path = _normalized(path)
        if here == path or path in here.parents or here in path.parents:
            raise BackupRefused("Choose a destination outside the book storage, the installation "
                                "record, the settings, the network key storage and the release tree")
    if destination.exists():
        raise BackupRefused("The first backup destination must be a new directory; "
                            "nothing is overwritten: " + str(destination))
    if not destination.parent.is_dir():
        raise BackupRefused("Create the destination's parent directory first")
    try:
        exposed = installation.private_bits(destination.parent)
    except installation.InstallationError as problem:
        raise BackupRefused("The destination's parent permissions cannot be read: "
                            + str(problem)) from problem
    if exposed:
        raise BackupRefused("The first backup destination's parent is readable by group or other")


def _require_open_book(current, maintenance):
    """Re-inspection inside the locks: an open, recognized, exactly matched book."""
    if current["storage"] not in ("book", "book-legacy"):
        raise BackupRefused("There is no installed book to back up (storage: "
                            + current["storage"] + ")")
    if current["maintenance"] != maintenance.OPEN:
        raise BackupRefused("The first backup runs while the book is open; the book is "
                            + current["maintenance"] + ". Use server.py backup while a hold is recorded")
    if current["ledger"] != "match":
        raise BackupRefused("The installation record does not match this book ("
                            + current["ledger"] + ")")
    if not current["schema_compatible"]:
        raise BackupRefused("This release is not exactly compatible with the book's schema: "
                            + "; ".join(current["reasons"] or current["upgrade"]))


def _verify_snapshot(recovery, installation, destination, current):
    """Verify the finished snapshot from its own bytes, before any evidence is recorded.

    The copy's database is opened read-only and given the same integrity, foreign-key and
    migration check the recovery copy uses, and its applied core migration set must be the
    one the live book reports. `copy_staging` already hashed every member as it wrote and
    re-hashed the written bytes, so a short write was a refusal rather than a truncation.
    """
    # `copy_staging` writes the data root directly into the new directory: the database and
    # every document root sit at the top of it, and the manifest member names ("books/...")
    # describe that root, not a subdirectory.
    database = Path(destination) / recovery.DATABASE_FILE
    if database.is_symlink() or not database.is_file() or database.stat().st_size == 0:
        raise BackupRefused("The snapshot carries no book database")
    try:
        connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error as problem:
        raise BackupRefused("The snapshot's database cannot be opened for verification") from problem
    with closing(connection):
        try:
            recovery.check_database(connection)
            applied = sorted(name for name, in connection.execute(
                "SELECT name FROM django_migrations WHERE app='core'"))
        except recovery.RecoveryError as problem:
            raise BackupRefused("The snapshot did not verify: " + str(problem)) from problem
        except sqlite3.Error as problem:
            raise BackupRefused("The snapshot's database did not verify: " + str(problem)) from problem
    if not applied:
        raise BackupRefused("The snapshot's database carries no Books migrations")
    if applied[-1] != current["database_head"] or len(applied) != current["database_migrations"]:
        raise BackupRefused("The snapshot's migration set does not match the book it came from")
    # A read-only open of a WAL database can leave SQLite's transient companions beside it, the
    # same way writing the copy did before `copy_staging` settled them. Clear the known
    # companions after verifying, so what the operator keeps is the settled `db.sqlite3` plus its
    # documents — the settled shape a later hash check of this snapshot compares — and nothing
    # else. A link in their place is refused, never removed as if it were SQLite state.
    for name in sorted(installation.COMPANION_FILES):
        sidecar = Path(destination) / name
        if sidecar.is_symlink():
            raise BackupRefused("The snapshot carries a link where its database state belongs: "
                                + name)
        sidecar.unlink(missing_ok=True)
    return {"database_head": applied[-1], "database_migrations": len(applied)}


def _record_marker():
    """Record the durable first-backup evidence for the existing BookSetup, after the
    snapshot verified.

    Runs inside the launcher's trusted native Django setup, against the book this command
    snapshotted. It writes one `BookSetupStep` row and nothing else: no `BookSetup` field
    (stage, current_step, revision), no posting, no journal, no coverage change, no new
    model. A book with no guided-setup record gets no marker and no setup row is created.
    """
    from django.db import transaction
    from django.utils import timezone

    from .models import BookSetup, BookSetupStep
    from .onboarding import book

    with transaction.atomic():
        business = book()
        setup = BookSetup.objects.filter(business=business).first() if business else None
        if setup is None:
            return MARKER_ABSENT
        marker = BookSetupStep.objects.filter(setup=setup, key=STEP_KEY).first()
        stamp = timezone.now().isoformat(timespec="seconds")
        if marker is None:
            BookSetupStep.objects.create(setup=setup, key=STEP_KEY,
                                         status=BookSetupStep.STATUS_SAVED,
                                         data={"completed_at": stamp})
            outcome = MARKER_RECORDED
        elif marker.status == BookSetupStep.STATUS_SAVED:
            outcome = MARKER_ALREADY  # the original evidence stays exactly as it was written
        else:
            # The guide's Skip for now marker becomes the completed fact: one row, updated.
            marker.status = BookSetupStep.STATUS_SAVED
            marker.data = {"completed_at": stamp}
            marker.save()
            outcome = MARKER_AFTER_SKIP
        # Re-read inside the same transaction: the report only claims what is durable here,
        # and a marker that did not land rolls the whole recording back.
        saved = BookSetupStep.objects.filter(setup=setup, key=STEP_KEY,
                                             status=BookSetupStep.STATUS_SAVED).first()
        if saved is None:
            raise BackupRefused("The first backup marker was not recorded; nothing was saved")
        if outcome == MARKER_ALREADY and not (isinstance(saved.data, dict)
                                              and saved.data.get("completed_at")):
            # A saved marker this command cannot read is inconsistent state, not a receipt
            # to overwrite: the snapshot stands, and the evidence recording refuses.
            raise BackupRefused("The recorded first backup marker is unreadable; it was not rewritten")
    return outcome


def first_backup(state, profile_path, ledger_path, manifest_path, destination,
                 protected=(), timeout=LOCK_TIMEOUT):
    """Take the guided setup's first Books backup, then record its evidence.

    Returns the verified facts. Raises `BackupRefused` without writing a book record when the
    book is not open and matched, the locks are busy, the destination is unsafe, the copy
    fails or the snapshot does not verify. The maintenance transition and drain locks are
    held for the whole duration and released on every path.
    """
    installation, maintenance, recovery = _native_modules()
    state, destination = Path(state), Path(destination)
    _refuse_destination(destination, (state,) + tuple(protected), installation)
    transition = maintenance.transition_lock(timeout, state)
    if transition is None:
        raise BackupRefused("Another maintenance transition is in progress; the first backup refused")
    drain = None
    try:
        drain = maintenance.drain(timeout, state)
        if drain is None:
            raise BackupRefused("In-flight work is still draining; the first backup refused")
        try:
            profile = installation.load_profile(profile_path)
            manifest = installation.load_manifest(manifest_path)
        except installation.InstallationError as problem:
            raise BackupRefused("The installation cannot be read: " + str(problem)) from problem
        current = installation.preflight(state, profile, manifest, ledger_path)
        _require_open_book(current, maintenance)
        # `omit_lock_files` is this command's mode of the shared primitive: the three transient
        # maintenance lock anchors are the locks this process itself holds, so they are not book
        # records to copy, and on Windows even the holder cannot read a locked file's bytes. The
        # durable maintenance state and job records stay inside the snapshot.
        summary = recovery.copy_staging(state, destination, omit_lock_files=True)
        verified = _verify_snapshot(recovery, installation, destination, current)
        outcome = _record_marker()
    except recovery.RecoveryError as problem:
        raise BackupRefused("The snapshot refused: " + str(problem)) from problem
    except maintenance.MaintenanceError as problem:
        raise BackupRefused("The maintenance state is unreadable: " + str(problem)) from problem
    finally:
        if drain is not None:
            drain.release()
        transition.release()
    return {"verified": True, "members": summary["members"], "bytes": summary["bytes"],
            "snapshot": verified, "setup_marker": outcome,
            "recorded": outcome in (MARKER_RECORDED, MARKER_AFTER_SKIP)}
