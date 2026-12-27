"""M4-002 atomic, repeatable posting service.

Controlling documents: M4_002_TICKET.md, M0_POSTING_RULES.md invariants 1-4,
M0_ACCOUNTING_CONTRACT.md (Two scopes, Corrections), M3_M4_HANDOFF.md,
V1_PORTABILITY.md (stable IDs, exact splits, source links, recorded times).

This is the single validated posting boundary. It is the only place that
creates posted journal entries for a business event. It performs no posting on
reads, imports, startup or page load; every posting is an explicit command with
a stable event/revision identity and confirmed source facts.

Guarantees implemented here:
- Validation before any write: unresolved facts, unsupported currency, invalid
  or non-posting accounts, malformed lines and unequal debit/credit totals are
  rejected with no residue.
- Every line is a positive integer-cent amount on exactly one side; the entry
  balances exactly and carries meaningful nonzero movement.
- A confirmed personal-only event may be explicitly classified as requiring no
  business posting; that produces a no-post decision, never an empty journal,
  and is distinct from a failed or unresolved event.
- Header, all lines, posting linkage and the caller's related domain transition
  commit or roll back together in one SQLite transaction.
- Event/revision uniqueness is enforced by the database (a unique constraint on
  PostingRecord), not only a pre-insert query. An identical repeat returns the
  original entry; the same identity with changed posting facts is a conflict
  that needs a linked correction. A retry reuses the same identity; the service
  never mints a fresh one.
- Additional evidence may be linked to an existing event without creating a
  journal; duplicate-evidence matching is separate from command idempotency.
"""
from dataclasses import dataclass, field
from datetime import date

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from .models import (
    CURRENCY_CHOICES,
    JOURNAL_DIRECTION_CREDIT,
    JOURNAL_DIRECTION_DEBIT,
    JOURNAL_DIRECTION_CHOICES,
    JOURNAL_ENTRY_NORMAL,
    JOURNAL_ENTRY_TYPE_CHOICES,
    JOURNAL_STATUS_POSTED,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    LEDGER_NON_POSTING_ROLES,
    POSTING_STATUS_NO_POST,
    POSTING_STATUS_POSTED,
    PostingRecord,
)

SUPPORTED_CURRENCIES = {code for code, _label in CURRENCY_CHOICES}
VALID_ENTRY_TYPES = {code for code, _label in JOURNAL_ENTRY_TYPE_CHOICES}
VALID_DIRECTIONS = {code for code, _label in JOURNAL_DIRECTION_CHOICES}


class PostingError(ValidationError):
    """Base class for posting-boundary failures."""


class PostingValidationError(PostingError):
    """The command is malformed: bad identity, currency, accounts or lines."""


class PostingUnresolved(PostingValidationError):
    """A required fact is unresolved (unconfirmed event or unresolved account)."""


class PostingImbalanceError(PostingValidationError):
    """Debits and credits are not exactly equal, or the movement is zero."""


class PostingConflict(PostingError):
    """The same event/revision identity was reused with changed posting facts.
    This requires a linked correction, not a repost or a fresh identity."""


class PostingNotFound(PostingError):
    """No posting record exists for the requested event/revision identity."""


@dataclass(frozen=True)
class PostingLine:
    """One validated journal line request: a positive amount on one side."""

    account_id: int
    direction: str
    amount_cents: int
    currency: str
    memo: str = ""


@dataclass(frozen=True)
class PostingResult:
    """Outcome of one posting command."""

    event_key: str
    revision: int
    status: str
    entry_id: int | None
    posting_record_id: int
    created: bool


def _canonical_snapshot(currency, economic_date, entry_type, lines):
    """Canonical posting-fact comparison. It deliberately excludes actor,
    reason and source references: those are audit metadata and evidence, not
    posting facts. Linking additional evidence to an event is not a fact change
    and must not create a second journal."""
    return {
        "currency": currency,
        "economic_date": economic_date.isoformat(),
        "entry_type": entry_type,
        "lines": sorted(
            [
                line.account_id,
                line.direction,
                line.amount_cents,
                line.currency,
                line.memo,
            ]
            for line in lines
        ),
    }


def _validate_identity(event_key, revision, actor, reason, entry_type, currency):
    if not isinstance(event_key, str) or not event_key.strip():
        raise PostingValidationError("event_key must be a non-empty stable string.")
    if len(event_key) > 120:
        raise PostingValidationError("event_key is too long (max 120 characters).")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise PostingValidationError("revision must be a positive integer.")
    if currency not in SUPPORTED_CURRENCIES:
        raise PostingValidationError(f"Unsupported currency {currency!r}.")
    if entry_type not in VALID_ENTRY_TYPES:
        raise PostingValidationError(f"Unknown journal entry type {entry_type!r}.")
    if not isinstance(actor, str) or not actor.strip():
        raise PostingValidationError("actor must be a non-empty string.")
    if not isinstance(reason, str) or not reason.strip():
        raise PostingValidationError("reason must be a non-empty string.")


def _validate_lines(lines, currency, using):
    if not lines:
        raise PostingValidationError(
            "A posting command needs at least one line; a no-post decision is "
            "requested explicitly, not with an empty journal."
        )
    validated = []
    debit_total = 0
    credit_total = 0
    for index, raw in enumerate(lines):
        if isinstance(raw, PostingLine):
            account_id = raw.account_id
            direction = raw.direction
            amount_cents = raw.amount_cents
            line_currency = raw.currency or currency
            memo = raw.memo
        elif isinstance(raw, dict):
            account_id = raw.get("account_id")
            direction = raw.get("direction")
            amount_cents = raw.get("amount_cents")
            line_currency = raw.get("currency") or currency
            memo = raw.get("memo") or ""
        else:
            raise PostingValidationError(f"Line {index} is not a valid line request.")

        if account_id is None:
            raise PostingUnresolved(
                f"Line {index} has an unresolved destination account."
            )
        if isinstance(account_id, bool) or not isinstance(account_id, int):
            raise PostingValidationError(f"Line {index} account_id must be an integer.")
        if direction not in VALID_DIRECTIONS:
            raise PostingValidationError(
                f"Line {index} direction must be exactly one of debit or credit."
            )
        if isinstance(amount_cents, bool) or not isinstance(amount_cents, int):
            raise PostingValidationError(
                f"Line {index} amount must be an integer number of cents "
                f"(never a float)."
            )
        if amount_cents <= 0:
            raise PostingValidationError(
                f"Line {index} amount must be a positive number of cents."
            )
        if line_currency != currency:
            raise PostingValidationError(
                f"Line {index} currency {line_currency!r} does not match the "
                f"entry currency {currency!r}; mixed-currency entries are not "
                f"posted."
            )
        if not isinstance(memo, str):
            raise PostingValidationError(f"Line {index} memo must be a string.")

        try:
            account = LedgerAccount.objects.using(using).get(pk=account_id)
        except LedgerAccount.DoesNotExist:
            raise PostingValidationError(
                f"Line {index} references unknown ledger account {account_id}."
            )
        if not account.is_active:
            raise PostingValidationError(
                f"Line {index} targets deactivated account {account.code}; "
                f"reactivate it or post to a valid account."
            )
        if not account.posting_allowed or account.role in LEDGER_NON_POSTING_ROLES:
            raise PostingValidationError(
                f"Line {index} targets account {account.code}, which is not a "
                f"posting account (operational views are not posted)."
            )
        if account.currency != currency:
            raise PostingValidationError(
                f"Line {index} currency {currency!r} does not match account "
                f"{account.code} currency {account.currency!r}."
            )
        validated.append(
            PostingLine(account_id, direction, amount_cents, currency, memo)
        )
        if direction == JOURNAL_DIRECTION_DEBIT:
            debit_total += amount_cents
        else:
            credit_total += amount_cents

    if debit_total == 0 and credit_total == 0:
        raise PostingImbalanceError("A posting must carry meaningful nonzero movement.")
    if debit_total != credit_total:
        raise PostingImbalanceError(
            f"Entry does not balance: debits {debit_total} != credits {credit_total}."
        )
    return validated


def _normalize_source_refs(source_refs):
    if source_refs is None:
        return []
    if not isinstance(source_refs, list):
        raise PostingValidationError("source_refs must be a list of evidence dicts.")
    for ref in source_refs:
        if not isinstance(ref, dict) or not ref.get("kind") or not ref.get("ref"):
            raise PostingValidationError(
                "Each source reference needs a 'kind' and a 'ref'."
            )
    return list(source_refs)


def _lookup_existing(event_key, revision, using):
    return (
        PostingRecord.objects.using(using)
        .filter(event_key=event_key, revision=revision)
        .first()
    )


def _resolve_race(event_key, revision, snapshot, using):
    """After a database uniqueness collision, decide whether the competing
    committed request was an identical repeat (return the original result) or a
    changed-facts conflict. The database constraint, not a pre-check, is what
    made the collision observable."""
    existing = _lookup_existing(event_key, revision, using)
    if existing is None:
        raise PostingError(
            "A posting uniqueness collision occurred but no committed record "
            "is visible; retry the command."
        )
    if existing.fact_snapshot == snapshot:
        return PostingResult(
            event_key=existing.event_key,
            revision=existing.revision,
            status=existing.status,
            entry_id=existing.entry_id,
            posting_record_id=existing.pk,
            created=False,
        )
    raise PostingConflict(
        f"Event {event_key} revision {revision} already posted with different "
        f"facts. Post a linked correction instead of reusing this identity."
    )


def post_event(
    *,
    event_key,
    revision=1,
    currency,
    economic_date,
    actor,
    reason,
    lines,
    source_refs=None,
    entry_type=JOURNAL_ENTRY_NORMAL,
    confirmed=True,
    no_business_posting=False,
    reverses_id=None,
    replaces_id=None,
    domain_action=None,
    using="default",
):
    """Post one validated business event, or record an explicit no-post
    decision, atomically and idempotently.

    ``domain_action`` is the caller's related committed domain transition. It
    runs inside the same transaction after the journal and posting linkage are
    written; if it raises, the whole posting rolls back and nothing survives.
    It receives the created JournalEntry (or None for a no-post decision).

    Returns a PostingResult. An identical repeat of an already-committed command
    returns the original entry unchanged (created=False). The same identity with
    changed posting facts raises PostingConflict. Malformed or unresolved input
    raises a PostingValidationError subclass with no residue.
    """
    _validate_identity(event_key, revision, actor, reason, entry_type, currency)
    if not isinstance(economic_date, date):
        raise PostingValidationError("economic_date must be a date.")
    refs = _normalize_source_refs(source_refs)

    if no_business_posting:
        if not confirmed:
            raise PostingUnresolved(
                "A no-post decision requires an explicitly confirmed event."
            )
        if lines:
            raise PostingValidationError(
                "A no-post decision cannot carry journal lines; post the lines "
                "instead or classify the event as no-post without them."
            )
        snapshot = _canonical_snapshot(currency, economic_date, entry_type, [])
        existing = _lookup_existing(event_key, revision, using)
        if existing is not None:
            if existing.fact_snapshot == snapshot:
                return PostingResult(
                    event_key=existing.event_key,
                    revision=existing.revision,
                    status=existing.status,
                    entry_id=existing.entry_id,
                    posting_record_id=existing.pk,
                    created=False,
                )
            raise PostingConflict(
                f"Event {event_key} revision {revision} already has a different "
                f"posting decision."
            )
        try:
            with transaction.atomic(using=using):
                record = PostingRecord.objects.using(using).create(
                    event_key=event_key,
                    revision=revision,
                    status=POSTING_STATUS_NO_POST,
                    fact_snapshot=snapshot,
                    entry=None,
                    evidence_refs=refs,
                )
                if domain_action is not None:
                    domain_action(None)
        except IntegrityError:
            return _resolve_race(event_key, revision, snapshot, using)
        return PostingResult(
            event_key=event_key,
            revision=revision,
            status=POSTING_STATUS_NO_POST,
            entry_id=None,
            posting_record_id=record.pk,
            created=True,
        )

    if not confirmed:
        raise PostingUnresolved(
            f"Event {event_key} is not confirmed; unresolved facts stay in "
            f"Needs Review and cannot be posted."
        )
    validated_lines = _validate_lines(lines, currency, using)
    snapshot = _canonical_snapshot(currency, economic_date, entry_type, validated_lines)

    existing = _lookup_existing(event_key, revision, using)
    if existing is not None:
        if existing.fact_snapshot == snapshot:
            return PostingResult(
                event_key=existing.event_key,
                revision=existing.revision,
                status=existing.status,
                entry_id=existing.entry_id,
                posting_record_id=existing.pk,
                created=False,
            )
        raise PostingConflict(
            f"Event {event_key} revision {revision} already posted with "
            f"different facts. Post a linked correction instead of reusing this "
            f"identity with changed amounts, accounts, currency or date."
        )

    try:
        with transaction.atomic(using=using):
            entry = JournalEntry.objects.using(using).create(
                entry_type=entry_type,
                status=JOURNAL_STATUS_POSTED,
                economic_date=economic_date,
                actor=actor,
                reason=reason,
                currency=currency,
                event_key=event_key,
                source_refs=refs,
                reverses_id=reverses_id,
                replaces_id=replaces_id,
            )
            for line in validated_lines:
                line_obj = JournalLine(
                    entry=entry,
                    account_id=line.account_id,
                    direction=line.direction,
                    amount_cents=line.amount_cents,
                    currency=line.currency,
                    memo=line.memo,
                )
                # Assembly boundary: the entry is unsealed (sealed_at null) until
                # every line is written, so the initial atomic line creation is
                # permitted. After the last line the entry is sealed, which
                # makes its lines immutable for the rest of the transaction.
                line_obj.save(using=using)
            entry.seal(using=using)
            record = PostingRecord.objects.using(using).create(
                event_key=event_key,
                revision=revision,
                status=POSTING_STATUS_POSTED,
                fact_snapshot=snapshot,
                entry=entry,
                evidence_refs=refs,
            )
            if domain_action is not None:
                # Caller's domain transition joins this transaction. If it
                # raises, the header, every line and the posting linkage all
                # roll back together.
                domain_action(entry)
    except IntegrityError:
        return _resolve_race(event_key, revision, snapshot, using)

    return PostingResult(
        event_key=event_key,
        revision=revision,
        status=POSTING_STATUS_POSTED,
        entry_id=entry.pk,
        posting_record_id=record.pk,
        created=True,
    )


def link_evidence(event_key, revision, source_ref, using="default"):
    """Attach additional evidence to an already-posted event. Different source
    IDs can describe the same event; matching evidence never creates a journal
    and never edits the immutable posted entry. Returns the PostingResult of
    the existing posting."""
    if not isinstance(source_ref, dict) or not source_ref.get("kind") or not source_ref.get("ref"):
        raise PostingValidationError(
            "Evidence reference needs a 'kind' and a 'ref'."
        )
    record = _lookup_existing(event_key, revision, using)
    if record is None:
        raise PostingNotFound(
            f"No posting record for event {event_key} revision {revision}."
        )
    record.attach_evidence(source_ref)
    return PostingResult(
        event_key=record.event_key,
        revision=record.revision,
        status=record.status,
        entry_id=record.entry_id,
        posting_record_id=record.pk,
        created=False,
    )
