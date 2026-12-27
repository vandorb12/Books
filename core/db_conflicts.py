"""Shared SQLite conflict classification for the M4 domain commands.

Used by `core.ledger_cutover` (M4-005 D1) and `core.ledger_corrections` (M4-004
D4). Both post through `core.posting` on SQLite, where `select_for_update()` is
ineffective (M0_TECHNICAL_PLAN.md), so a reviewed command recognises exactly two
genuine concurrency conditions:

* the database refused this write because another committed write made this
  transaction's read snapshot stale (SQLITE_BUSY / SQLITE_BUSY_SNAPSHOT, message
  "database is locked");
* the posting identity `(event_key, revision)` was already claimed by a
  competing command.

Everything else — a posted-record immutability trigger, a foreign key, some other
unique constraint, a missing table, an unexpected operational failure — is a
different kind of problem. It is raised unchanged so a real defect is never
dressed up as a race.
"""

# SQLite names the error precisely on the driver exception; when it is present
# that is the authority, not the message text. The match is deliberately narrow:
# a bare "snapshot" substring would also match the posting record's own
# immutability trigger message and its `fact_snapshot` column, which are
# unrelated failures and must not be relabelled as a race.
SERIALIZATION_ERROR_NAMES = frozenset(
    {
        "SQLITE_BUSY",
        "SQLITE_BUSY_SNAPSHOT",
        "SQLITE_BUSY_RECOVERY",
        "SQLITE_BUSY_TIMEOUT",
        "SQLITE_LOCKED",
        "SQLITE_LOCKED_SHAREDCACHE",
        "SQLITE_PROTOCOL",
    }
)

SERIALIZATION_MARKERS = ("database is locked", "database table is locked")

# The only uniqueness treated as a concurrency collision: one posting record per
# event revision. Every other integrity failure is reported as what it is.
REVISION_IDENTITY_COLUMNS = ("ledger_posting_record.event_key", "ledger_posting_record.revision")


def error_chain(exc):
    """The exception and everything it was raised from, without looping."""
    chain, seen, current = [], set(), exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        current = getattr(current, "__cause__", None) or getattr(current, "__context__", None)
    return chain


def error_chain_text(exc):
    return " ".join(str(part) for part in error_chain(exc)).lower()


def is_serialization_conflict(exc):
    """True only when the database itself refused this write because another
    committed write made this transaction's read snapshot stale."""
    for part in error_chain(exc):
        name = getattr(part, "sqlite_errorname", None)
        if name is not None:
            return str(name) in SERIALIZATION_ERROR_NAMES
    text = error_chain_text(exc)
    return any(marker in text for marker in SERIALIZATION_MARKERS)


def is_revision_identity_collision(exc):
    """True only when the refused write is the (event_key, revision) uniqueness
    that guards one posting record per event revision."""
    text = error_chain_text(exc)
    return "unique" in text and all(column in text for column in REVISION_IDENTITY_COLUMNS)


def retry_conflicts(operation):
    """Retry only fresh idempotent operations after SQLite lock conflicts."""
    from time import sleep
    from django.db import OperationalError

    for attempt in range(4):
        try:
            return operation()
        except OperationalError as exc:
            if attempt == 3 or not is_serialization_conflict(exc):
                raise
            sleep(.05 * (2 ** attempt))
