"""M4-005 opening positions, reviewed backfill bridges and journal inspection.

Controlling documents: M4_005_TICKET.md, M0_CUTOVER_CONTRACT.md (Registers/
checkpoints/backfill, Coverage), M0_ACCOUNTING_CONTRACT.md (report contracts),
V1_PORTABILITY.md (stable IDs, source links, recorded times, correction history).

Guided reviewed commands only: opening positions, a reviewed backfill batch with
an explicit opening bridge, a backfill correction that also corrects its bridge,
and an explicit reanchor. There is no unrestricted manual journal editor (OPEN
M4-UI-001); every posting goes through core.posting. A verified zero business
balance is a legitimate checkpoint: it stays an explicit no-post decision, and
backfill, correction and reanchor read the checkpoint facts preserved on the
opening event lineage (the canonical fact snapshot plus the
``opening_checkpoint`` evidence reference), so a zero checkpoint can be bridged,
reanchored to a real balance, or re-verified as zero without inventing
zero-amount journal lines. Personal-account openings
and personal-only rows never create a business asset/liability. Opening and
bridge entries are balance-only: they touch asset/liability/Opening Equity and
are excluded from income/expense classification. That identity is inherited
along the whole correction chain (``balance_only_lineage`` /
``balance_only_identity``), so a corrected opening/bridge and its reversal stay
balance-only, and the current verified anchor is resolved through the stable
opening event lineage rather than the entry type (``current_opening_anchors``).
Registers/checkpoints belong to
M6; the opening/bridge journal entries and their source references preserve the
checkpoint identity M6 must reuse, so no separate anchor model is created here.
"""
import hashlib
import json
from dataclasses import dataclass, field
from datetime import date

from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Max, Q

from . import db_conflicts, ledger, ledger_corrections as corrections, posting
from .models import (
    ACCOUNT_TYPE_CREDIT_CARD,
    CURRENCY_USD,
    FinancialAccount,
    JOURNAL_ENTRY_BRIDGE,
    JOURNAL_ENTRY_CORRECTION,
    JOURNAL_ENTRY_NORMAL,
    JOURNAL_ENTRY_OPENING,
    JOURNAL_ENTRY_REVERSAL,
    JOURNAL_DIRECTION_CREDIT,
    JOURNAL_DIRECTION_DEBIT,
    JOURNAL_STATUS_POSTED,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    LEDGER_CATEGORY_EXPENSE,
    LEDGER_CATEGORY_INCOME,
    LEDGER_ROLE_ASSET_CASH,
    LEDGER_ROLE_LIABILITY_CARD,
    OWNERSHIP_BUSINESS,
    PostingRecord,
    RECONCILIATION_LOCKED,
)

OPENING_EQUITY_CODE = "3000"
BRIDGE_LINK_KIND = "bridge_of"


class CutoverError(ValidationError):
    """A cutover command is invalid for the current anchors/backfill state."""


class CutoverNotFound(CutoverError):
    """No opening or backfill record exists for the requested identity."""


class CutoverBlocked(CutoverError):
    """The command is refused (a locked period, or a personal account asked to
    create a business balance). Nothing is posted."""


class CutoverConflict(CutoverBlocked):
    """The checkpoint this command was previewed against is no longer the one that
    stands, or two reviewed cutover commands competed for the same checkpoint
    revision. The committed checkpoint is unchanged and nothing is posted: the
    owner re-previews against the current checkpoint instead of retrying blind."""


# SQLite rejects a write whose read snapshot is already stale instead of silently
# overwriting: it answers SQLITE_BUSY_SNAPSHOT (message "database is locked") once
# another writer has committed under WAL. Those are the serialization failures this
# domain layer reports as a reviewed conflict, together with the (event_key,
# revision) posting identity a competing command may already have claimed. The
# classification is shared with core.ledger_corrections (M4-004 D4) through
# core.db_conflicts so both reviewed commands recognise exactly the same two
# conditions and nothing else; the names are kept here because the command's
# conflict translation below reads them.
_SERIALIZATION_ERROR_NAMES = db_conflicts.SERIALIZATION_ERROR_NAMES
_SERIALIZATION_MARKERS = db_conflicts.SERIALIZATION_MARKERS
_REVISION_COLLISION_COLUMNS = db_conflicts.REVISION_IDENTITY_COLUMNS
_error_chain = db_conflicts.error_chain
_error_chain_text = db_conflicts.error_chain_text
_is_serialization_conflict = db_conflicts.is_serialization_conflict
_is_revision_identity_collision = db_conflicts.is_revision_identity_collision


@dataclass(frozen=True)
class OpeningResult:
    event_key: str
    revision: int
    entry_id: int | None
    posting_record_id: int
    created: bool
    balance_only: bool
    account_code: str | None


@dataclass(frozen=True)
class BackfillEventResult:
    event_key: str
    revision: int
    entry_id: int
    bridge_event_key: str | None
    bridge_entry_id: int | None


@dataclass(frozen=True)
class BackfillBatchResult:
    batch_key: str
    anchor_date: date
    events: list
    created: bool


@dataclass(frozen=True)
class ReanchorResult:
    """Outcome of one reviewed reanchor, at the current confirmed checkpoint.

    ``entry_id`` and ``has_journal`` are ``None``/False for a verified zero
    balance, which is preserved as a no-post checkpoint decision rather than a
    journal with invented zero-amount lines.
    """

    event_key: str
    revision: int
    entry_id: int | None
    posting_record_id: int
    created: bool
    anchor_date: date
    closing_balance_cents: int
    has_journal: bool


def _opening_equity(using="default"):
    ledger.ensure_chart()
    return LedgerAccount.objects.using(using).get(code=OPENING_EQUITY_CODE)


def _ledger_for_fa(fa, using="default"):
    """Command-side ledger lookup: a reviewed command explicitly sets the chart
    up before it posts (the accepted M4-005 behavior). Read paths must use
    ``_linked_ledger_account`` instead (M4-005 extended review U5): opening a
    GET page must never create chart rows."""
    ledger.ensure_chart()
    return LedgerAccount.objects.using(using).filter(source_account=fa).first()


def _linked_ledger_account(fa, using="default"):
    """The ledger account a tracked account is already linked to, or ``None``.

    The read-only counterpart of ``_ledger_for_fa``: it never ensures (creates)
    chart rows, so the journal reads (``inspect_journal``), the trial-balance
    diagnostic and the checkpoint reads cannot write. A read that finds no
    linked account reports exactly that fact instead of inventing one.
    """
    return LedgerAccount.objects.using(using).filter(source_account=fa).first()


def _source_identity(account, *, using="default"):
    """The effect-determining account facts a previewed command is bound to.

    ``account`` is read from the database here, never from a caller's cached
    ORM object: ownership, account type, currency and the existing ledger
    link (id/code/role) are exactly the facts that decide whether a checkpoint
    posts a business entry or a no-post decision and which ledger account any
    entry touches. Editable labels are deliberately absent (M4_ROADMAP.md:
    stable roles, editable labels)."""
    fresh = FinancialAccount.objects.using(using).get(pk=account.pk)
    linked = _linked_ledger_account(fresh, using)
    return {
        "account_id": fresh.pk,
        "account_ownership": fresh.ownership,
        "account_type": fresh.account_type,
        "account_currency": fresh.currency,
        "ledger_account": (
            None
            if linked is None
            else {"id": linked.pk, "code": linked.code, "role": linked.role}
        ),
    }


def _require_previewed_source(*, expected_source_identity, account, using, command):
    """C0 execution-freshness guard, shared by both guided commands.

    A guided confirmation passes ``expected_source_identity`` — the identity the
    server-signed preview was produced against. Inside the command's own write
    transaction the account row and its ledger link are read *fresh* and
    compared: if the account became personal/business, changed type or currency,
    or its ledger link/role identity moved after the preview, the confirmation
    is refused with ``CutoverConflict`` before any chart row, entry, posting,
    evidence or period impact exists, and the owner must preview again against
    the current state. A direct service caller passing ``None`` keeps the
    accepted behavior unchanged. Returns the freshly read account so the rest
    of the command never trusts a stale ORM object."""
    if expected_source_identity is None:
        return None
    if not isinstance(expected_source_identity, dict):
        raise CutoverError(
            "expected_source_identity must be the previewed source identity, or None."
        )
    try:
        fresh = FinancialAccount.objects.using(using).get(pk=account.pk)
    except FinancialAccount.DoesNotExist:
        raise CutoverNotFound(
            f"The tracked account {account.pk} no longer exists, so this {command} "
            "cannot be confirmed against what was previewed. Nothing was recorded."
        )
    actual = _source_identity(fresh, using=using)
    if actual != expected_source_identity:
        linked = actual["ledger_account"]
        raise CutoverConflict(
            f"The account facts behind this {command} changed after the preview: "
            f"account {fresh.pk} is now {fresh.ownership} {fresh.account_type} "
            f"({fresh.currency}) linked to "
            + (
                "no ledger account"
                if linked is None
                else f"ledger account {linked['code']} (role {linked['role']})"
            )
            + ", not what this confirmation was previewed against. Nothing was "
            "posted; preview again against the current account state."
        )
    return fresh


def _opening_event_key(fa):
    return f"opening::{fa.pk}"


def _bridge_event_key(item_event_key):
    return f"{item_event_key}::bridge"


def _opening_lines(ledger_account, opening_equity, amount_cents):
    """Sign convention: an asset opening debits the asset and credits Opening
    Equity; a liability (card) opening credits the liability and debits Opening
    Equity."""
    if ledger_account.role == LEDGER_ROLE_LIABILITY_CARD:
        return [
            {"account_id": ledger_account.pk, "direction": JOURNAL_DIRECTION_CREDIT, "amount_cents": amount_cents, "memo": "opening balance"},
            {"account_id": opening_equity.pk, "direction": JOURNAL_DIRECTION_DEBIT, "amount_cents": amount_cents, "memo": "opening equity"},
        ]
    return [
        {"account_id": ledger_account.pk, "direction": JOURNAL_DIRECTION_DEBIT, "amount_cents": amount_cents, "memo": "opening balance"},
        {"account_id": opening_equity.pk, "direction": JOURNAL_DIRECTION_CREDIT, "amount_cents": amount_cents, "memo": "opening equity"},
    ]


def _opening_period_scope(account, economic_date, using):
    """The statement reconciliations a first opening checkpoint can affect.

    Reuses the accepted M4-004 seam (``corrections._overlapping_reconciliations``)
    rather than a second cutover-specific policy. The affected range of a first
    checkpoint is the tracked account it verifies on its closing date, so the
    scope is computed from the tracked account's own primary key: no ledger chart
    row, journal entry or posting needs to exist first. A refused fresh-book
    action therefore never mutated the chart or a reconciliation before guarding
    it. Read-only: nothing here changes a reconciliation.
    """
    return corrections._overlapping_reconciliations(
        [account.pk], economic_date, economic_date, using
    )


def _record_opening_period_impact(
    event_key, result, ledger_account, economic_date, reviewer, source_ref,
    reconciliations, using,
):
    """Record the accepted period impact and Needs Recheck marks for a newly
    created opening checkpoint, inside the command's own write transaction.

    The account/date range is the full handle M6/M7 must consume: every ledger
    account the opening entry actually touches (the tracked account and Opening
    Equity), or the tracked account alone for a verified zero business decision
    that posted no lines. Reconciled periods covering that range move to Needs
    Recheck with their original review retained; a formally locked period could
    not have got this far. One impact per command, through the same append-only
    record the correction service writes.
    """
    entry = None
    if result.entry_id is not None:
        entry = JournalEntry.objects.using(using).filter(pk=result.entry_id).first()
    codes, _real_account_ids, date_from, date_to, _overlapping = _period_scope(
        ledger_account, [entry], [economic_date], using
    )
    corrections._record_impact(
        event_key, result.revision, "opening_checkpoint", reviewer,
        f"opening statement checkpoint ({source_ref['kind']}:{source_ref['ref']})",
        codes, date_from, date_to, using,
    )
    corrections._mark_recheck(reconciliations, using)


def record_opening_position(
    *,
    account,
    closing_balance_cents,
    economic_date,
    source_ref,
    reviewer,
    event_key=None,
    currency=CURRENCY_USD,
    expected_source_identity=None,
    using="default",
):
    """Record a reviewed opening statement checkpoint for one tracked account.

    A business account posts a balance-only opening entry against Opening Equity
    (asset debit, card liability credit). A personal account, or a zero opening
    balance, records an explicit no-post decision that preserves the checkpoint
    identity without creating a business asset/liability. A verified zero
    business balance is a legitimate checkpoint: backfill and reanchor accept it
    through the preserved checkpoint metadata, never by requiring a journal. The
    opening entry (or decision) and its source reference are the checkpoint
    identity M6 must reuse.

    A first checkpoint is period-safe in the same accepted sense as a correction
    (M4_004_TICKET.md): a fresh business opening that would change a formally
    locked statement range is refused before anything is posted, reconciled
    ranges it affects become Needs Recheck with their prior review retained and
    a PeriodImpact is recorded, and an already-posted checkpoint stays an exact
    idempotent no-op even if the range was locked afterwards. A personal account
    records a register checkpoint only: it creates no business balance and no
    business period impact.

    A guided confirmation passes ``expected_source_identity`` (the identity its
    signed preview carried). It is enforced inside this transaction by
    ``_require_previewed_source``: the account row and its ledger link are read
    fresh, before any chart row or posting exists, and an account whose
    ownership, type, currency or ledger identity changed after the preview is
    refused with ``CutoverConflict`` and zero residue. Direct service callers
    that pass no identity keep the accepted behavior.

    Database contention (C0-F1): when a competing write makes this transaction's
    read snapshot stale or claims the opening revision first, exactly the two
    recognised SQLite conditions (``core.db_conflicts``, the same classification
    ``reanchor`` uses) are translated after the rollback into ``CutoverConflict``
    with a fresh-preview instruction; an identical checkpoint that the competing
    writer committed is reported idempotently instead. Any unrelated operational
    or integrity failure is raised unchanged — a real defect is never dressed up
    as a race.
    """
    if isinstance(closing_balance_cents, bool) or not isinstance(closing_balance_cents, int) or closing_balance_cents < 0:
        raise CutoverError("closing_balance_cents must be a non-negative integer number of cents.")
    if not isinstance(economic_date, date):
        raise CutoverError("economic_date must be a date.")
    if not isinstance(source_ref, dict) or not source_ref.get("kind") or not source_ref.get("ref"):
        raise CutoverError("An opening checkpoint needs a source_ref with a 'kind' and a 'ref'.")
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise CutoverError("An opening checkpoint needs a reviewer.")

    event_key = event_key or _opening_event_key(account)
    checkpoint_ref = {
        "kind": "opening_checkpoint",
        "ref": source_ref["ref"],
        "account_id": account.pk,
        "closing_balance_cents": closing_balance_cents,
        "closing_date": economic_date.isoformat(),
        "reviewer": reviewer,
    }

    # D3 order is deliberate. An already-posted first checkpoint is decided by the
    # posting layer's own fact comparison and deliberately skips the period guard:
    # an exact retry stays a no-op even after the range was formally locked, and
    # records no impact or evidence. A fresh business checkpoint is guarded from
    # the tracked account itself, before any chart row or posting exists, so a
    # refusal leaves no residue on a fresh book. A personal or unmapped account is
    # a register anchor only: no guard and no business period impact.
    try:
        with transaction.atomic(using=using):
            # C0 execution-freshness guard: the account facts that determine the
            # effect are re-read here, inside this transaction and before
            # ensure_chart, so a post-preview change to ownership, type, currency
            # or the ledger link refuses with nothing written. The fresh row is
            # used for the rest of the command; the caller's object is not trusted.
            fresh_account = _require_previewed_source(
                expected_source_identity=expected_source_identity,
                account=account, using=using, command="opening checkpoint",
            )
            if fresh_account is not None:
                account = fresh_account
            already_posted = (
                PostingRecord.objects.using(using).filter(event_key=event_key, revision=1).exists()
            )
            business_checkpoint = account.ownership == OWNERSHIP_BUSINESS
            reconciliations = []
            if business_checkpoint and not already_posted:
                reconciliations = _opening_period_scope(account, economic_date, using)
                _refuse_locked_periods(reconciliations, "opening checkpoint")
            ledger.ensure_chart()
            ledger_account = _ledger_for_fa(account, using)
            posts_balance = (
                business_checkpoint and ledger_account is not None and closing_balance_cents > 0
            )
            if not posts_balance:
                # Personal account or verified zero balance: no business entry.
                result = posting.post_event(
                    event_key=event_key,
                    revision=1,
                    currency=currency,
                    economic_date=economic_date,
                    actor=reviewer,
                    reason="opening statement checkpoint (no business balance)",
                    lines=[],
                    source_refs=[checkpoint_ref],
                    entry_type=JOURNAL_ENTRY_OPENING,
                    confirmed=True,
                    no_business_posting=True,
                    using=using,
                )
                account_code = None
            else:
                opening_equity = _opening_equity(using)
                result = posting.post_event(
                    event_key=event_key,
                    revision=1,
                    currency=currency,
                    economic_date=economic_date,
                    actor=reviewer,
                    reason="opening statement checkpoint",
                    lines=_opening_lines(ledger_account, opening_equity, closing_balance_cents),
                    source_refs=[checkpoint_ref],
                    entry_type=JOURNAL_ENTRY_OPENING,
                    confirmed=True,
                    using=using,
                )
                account_code = ledger_account.code
            if result.created and business_checkpoint and ledger_account is not None:
                _record_opening_period_impact(
                    event_key, result, ledger_account, economic_date, reviewer,
                    source_ref, reconciliations, using,
                )
    except IntegrityError as exc:
        if not _is_revision_identity_collision(exc):
            # An unrelated integrity failure — an immutability trigger, a foreign
            # key, some other unique constraint — is not a concurrency conflict
            # (core.db_conflicts; the same rule reanchor follows).
            raise
        replayed = _replayed_opening(event_key, account, checkpoint_ref, using)
        if replayed is not None:
            # The opening revision this command wanted already stands with exactly
            # these reviewed facts: the honest answer is that checkpoint, not a
            # conflict (C0-F1, mirroring the accepted reanchor replay).
            return replayed
        raise CutoverConflict(
            f"Another reviewed cutover command claimed {event_key} at the opening "
            f"revision with different facts. Only one opening checkpoint was "
            f"recorded; preview again against the current checkpoint. Nothing else was posted."
        ) from exc
    except OperationalError as exc:
        if not _is_serialization_conflict(exc):
            raise
        replayed = _replayed_opening(event_key, account, checkpoint_ref, using)
        if replayed is not None:
            return replayed
        raise CutoverConflict(
            f"A competing reviewed change committed against {account.name}'s opening "
            f"checkpoint while this command was running. The database refused this "
            f"stale write, so nothing was posted; preview again against the current "
            f"account state."
        ) from exc
    return OpeningResult(
        event_key=event_key, revision=result.revision, entry_id=result.entry_id,
        posting_record_id=result.posting_record_id, created=result.created,
        balance_only=True, account_code=account_code,
    )


def _bridge_lines(ledger_account, opening_equity, net_movement):
    """net_movement is the anchor account's debit-minus-credit from the backfilled
    event. The bridge mirrors it against Opening Equity so the verified anchor
    balance is unchanged while the historical event still appears once."""
    if net_movement > 0:
        return [
            {"account_id": ledger_account.pk, "direction": JOURNAL_DIRECTION_CREDIT, "amount_cents": net_movement, "memo": "opening bridge"},
            {"account_id": opening_equity.pk, "direction": JOURNAL_DIRECTION_DEBIT, "amount_cents": net_movement, "memo": "opening bridge"},
        ]
    magnitude = -net_movement
    return [
        {"account_id": ledger_account.pk, "direction": JOURNAL_DIRECTION_DEBIT, "amount_cents": magnitude, "memo": "opening bridge"},
        {"account_id": opening_equity.pk, "direction": JOURNAL_DIRECTION_CREDIT, "amount_cents": magnitude, "memo": "opening bridge"},
    ]


def _anchor_net(ledger_account, lines):
    net = 0
    for raw in lines:
        if raw.get("account_id") != ledger_account.pk:
            continue
        amount = raw["amount_cents"]
        net += amount if raw["direction"] == JOURNAL_DIRECTION_DEBIT else -amount
    return net


def _checkpoint_evidence(record, entry):
    """Evidence preserved by one opening-lineage revision: the entry's own
    recorded sources first, then the posting evidence lineage."""
    refs = []
    for ref in list(entry.source_refs or []) if entry is not None else []:
        if isinstance(ref, dict):
            refs.append(ref)
    for ref in record.evidence_refs or []:
        if isinstance(ref, dict) and ref not in refs:
            refs.append(ref)
    return refs


def _entry_opening_balance(entry, account, *, using="default"):
    """Balance an opening entry represents, read from its own lines for this
    account's ledger account (asset debit-minus-credit; a card liability is the
    opposite). ``None`` when the entry carries no line for this account. This is
    only a fallback for openings recorded before a checkpoint reference existed:
    no amount is ever invented here."""
    if entry is None:
        return None
    ledger_account = _linked_ledger_account(account, using)
    if ledger_account is None:
        return None
    net = 0
    seen = False
    for line in entry.lines.all():
        if line.account_id != ledger_account.pk:
            continue
        seen = True
        net += line.amount_cents if line.direction == JOURNAL_DIRECTION_DEBIT else -line.amount_cents
    if not seen:
        return None
    if ledger_account.role == LEDGER_ROLE_LIABILITY_CARD:
        net = -net
    return net if net >= 0 else None


def _checkpoint_facts(record, account, *, using="default"):
    """The verified checkpoint facts preserved by one opening-lineage revision.

    Every reviewed checkpoint preserves its identity in two places: the canonical
    posting fact snapshot (currency, economic date, entry type) and an
    ``opening_checkpoint`` evidence reference carrying the source, closing
    balance, closing date and reviewer. A no-post decision has no linked entry,
    so that preserved metadata *is* the checkpoint identity and a legitimate zero
    business balance stays a verified checkpoint without a journal. An
    entry-bearing revision reports the entry's own posting facts. A removal
    reversal preserves no checkpoint. ``None`` means this revision is not a
    verified checkpoint. Read-only.
    """
    entry = record.entry
    if entry is not None and entry.entry_type == JOURNAL_ENTRY_REVERSAL:
        return None
    snapshot = record.fact_snapshot or {}
    if entry is not None:
        economic_date, currency, entry_type = entry.economic_date, entry.currency, entry.entry_type
    else:
        try:
            economic_date = date.fromisoformat(snapshot.get("economic_date"))
        except (TypeError, ValueError):
            return None
        currency, entry_type = snapshot.get("currency"), snapshot.get("entry_type")
        if not currency or not entry_type:
            return None
    ref = next(
        (
            r for r in _checkpoint_evidence(record, entry)
            if r.get("kind") == "opening_checkpoint" and r.get("account_id") == account.pk
        ),
        None,
    )
    balance_cents = ref.get("closing_balance_cents") if ref is not None else None
    if isinstance(balance_cents, bool) or not isinstance(balance_cents, int):
        balance_cents = _entry_opening_balance(entry, account, using=using)
    if balance_cents is None:
        return None
    return {
        "revision": record.revision,
        "entry": entry,
        "entry_type": entry_type,
        "economic_date": economic_date,
        "currency": currency,
        "closing_balance_cents": balance_cents,
        "source_ref": ref,
        "has_journal": entry is not None,
    }


def _checkpoint_matches(facts, checkpoint_ref):
    """True when the preserved checkpoint already reflects the requested one:
    same source reference, closing balance and closing date."""
    current = facts.get("source_ref")
    if current is None:
        return False
    return (
        current.get("kind") == "opening_checkpoint"
        and current.get("ref") == checkpoint_ref["ref"]
        and current.get("closing_balance_cents") == checkpoint_ref["closing_balance_cents"]
        and current.get("closing_date") == checkpoint_ref["closing_date"]
    )


def current_checkpoint_state(account, *, using="default"):
    """This account's current opening checkpoint, as the guided pages read it.

    The single canonical read behind the guided opening page, its preview and its
    checkpoint list (M4-005 extended review U4). It resolves the newest confirmed
    revision of the stable opening event through ``_checkpoint_facts``: the
    canonical posting fact snapshot *and* the preserved ``opening_checkpoint``
    evidence reference, falling back to the opening entry's own lines when a
    checkpoint was recorded before such a reference existed. A legacy opening
    therefore resolves as a current checkpoint the guided page offers to
    reanchor, never as an account with no checkpoint that would be offered a
    second first-revision entry. A removal reversal preserves no checkpoint and
    is reported as the newest revision it is, so the pages can say so instead of
    offering a fresh opening. ``None`` means the account has no opening lineage at
    all. Read-only: nothing here posts, links, corrects or charts.
    """
    record = (
        PostingRecord.objects.using(using)
        .filter(event_key=_opening_event_key(account))
        .select_related("entry")
        .order_by("-revision")
        .first()
    )
    if record is None:
        return None
    entry = record.entry
    facts = _checkpoint_facts(record, account, using=using)
    if facts is None:
        return {
            "revision": record.revision,
            "entry_id": entry.pk if entry is not None else None,
            "has_journal": entry is not None,
            "closing_date": entry.economic_date if entry is not None else None,
            "closing_balance_cents": None,
            "source_ref": None,
            "reviewer": entry.actor if entry is not None else None,
            "is_checkpoint": False,
        }
    ref = facts["source_ref"] or {}
    try:
        closing_date = date.fromisoformat(ref.get("closing_date"))
    except (TypeError, ValueError):
        closing_date = facts["economic_date"]
    return {
        "revision": facts["revision"],
        "entry_id": entry.pk if entry is not None else None,
        "has_journal": facts["has_journal"],
        "closing_date": closing_date,
        "closing_balance_cents": facts["closing_balance_cents"],
        "source_ref": ref.get("ref"),
        "reviewer": ref.get("reviewer") or (entry.actor if entry is not None else None),
        "is_checkpoint": True,
    }


def _next_revision(event_key, using):
    current = (
        PostingRecord.objects.using(using)
        .filter(event_key=event_key)
        .aggregate(max_revision=Max("revision"))["max_revision"]
    )
    return (current or 0) + 1


def record_backfill_batch(
    *,
    account,
    anchor_date,
    batch_key,
    items,
    reviewer,
    currency=CURRENCY_USD,
    using="default",
):
    """Post a reviewed pre-anchor backfill batch atomically.

    Each reviewed item posts once at its original economic date; any item that
    would otherwise move the already-verified anchor gets a linked balance-only
    opening bridge at the anchor date. A statement closing balance covers the
    statement through its closing date (DEC-M6-ANCHOR-001), so an item dated
    *exactly on* the anchor is behind the anchor only when it was explicitly
    reviewed as included in that verified closing position: such an item is
    admitted when it carries ``reviewed_in_closing_balance=True`` and posts at
    the anchor date with its own bridge at that same date, which leaves the
    verified checkpoint balance unchanged. An item dated on the anchor without
    that explicit reviewed marker is forward activity and is refused, as is any
    item dated after the anchor: inclusion is never inferred from the date
    alone. The verified anchor may be a zero business balance recorded as a
    no-post checkpoint decision: its date and currency come from the preserved
    checkpoint metadata, and the bridge offsets the account movement against
    Opening Equity exactly as it does for a nonzero anchor. A failed item rolls
    the whole batch back (no partial bridge/event set). A repeat of the same
    batch posts nothing new.
    """
    if not isinstance(anchor_date, date):
        raise CutoverError("anchor_date must be a date.")
    if not isinstance(batch_key, str) or not batch_key.strip():
        raise CutoverError("batch_key must be a non-empty string.")
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise CutoverError("A backfill batch needs a reviewer.")
    ledger.ensure_chart()
    ledger_account = _ledger_for_fa(account, using)
    if account.ownership != OWNERSHIP_BUSINESS or ledger_account is None:
        raise CutoverBlocked(
            "Backfill bridges apply to a business-owned account; personal "
            "registers reconcile in their own personal register and never "
            "generate a business opening asset/liability."
        )
    opening_equity = _opening_equity(using)

    opening_record = _current_revision(_opening_event_key(account), using)
    checkpoint = _checkpoint_facts(opening_record, account, using=using)
    if checkpoint is None:
        raise CutoverNotFound(
            "Backfill requires a verified opening position for this account."
        )
    if checkpoint["economic_date"] != anchor_date:
        raise CutoverError(
            f"anchor_date {anchor_date} does not match the verified opening "
            f"checkpoint date {checkpoint['economic_date']}."
        )
    if checkpoint["currency"] != currency:
        raise CutoverError(
            f"Backfill currency {currency} does not match the verified opening "
            f"checkpoint currency {checkpoint['currency']}."
        )

    for item in items:
        if not isinstance(item["economic_date"], date):
            raise CutoverError("Each backfill item needs an economic_date.")
        item_date = item["economic_date"]
        if item_date > anchor_date:
            raise CutoverError(
                f"Backfill item {item['event_key']} dated {item_date} is after the "
                f"anchor {anchor_date}; it belongs in the covered window, not backfill."
            )
        # A verified statement closing balance covers the statement through its
        # closing date (DEC-M6-ANCHOR-001), so a movement dated exactly on the anchor
        # is historical only when it was explicitly reviewed as included in that
        # verified closing position: it then posts at the anchor date with its own
        # bridge at the same date, which leaves the checkpoint balance unchanged. The
        # reviewed historical-expense route sets that marker after its own domain
        # review and the owner's explicit confirmation. A raw anchor-date item with no
        # such review standing behind it is covered-window activity and is refused:
        # inclusion is never inferred from the date alone here either.
        if item_date == anchor_date and item.get("reviewed_in_closing_balance") is not True:
            raise CutoverError(
                f"Backfill item {item['event_key']} dated {item_date} is exactly on the "
                f"anchor {anchor_date}. Only an item explicitly reviewed as included in "
                f"the verified closing balance of that checkpoint may post there, and "
                f"this item does not declare itself one (reviewed_in_closing_balance is "
                f"not set). An item after the anchor belongs in the covered window, not "
                f"backfill."
            )

    events = []
    with transaction.atomic(using=using):
        for item in items:
            item_event_key = item["event_key"]
            item_date = item["economic_date"]
            item_lines = item["lines"]
            item_ref = item.get("source_ref") or {"kind": "backfill", "ref": item_event_key}
            event_result = posting.post_event(
                event_key=item_event_key,
                revision=1,
                currency=currency,
                economic_date=item_date,
                actor=reviewer,
                reason=item.get("reason", "reviewed backfill event"),
                lines=item_lines,
                source_refs=[item_ref],
                entry_type=JOURNAL_ENTRY_NORMAL,
                confirmed=True,
                using=using,
            )
            net = _anchor_net(ledger_account, item_lines)
            bridge_entry_id = None
            bridge_event_key = None
            if net != 0:
                bridge_event_key = _bridge_event_key(item_event_key)
                bridge_ref = {
                    "kind": BRIDGE_LINK_KIND,
                    "ref": item_event_key,
                    "anchor_date": anchor_date.isoformat(),
                    "batch_key": batch_key,
                }
                bridge_result = posting.post_event(
                    event_key=bridge_event_key,
                    revision=1,
                    currency=currency,
                    economic_date=anchor_date,
                    actor=reviewer,
                    reason="opening bridge for backfill batch",
                    lines=_bridge_lines(ledger_account, opening_equity, net),
                    source_refs=[bridge_ref],
                    entry_type=JOURNAL_ENTRY_BRIDGE,
                    confirmed=True,
                    using=using,
                )
                bridge_entry_id = bridge_result.entry_id
            events.append(
                BackfillEventResult(
                    event_key=item_event_key, revision=event_result.revision,
                    entry_id=event_result.entry_id, bridge_event_key=bridge_event_key,
                    bridge_entry_id=bridge_entry_id,
                )
            )
    created = any(
        PostingRecord.objects.using(using).filter(
            event_key=e.event_key, revision=e.revision, entry_id=e.entry_id
        ).exists()
        for e in events
    )
    return BackfillBatchResult(
        batch_key=batch_key, anchor_date=anchor_date, events=events, created=created
    )


def _mirror(entry):
    lines = []
    for line in entry.lines.all():
        opposite = (
            JOURNAL_DIRECTION_CREDIT
            if line.direction == JOURNAL_DIRECTION_DEBIT
            else JOURNAL_DIRECTION_DEBIT
        )
        lines.append(
            {
                "account_id": line.account_id,
                "direction": opposite,
                "amount_cents": line.amount_cents,
                "currency": line.currency,
                "memo": "removal",
            }
        )
    return lines


def _ensure_not_locked(ledger_account, economic_date, using):
    from .models import RECONCILIATION_LOCKED, StatementReconciliation

    if ledger_account is None:
        return
    real_account_id = ledger_account.source_account_id
    if real_account_id is None:
        return
    locked = StatementReconciliation.objects.using(using).filter(
        account_id=real_account_id,
        status=RECONCILIATION_LOCKED,
        period_start__lte=economic_date,
        period_end__gte=economic_date,
    ).first()
    if locked is not None:
        raise CutoverBlocked(
            f"Reconciliation of {locked.account.name} "
            f"{locked.period_start}..{locked.period_end} is formally locked; the "
            f"cutover change is blocked pending reviewed resolution. Nothing was "
            f"posted."
        )


def _period_scope(ledger_account, entries, dates, using, planned_lines=()):
    """The account/date range a cutover command affects.

    This reuses the accepted M4-004 period-impact semantics of
    ``core.ledger_corrections`` (``_overlapping_reconciliations``) instead of a
    second cutover-specific policy: every ledger account the command's postings,
    planned replacement lines and reversals touch (so the impact is the full
    invalidation handle M6/M7 must consume, Opening Equity included), the tracked
    real accounts behind them, the widest date span they cover, and the statement
    reconciliations overlapping that span. Only accounts backed by a tracked real
    account can overlap a statement reconciliation. Read-only; nothing here changes
    a posted record or a reconciliation.
    """
    account_ids = set()
    if ledger_account is not None:
        account_ids.add(ledger_account.pk)
    for entry in entries:
        if entry is not None:
            account_ids.update(line.account_id for line in entry.lines.all())
    for raw in planned_lines:
        account_ids.add(raw["account_id"] if isinstance(raw, dict) else raw.account_id)
    codes = list(
        LedgerAccount.objects.using(using)
        .filter(pk__in=account_ids)
        .order_by("code")
        .values_list("code", flat=True)
    )
    real_account_ids = list(
        LedgerAccount.objects.using(using)
        .filter(pk__in=account_ids, source_account__isnull=False)
        .values_list("source_account_id", flat=True)
    )
    date_from, date_to = min(dates), max(dates)
    reconciliations = corrections._overlapping_reconciliations(
        real_account_ids, date_from, date_to, using
    )
    return codes, real_account_ids, date_from, date_to, reconciliations


def _refuse_locked_periods(reconciliations, action):
    """Refuse a cutover command whose affected range overlaps a formally locked
    reconciliation, before it posts anything (M4_004_TICKET.md: a locked period
    must not change silently and must not have its dates shifted automatically).
    The refusal is the same one the correction service applies, so a locked range
    is handled identically whichever reviewed command reaches it.
    """
    for reconciliation in reconciliations:
        if reconciliation.status == RECONCILIATION_LOCKED:
            raise CutoverBlocked(
                f"Reconciliation of {reconciliation.account.name} "
                f"{reconciliation.period_start}..{reconciliation.period_end} is "
                f"formally locked; the {action} is blocked pending an explicit "
                f"reviewed resolution. Nothing was posted."
            )


def _current_revision(event_key, using):
    record = (
        PostingRecord.objects.using(using)
        .filter(event_key=event_key)
        .order_by("-revision")
        .first()
    )
    if record is None:
        raise CutoverNotFound(f"No posting record for event {event_key}.")
    return record


def balance_only_lineage(*, using="default"):
    """Batch form of the balance-only rule: ``{entry_id: lineage}`` for every
    entry whose stored chain roots at an opening or bridge entry.

    Root semantics: an ``opening`` or ``bridge`` entry is balance-only, and a
    linked reversal or correction of one *inherits* that identity through the
    whole chain. A corrected opening/bridge and the reversal that removes it
    therefore stay balance-only in the journal, in the entry detail and in the
    diagnostic, and are never counted as operating income or expense. Entries
    whose chain roots at an ordinary event (a receipt, a backfilled event) are
    not included. No amount, entry or link is changed by this read.
    """
    roots = JournalEntry.objects.using(using).filter(
        entry_type__in=(JOURNAL_ENTRY_OPENING, JOURNAL_ENTRY_BRIDGE)
    ).values_list("pk", "entry_type")
    lineage = {
        pk: {"root_entry_id": pk, "root_type": root_type, "is_root": True}
        for pk, root_type in roots
    }
    frontier = set(lineage)
    while frontier:
        children = {}
        for pk, replaces_id, reverses_id in (
            JournalEntry.objects.using(using)
            .filter(Q(replaces_id__in=frontier) | Q(reverses_id__in=frontier))
            .values_list("pk", "replaces_id", "reverses_id")
        ):
            if pk in lineage:
                continue  # already classified; also keeps the walk cycle-safe
            parent = replaces_id if replaces_id in frontier else reverses_id
            children[pk] = {**lineage[parent], "is_root": False}
        if not children:
            break
        lineage.update(children)
        frontier = set(children)
    return lineage


def balance_only_identity(entry, *, using="default"):
    """Balance-only identity of one entry, or ``None``.

    Follows the stored ``replaces``/``reverses`` links upward to the root of the
    chain: the identity is balance-only when that root is an opening or bridge
    entry. This is the single-entry form of ``balance_only_lineage`` and gives
    the same answer for every entry.
    """
    frontier = [entry]
    seen = {entry.pk}
    while frontier:
        node = frontier.pop()
        if node.entry_type in (JOURNAL_ENTRY_OPENING, JOURNAL_ENTRY_BRIDGE):
            return {
                "root_entry_id": node.pk,
                "root_type": node.entry_type,
                "is_root": node.pk == entry.pk,
            }
        for parent in (node.replaces, node.reverses):
            if parent is not None and parent.pk not in seen:
                seen.add(parent.pk)
                frontier.append(parent)
    return None


def current_opening_anchors(*, using="default"):
    """The current, active opening anchor of every account that has one.

    The anchor is the current confirmed checkpoint of the stable opening event
    lineage (``opening::<account pk>`` posting revisions, newest first), resolved
    from the preserved checkpoint metadata, never through ``entry_type``: a
    reviewed reanchor reverses the opening and posts a linked ``correction``
    replacement, and that current revision *is* the verified anchor. A
    superseded checkpoint (an entry with a linked replacement or removal
    reversal) and a removal reversal are never reported as current, so the
    coverage status does not silently disappear after a correction or reanchor.

    A verified zero business balance has no journal entry: it is reported from
    its preserved checkpoint metadata with ``entry_id=None`` and
    ``has_journal=False``, so coverage stays visible without inventing a zero
    journal amount. Personal-account checkpoints stay in their personal register
    and are never reported as business coverage. Read-only: nothing is posted,
    corrected or reanchored here.
    """
    lineage = balance_only_lineage(using=using)
    anchors = []
    for account in FinancialAccount.objects.using(using).order_by("pk"):
        event_key = _opening_event_key(account)
        record = (
            PostingRecord.objects.using(using)
            .filter(event_key=event_key)
            .select_related("entry")
            .order_by("-revision")
            .first()
        )
        if record is None:
            continue  # no opening checkpoint for this account
        checkpoint = _checkpoint_facts(record, account, using=using)
        if checkpoint is None:
            continue  # the newest revision is not a verified checkpoint
        entry = checkpoint["entry"]
        if entry is not None:
            if entry.replaced_by.exists():
                continue  # superseded: a later linked revision is the anchor
            if entry.reversed_by.exists():
                continue  # removed with no replacement checkpoint
            if entry.pk not in lineage:
                continue  # not a balance-only opening/bridge chain
        elif account.ownership != OWNERSHIP_BUSINESS or _linked_ledger_account(account, using) is None:
            continue  # a personal checkpoint is not business coverage
        anchors.append(
            {
                "entry_id": entry.pk if entry is not None else None,
                "account": account,
                "event_key": event_key,
                "revision": checkpoint["revision"],
                "economic_date": checkpoint["economic_date"],
                "entry_type": checkpoint["entry_type"],
                "closing_balance_cents": checkpoint["closing_balance_cents"],
                "has_journal": checkpoint["has_journal"],
            }
        )
    return sorted(anchors, key=lambda a: (a["economic_date"], a["event_key"]))


def _reverse_only(event_key, target_entry, actor, reason, economic_date, currency, using):
    """Post a linked reversal of an entry with no replacement (a pure removal).
    Idempotent by a derived event_key.

    A removal is a period mutation like any other reviewed correction, so it uses
    the same period safety the correction service applies: the affected accounts and
    the old/new date span of the reversal are recorded as a PeriodImpact, an
    overlapping reconciled period moves to Needs Recheck with its prior review
    retained, and an overlapping formally locked period refuses the whole command.
    The caller holds the surrounding transaction, so a refusal rolls back the entire
    cutover command, not just this reversal. An idempotent repeat posts nothing new
    and records no second impact.
    """
    removal_key = f"{event_key}::removed"
    already = (
        JournalEntry.objects.using(using)
        .filter(reverses_id=target_entry.pk, entry_type=JOURNAL_ENTRY_REVERSAL)
        .first()
    )
    if already is not None:
        return already.pk
    codes, _real_account_ids, date_from, date_to, reconciliations = _period_scope(
        None, [target_entry], [target_entry.economic_date, economic_date], using
    )
    _refuse_locked_periods(reconciliations, "removal")
    result = posting.post_event(
        event_key=removal_key,
        revision=_next_revision(removal_key, using),
        currency=currency,
        economic_date=economic_date,
        actor=actor,
        reason=reason,
        lines=_mirror(target_entry),
        entry_type=JOURNAL_ENTRY_REVERSAL,
        reverses_id=target_entry.pk,
        confirmed=True,
        using=using,
    )
    corrections._record_impact(
        removal_key, result.revision, "cutover_removal",
        actor, reason, codes, date_from, date_to, using,
    )
    corrections._mark_recheck(reconciliations, using)
    return result.entry_id


def _relocate_bridge(
    bridge_event_key, active_bridge, bridge_ref, ledger_account, opening_equity,
    new_anchor_date, actor, reason, currency, using,
):
    """Post a superseded bridge's balance-only offset at the new verified anchor.

    The bridge being superseded is reversed at its own economic date through
    ``_reverse_only``; this posts the replacement offset at the new checkpoint
    date, at the next revision of the same bridge event chain, with the same
    net effect on the anchor account against Opening Equity. The provenance link
    (``BRIDGE_LINK_KIND`` to the backfilled event key, and the batch it came
    from) is carried across unchanged; only the recorded anchor date moves, and
    the date it moved from is named. The historical event itself is untouched,
    so its income still appears exactly once.
    """
    net = 0
    for line in active_bridge.lines.all():
        if line.account_id == ledger_account.pk:
            net += line.amount_cents if line.direction == JOURNAL_DIRECTION_DEBIT else -line.amount_cents
    relocated_ref = dict(bridge_ref)
    relocated_ref["anchor_date"] = new_anchor_date.isoformat()
    relocated_ref["relocated_from"] = active_bridge.economic_date.isoformat()
    return posting.post_event(
        event_key=bridge_event_key,
        revision=_next_revision(bridge_event_key, using),
        currency=currency,
        economic_date=new_anchor_date,
        actor=actor,
        reason=reason,
        lines=_bridge_lines(ledger_account, opening_equity, -net),
        source_refs=[relocated_ref],
        entry_type=JOURNAL_ENTRY_BRIDGE,
        confirmed=True,
        using=using,
    )


def correct_backfill_event(
    *,
    account,
    item_event_key,
    target_revision,
    replacement_lines,
    reviewer,
    reason,
    anchor_date,
    currency=CURRENCY_USD,
    using="default",
):
    """Correct (or remove) a backfilled event and its opening bridge atomically.

    The event is corrected through the same auditable reversal/replacement path
    as any posting; the linked bridge is corrected to keep the verified anchor
    balance. Removing the event (empty replacement) reverses the event and its
    bridge with no replacement: a revision that was already corrected must not be
    removed, because reversing a superseded revision would leave the active
    revision unbridged and the verified anchor (including a verified zero
    balance) unbalanced. A failure leaves neither a half-corrected event nor a
    partial bridge.
    """
    ledger.ensure_chart()
    ledger_account = _ledger_for_fa(account, using)
    opening_equity = _opening_equity(using)
    bridge_event_key = _bridge_event_key(item_event_key)

    with transaction.atomic(using=using):
        if replacement_lines:
            corrections.reverse_and_replace(
                item_event_key,
                target_revision=target_revision,
                replacement_lines=replacement_lines,
                actor=reviewer,
                reason=reason,
                economic_date=_current_revision(item_event_key, using).entry.economic_date,
                currency=currency,
                using=using,
            )
        else:
            event_record = (
                PostingRecord.objects.using(using)
                .filter(event_key=item_event_key, revision=target_revision)
                .first()
            )
            if event_record is None or event_record.entry_id is None:
                raise CutoverNotFound(f"No posted event {item_event_key} revision {target_revision}.")
            if event_record.entry.replaced_by.exists():
                raise CutoverError(
                    f"Event {item_event_key} revision {target_revision} was already "
                    f"corrected; remove the current revision of that event instead of "
                    f"reversing a superseded one. Nothing was changed."
                )
            _reverse_only(item_event_key, event_record.entry, reviewer, reason, event_record.entry.economic_date, currency, using)

        # Recompute the bridge from the corrected event's net anchor movement.
        bridge_record = (
            PostingRecord.objects.using(using)
            .filter(event_key=bridge_event_key)
            .order_by("-revision")
            .first()
        )
        if bridge_record is None:
            return
        current_bridge_entry = bridge_record.entry
        if current_bridge_entry is None:
            return
        already_removed = (
            JournalEntry.objects.using(using)
            .filter(reverses_id=current_bridge_entry.pk, entry_type=JOURNAL_ENTRY_REVERSAL)
            .exists()
        )
        if already_removed:
            return
        if replacement_lines:
            new_net = _anchor_net(ledger_account, replacement_lines)
        else:
            new_net = 0
        if new_net != 0:
            corrections.reverse_and_replace(
                bridge_event_key,
                target_revision=bridge_record.revision,
                replacement_lines=_bridge_lines(ledger_account, opening_equity, new_net),
                actor=reviewer,
                reason="bridge corrected with backfill event",
                economic_date=anchor_date,
                currency=currency,
                using=using,
            )
        else:
            _ensure_not_locked(ledger_account, current_bridge_entry.economic_date, using)
            _reverse_only(
                bridge_event_key, current_bridge_entry, reviewer,
                "bridge removed with backfill event", current_bridge_entry.economic_date,
                currency, using,
            )


def _replayed_checkpoint(opening_key, account, checkpoint_ref, using):
    """After a competing write was refused, report the checkpoint that actually
    committed *if* it is exactly the one this command was asked to record.

    The failed command has already rolled back, so this is a fresh read of the
    committed state. It lets an identical repeat keep its idempotent answer
    (``created=False``) even when it collided with the writer that got there
    first, instead of reporting a conflict for facts that are already recorded.
    """
    try:
        record = _current_revision(opening_key, using)
    except CutoverNotFound:
        return None
    facts = _checkpoint_facts(record, account, using=using)
    if facts is None or not _checkpoint_matches(facts, checkpoint_ref):
        return None
    return ReanchorResult(
        event_key=opening_key, revision=facts["revision"],
        entry_id=facts["entry"].pk if facts["entry"] is not None else None,
        posting_record_id=record.pk, created=False,
        anchor_date=facts["economic_date"],
        closing_balance_cents=facts["closing_balance_cents"],
        has_journal=facts["has_journal"],
    )


def _replayed_opening(event_key, account, checkpoint_ref, using):
    """C0-F1: after a refused first-opening write, report the opening checkpoint
    that actually committed if it is exactly the one this command was asked to
    record — the same idempotent answer (``created=False``) ``_replayed_checkpoint``
    gives the reanchor path. The failed command has already rolled back, so this
    is a fresh read of the committed state."""
    try:
        record = _current_revision(event_key, using)
    except CutoverNotFound:
        return None
    facts = _checkpoint_facts(record, account, using=using)
    if facts is None or not _checkpoint_matches(facts, checkpoint_ref):
        return None
    linked = _linked_ledger_account(account, using) if facts["has_journal"] else None
    return OpeningResult(
        event_key=event_key, revision=facts["revision"],
        entry_id=facts["entry"].pk if facts["entry"] is not None else None,
        posting_record_id=record.pk, created=False, balance_only=True,
        account_code=linked.code if linked is not None else None,
    )


_ROLE_POSITION = "position"
_ROLE_CARRY_END = "carry_end"
_ROLE_MIRROR = "mirror"


def _carry_chain_roles(entry):
    """The semantic role of every entry on ``entry``'s upward stored chain, as
    ``{entry_pk: role}``. Roles are decided by what an entry *does* in a
    balance-only opening chain, never by its stored ``entry_type`` alone:

    ``position``  a verified balance position: an ``opening`` entry, or a
    ``correction`` that replaces another position (the replacement a reanchor
    posted for a superseded checkpoint, at any depth).
    ``carry_end``  the entry that ends a position's balance-only carry: the linked
    removal reversal of a position, or a ``correction`` that replaces such a carry
    end — a carry end an earlier reanchor already moved, however many times.
    ``mirror``  the linked removal reversal of a carry end, which nets a moved
    carry end to zero and is never itself a carry end or a position.

    The walk follows ``reverses`` on a reversal and ``replaces`` on a correction up
    to an opening, an unlinked entry, a bridge or ordinary event, or a node already
    classified, then classifies the recorded path back down. Iterative, cycle-safe,
    and with no fixed depth: a carry end moved ``n`` times is still the carry end of
    the position it closes, and the mirror of such a carry end is still only a
    mirror. Read-only.
    """
    roles = {}
    path = []
    node = entry
    while node is not None:
        if node.pk in roles:
            break  # already classified on this path: cycle-safe
        if node.entry_type == JOURNAL_ENTRY_OPENING:
            roles[node.pk] = _ROLE_POSITION
            break
        if node.entry_type not in (JOURNAL_ENTRY_REVERSAL, JOURNAL_ENTRY_CORRECTION):
            roles[node.pk] = None  # a bridge or an ordinary event ends this chain
            break
        target = node.reverses if node.entry_type == JOURNAL_ENTRY_REVERSAL else node.replaces
        if target is None:
            roles[node.pk] = None  # an unlinked reversal or correction roots nothing
            break
        path.append((node, target))
        node = target
    for node, target in reversed(path):
        target_role = roles.get(target.pk)
        if node.entry_type == JOURNAL_ENTRY_REVERSAL:
            roles[node.pk] = _ROLE_CARRY_END if target_role == _ROLE_POSITION else _ROLE_MIRROR
        elif target_role == _ROLE_POSITION:
            roles[node.pk] = _ROLE_POSITION
        elif target_role == _ROLE_CARRY_END:
            roles[node.pk] = _ROLE_CARRY_END
        else:
            roles[node.pk] = None
    return roles


def _carry_start(entry, roles=None):
    """The superseded balance position whose balance-only carry ``entry`` ends, or
    ``None`` when this entry is not the active carry end of one.

    A carry end is the linked removal reversal of a superseded position, or the
    linked replacement of such a carry end at any depth (see
    ``_carry_chain_roles``). The current opening, a bridge, and the mirror reversal
    that nets a moved carry end are not carry ends. ``roles`` may be the roles this
    chain was already classified with. Read-only.
    """
    roles = _carry_chain_roles(entry) if roles is None else roles
    if roles.get(entry.pk) != _ROLE_CARRY_END:
        return None
    node = entry
    seen = {entry.pk}
    while node is not None and node.pk in roles:
        if node.entry_type == JOURNAL_ENTRY_REVERSAL and roles.get(node.reverses_id) == _ROLE_POSITION:
            return node.reverses
        node = node.replaces
        if node is not None:
            if node.pk in seen:
                return None  # cycle guard
            seen.add(node.pk)
    return None


def _carry_end_dispositions(opening_key, ledger_account, current_entry, new_anchor_date, using):
    """Superseded balance-only carries a reanchor to ``new_anchor_date`` must move,
    as ``[(carry_record, carry_entry, replacement_lines, carry_end_date), ...]``.

    A superseded opening checkpoint leaves a balance-only carry in the dated ledger:
    its opening line stands from its own economic date until the linked removal
    reversal that superseded it. When a reanchor moves the checkpoint *inside* such
    a carry, or before the superseded opening itself, that carry would still
    contribute on the current corrected basis and double-count the verified balance
    at and after the new anchor. Each active carry end is therefore corrected through
    the same auditable path the reanchor already uses: reversed at its own economic
    date and replaced by the same lines at ``max(superseded position date, new anchor
    date)`` — the date the carry has to end on now. A carry end that already stands
    at that date is left alone, and nothing is posted here: this is read-only, so the
    period guard validates exactly the set the command then acts on.

    The active carry end of a carry that earlier reanchors already moved is found
    through the chain role, at any depth: the replacement of a carry end is the new
    carry end, so a carry moved ``n`` times still ends exactly once, and the mirror
    reversals that net the superseded carry ends are never moved again.
    """
    dispositions = []
    records = (
        PostingRecord.objects.using(using)
        .filter(event_key=opening_key)
        .select_related("entry", "entry__reverses", "entry__replaces")
        .order_by("revision")
    )
    for record in records:
        entry = record.entry
        if entry is None or entry.entry_type not in (JOURNAL_ENTRY_REVERSAL, JOURNAL_ENTRY_CORRECTION):
            continue
        if current_entry is not None and entry.pk == current_entry.pk:
            continue  # this command reverses the standing checkpoint itself
        carry_start = _carry_start(entry)
        if carry_start is None:
            continue
        if entry.economic_date <= new_anchor_date:
            continue  # the carry already ends at or before the new checkpoint
        if JournalEntry.objects.using(using).filter(
            Q(reverses_id=entry.pk) | Q(replaces_id=entry.pk)
        ).exists():
            continue  # already superseded: one active carry end per superseded opening
        if not entry.lines.filter(account_id=ledger_account.pk).exists():
            continue
        carry_end_date = max(carry_start.economic_date, new_anchor_date)
        if carry_end_date == entry.economic_date:
            continue  # it already ends where the carry has to end now
        dispositions.append((
            record, entry,
            [
                {
                    "account_id": line.account_id,
                    "direction": line.direction,
                    "amount_cents": line.amount_cents,
                    "currency": line.currency,
                    "memo": "carry end moved by reanchor",
                }
                for line in entry.lines.all()
            ],
            carry_end_date,
        ))
    return dispositions


def _bridge_dispositions(ledger_account, new_anchor_date, using):
    """How a reanchor to ``new_anchor_date`` must handle each active opening
    bridge, as ``[(bridge_event_key, active_bridge_entry, bridge_ref, relocate), ...]``.

    Read-only, and resolved before the reanchor posts anything: the reanchor
    validates exactly this set against the period guard, then acts on exactly this
    set. The *active* bridge in the chain (the original bridge or a later linked
    correction or relocation) is the entry acted on; a bridge already removed, or
    one whose event is still outside the new window and that already stands at or
    before the new anchor date, is not included.

    Two dispositions exist. A bridge whose backfilled event now falls *inside* the
    new covered window is removed (``relocate=False``): the historical event
    stands on its own and its balance-only offset is reversed. A bridge whose
    event stays outside the new window but that is itself dated *after* the new
    anchor is relocated (``relocate=True``): the newly verified checkpoint balance
    already includes that earlier movement, so its balance-only offset has to
    stand at the new checkpoint date — the superseded bridge is reversed at its
    own date and a fresh bridge is posted at the new anchor through the same
    bridge event chain and the same provenance link. A linked reversal is never
    dated before the entry it reverses, and a bridge is never silently dated
    somewhere it was not verified. An event dated *exactly* on the new anchor
    date receives neither disposition: the newly verified checkpoint is a
    different statement, and the date match alone cannot establish that it
    already reflected that movement, so this seam refuses with ``CutoverError``
    before the reanchor writes anything.
    """
    dispositions = []
    seen_chains = set()
    for bridge_entry in JournalEntry.objects.using(using).filter(entry_type=JOURNAL_ENTRY_BRIDGE):
        if not bridge_entry.lines.filter(account_id=ledger_account.pk).exists():
            continue
        base_ref = next(
            (r for r in (bridge_entry.source_refs or []) if r.get("kind") == BRIDGE_LINK_KIND),
            None,
        )
        if base_ref is None:
            continue
        base_record = (
            PostingRecord.objects.using(using)
            .filter(event_key=base_ref["ref"])
            .order_by("-revision")
            .first()
        )
        if base_record is None or base_record.entry is None:
            continue
        bridge_event_key = _bridge_event_key(base_ref["ref"])
        if bridge_event_key in seen_chains:
            continue  # one disposition per bridge chain, from its active revision
        seen_chains.add(bridge_event_key)
        active_bridge = _current_revision(bridge_event_key, using).entry
        if active_bridge is None:
            continue  # nothing posted under this bridge chain
        if active_bridge.entry_type == JOURNAL_ENTRY_REVERSAL:
            continue  # already removed; never reverse a removal reversal
        if JournalEntry.objects.using(using).filter(
            reverses_id=active_bridge.pk, entry_type=JOURNAL_ENTRY_REVERSAL
        ).exists():
            continue  # already removed
        if base_record.entry.economic_date > new_anchor_date:
            # The event now stands strictly inside the new covered window: its offset
            # is removed and the event stands on its own.
            relocate = False
        elif base_record.entry.economic_date == new_anchor_date:
            # The event is dated exactly on the new anchor date. A statement closing
            # balance covers through its closing date (DEC-M6-ANCHOR-001), but this is
            # a *different* verified statement: the date match alone cannot establish
            # that it already reflected this movement. Removing the offset would
            # double-count the event if the new statement included it; leaving the
            # offset standing would hold the new verified balance short of a movement
            # the ledger already shows. Neither reading follows from the date, so the
            # seam refuses before any write and the verified inclusion has to be
            # recorded by the owner instead of inferred here.
            raise CutoverError(
                f"A reviewed event dated exactly on {new_anchor_date} (bridge chain "
                f"{base_ref['ref']}, account {ledger_account.code}) cannot be resolved "
                f"against a newly verified statement closing on that same date: the date "
                f"match alone does not establish that the new statement already included "
                f"this movement, so its bridge can be neither removed nor kept against "
                f"the verified balance. Confirm whether the statement closing on "
                f"{new_anchor_date} reflects this event, record that decision with the "
                f"event, and reanchor again. Nothing was posted."
            )
        elif active_bridge.economic_date <= new_anchor_date:
            # Still outside the new window, already dated at or before it. A
            # checkpoint-day event bridged at the previous anchor stays behind the new
            # window, which begins the day after that previous anchor, so its bridge
            # keeps protecting the new checkpoint's verified balance and is left alone.
            continue
        else:
            relocate = True  # the offset has to move to the new checkpoint date
        dispositions.append((bridge_event_key, active_bridge, base_ref, relocate))
    return dispositions


def _plan_line_facts(lines):
    """JSON-safe, deterministic line facts for a plan: account id, direction and
    amount, sorted so the same effect always produces the same text."""
    return [
        {"account_id": account_id, "direction": direction, "amount_cents": amount_cents}
        for account_id, direction, amount_cents in sorted(
            (int(raw["account_id"]), str(raw["direction"]), int(raw["amount_cents"]))
            for raw in lines
        )
    ]


def _plan_entry_lines(entry, *, mirror=False):
    """One entry's own line facts in plan form, or — with ``mirror=True`` — the
    line facts of the linked reversal that removes it: directions flipped,
    amounts unchanged. This is exactly what ``_reverse_only`` and the correction
    service post as a removal, so a preview promises the real removal lines."""
    raw = []
    for line in entry.lines.all():
        direction = line.direction
        if mirror:
            direction = (
                JOURNAL_DIRECTION_CREDIT
                if line.direction == JOURNAL_DIRECTION_DEBIT
                else JOURNAL_DIRECTION_DEBIT
            )
        raw.append(
            {
                "account_id": line.account_id,
                "direction": direction,
                "amount_cents": line.amount_cents,
            }
        )
    return _plan_line_facts(raw)


def _plan_source_ref(source_ref):
    """One source reference in plan form (kind and ref only)."""
    if isinstance(source_ref, dict):
        return {"kind": source_ref.get("kind"), "ref": source_ref.get("ref")}
    return {"kind": None, "ref": str(source_ref)}


def _plan_bridge_net(bridge_entry, ledger_account):
    """The anchor account's debit-minus-credit in one bridge entry: the net effect
    a relocated bridge has to reproduce at the new anchor date."""
    net = 0
    for line in bridge_entry.lines.all():
        if line.account_id == ledger_account.pk:
            net += line.amount_cents if line.direction == JOURNAL_DIRECTION_DEBIT else -line.amount_cents
    return net


def _opening_plan_payload(
    *, account, ledger_account, opening_equity, currency, new_anchor_date,
    new_closing_balance_cents, reviewer, reason, source_ref, checkpoint,
    bridge_dispositions, carry_ends,
):
    """The one canonical description of what reanchoring to this anchor will post.

    The read-only preview plan (``opening_plan``) and the command itself
    (``reanchor``) build this through the same function from the same facts, so a
    preview can promise — and the command can insist on — exactly the opening
    reversal, the replacement opening (or no-post decision), every bridge removal
    or relocation and every superseded carry-end correction the confirmation
    produces. Amounts are read from the entries that stand or computed through
    the same helpers the command uses: nothing is invented, and the plan never
    writes, links or charts anything. Every list is sorted, and dates and source
    references are recorded in their canonical text form, so the same effect
    always produces the same fingerprint. (M4-005 extended review U1/U2.)
    """
    entry = checkpoint["entry"]
    posts_replacement = new_closing_balance_cents > 0
    needs_equity = posts_replacement or any(
        relocate for _key, _bridge, _ref, relocate in bridge_dispositions
    )
    if needs_equity and opening_equity is None:
        raise CutoverBlocked(
            f"{account.name} has no {OPENING_EQUITY_CODE} Opening Equity account set up, so "
            "the balance-only entry this reanchor would post cannot be planned. Planning posts "
            "nothing; review the current checkpoint."
        )
    if entry is None:
        branch = "post-opening" if posts_replacement else "no-post"
        reversal_date = None
        reversal_lines = []
        replacement_date = new_anchor_date if posts_replacement else None
        replacement_lines = (
            _plan_line_facts(_opening_lines(ledger_account, opening_equity, new_closing_balance_cents))
            if posts_replacement
            else []
        )
    else:
        branch = "reverse-and-replace" if posts_replacement else "reverse-to-no-post"
        # A linked reversal never predates the entry it reverses (the accepted
        # reanchor rule): the removal stands at its own date when that is later
        # than the new anchor, otherwise at the new anchor date.
        reversal_date = max(entry.economic_date, new_anchor_date)
        reversal_lines = _plan_entry_lines(entry, mirror=True)
        replacement_date = new_anchor_date if posts_replacement else None
        replacement_lines = (
            _plan_line_facts(_opening_lines(ledger_account, opening_equity, new_closing_balance_cents))
            if posts_replacement
            else []
        )

    bridges = []
    for bridge_event_key, active_bridge, bridge_ref, relocate in bridge_dispositions:
        planned = {
            "event_key": bridge_event_key,
            "entry_id": active_bridge.pk,
            "economic_date": active_bridge.economic_date.isoformat(),
            "link": _plan_source_ref(bridge_ref),
            "action": "relocate" if relocate else "remove",
            "removal_lines": _plan_entry_lines(active_bridge, mirror=True),
        }
        if relocate:
            planned["replacement_date"] = new_anchor_date.isoformat()
            planned["replacement_lines"] = _plan_line_facts(
                _bridge_lines(
                    ledger_account, opening_equity, -_plan_bridge_net(active_bridge, ledger_account)
                )
            )
        bridges.append(planned)

    carry_end_plans = []
    for carry_record, carry_entry, carry_lines, carry_end_date in carry_ends:
        carry_end_plans.append(
            {
                "revision": carry_record.revision,
                "entry_id": carry_entry.pk,
                "reversal_date": carry_entry.economic_date.isoformat(),
                "replacement_date": carry_end_date.isoformat(),
                "removal_lines": _plan_entry_lines(carry_entry, mirror=True),
                "replacement_lines": _plan_line_facts(carry_lines),
            }
        )

    return {
        "plan_version": 1,
        "account": {
            "id": account.pk,
            "ownership": account.ownership,
            "account_type": account.account_type,
            "currency": account.currency,
        },
        "ledger_account": {
            "id": ledger_account.pk,
            "code": ledger_account.code,
            "role": ledger_account.role,
        },
        "currency": currency,
        "reviewer": reviewer,
        "reason": reason,
        "anchor_date": new_anchor_date.isoformat(),
        "closing_balance_cents": new_closing_balance_cents,
        "source_ref": _plan_source_ref(source_ref),
        "checkpoint": {
            "revision": checkpoint["revision"],
            "entry_id": entry.pk if entry is not None else None,
            "entry_type": checkpoint["entry_type"],
            "economic_date": checkpoint["economic_date"].isoformat(),
            "closing_balance_cents": checkpoint["closing_balance_cents"],
            "source_ref": checkpoint["source_ref"],
        },
        "opening": {
            "branch": branch,
            "reversal_date": reversal_date.isoformat() if reversal_date is not None else None,
            "reversal_lines": reversal_lines,
            "replacement_date": replacement_date.isoformat() if replacement_date is not None else None,
            "replacement_lines": replacement_lines,
        },
        "bridges": sorted(bridges, key=lambda item: (item["event_key"], item["entry_id"])),
        "carry_ends": sorted(
            carry_end_plans, key=lambda item: (item["entry_id"], item["revision"])
        ),
    }


def _plan_fingerprint(payload):
    """Canonical text identity of one opening plan."""
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def opening_plan(
    *,
    account,
    new_anchor_date,
    new_closing_balance_cents,
    reviewer,
    reason,
    source_ref,
    currency=CURRENCY_USD,
    using="default",
):
    """Read-only plan of exactly what ``reanchor`` would do with these facts.

    Returns ``{"fingerprint": ..., "payload": ...}``, where the payload is
    ``_opening_plan_payload`` built from the checkpoint, bridges and superseded
    carries that stand *now*. It is the preview side of the same seam the command
    enforces through ``expected_plan_fingerprint``: what the guided page promises
    and what the command is willing to post are computed by one function, so a
    preview can show every reversal, replacement, bridge removal or relocation
    and carry-end correction, including a verified zero balance replacing a posted
    opening (a real reversal, never "no journal entry").

    It performs the same formal checks the command performs and refuses, with the
    command's own refusal, anything the command would refuse: a personal account,
    an account with no linked ledger balance, or no verified checkpoint to
    reanchor. Read-only in the strict sense: it never ensures the chart, never
    posts, links or corrects, and invents no amount.
    """
    if not isinstance(new_anchor_date, date):
        raise CutoverError("new_anchor_date must be a date.")
    if (
        isinstance(new_closing_balance_cents, bool)
        or not isinstance(new_closing_balance_cents, int)
        or new_closing_balance_cents < 0
    ):
        raise CutoverError("new_closing_balance_cents must be a non-negative integer cents.")
    ledger_account = _linked_ledger_account(account, using)
    if account.ownership != OWNERSHIP_BUSINESS or ledger_account is None:
        raise CutoverBlocked("Reanchor applies to a business-owned account with a ledger balance.")
    opening_equity = LedgerAccount.objects.using(using).filter(code=OPENING_EQUITY_CODE).first()
    opening_key = _opening_event_key(account)
    checkpoint = _checkpoint_facts(
        _current_revision(opening_key, using), account, using=using
    )
    if checkpoint is None:
        raise CutoverNotFound("There is no verified opening checkpoint to reanchor.")
    payload = _opening_plan_payload(
        account=account,
        ledger_account=ledger_account,
        opening_equity=opening_equity,
        currency=currency,
        new_anchor_date=new_anchor_date,
        new_closing_balance_cents=new_closing_balance_cents,
        reviewer=reviewer,
        reason=reason,
        source_ref=source_ref,
        checkpoint=checkpoint,
        bridge_dispositions=_bridge_dispositions(ledger_account, new_anchor_date, using),
        carry_ends=_carry_end_dispositions(
            opening_key, ledger_account, checkpoint["entry"], new_anchor_date, using
        ),
    )
    return {"fingerprint": _plan_fingerprint(payload), "payload": payload}


def reanchor(
    *,
    account,
    new_anchor_date,
    new_closing_balance_cents,
    reviewer,
    reason,
    source_ref,
    currency=CURRENCY_USD,
    expected_revision=None,
    expected_plan_fingerprint=None,
    expected_source_identity=None,
    using="default",
):
    """Reanchor an account to a newly verified checkpoint using explicit
    reversal/replacement, never hidden recalculation.

    The old opening position is reversed and replaced with the new verified
    opening balance at the new anchor date. A verified zero balance is handled
    honestly in both directions: a posted opening is explicitly reversed and the
    zero checkpoint recorded as an auditable no-post decision (no zero-amount
    journal lines are invented), and a zero checkpoint re-verified with a real
    balance posts its opening entry at the next revision of the same stable
    event, because there is no journal to reverse. Every opening bridge whose
    backfilled event now falls inside the new covered window is reversed (its
    offset is removed) so the historical event stands on its own. A bridge whose
    event stays outside the new window but that stands after the new anchor is
    relocated: reversed at its own date and reposted at the new checkpoint date
    through the same bridge chain and provenance, because the newly verified
    balance already includes that earlier movement. A bridge whose backfilled
    event is dated exactly on the new anchor date is refused with ``CutoverError``
    before anything is posted: the date match alone cannot establish that a
    different verified statement already included that movement, so its offset
    can be neither removed nor kept without a verified inclusion. A superseded
    opening is
    reversed at its own economic date whenever that date is later than the new
    anchor, and never earlier than the entry it reverses. Historical
    income is never reposted, so no income is duplicated, and the previously
    verified later balance is reproduced.

    Period safety (M4_004_TICKET.md, review finding D2): every branch, including the
    zero-to-zero and zero-to-positive branches that post without a reversal, records
    the affected account codes and the old/new date span as a PeriodImpact and moves
    an overlapping reconciled period to Needs Recheck with its prior review retained.
    The range checked is the old checkpoint date through the new anchor date plus the
    date of every bridge this command removes or relocates, so a formally locked range at either
    end, or a bridge removal inside a locked range, refuses the whole command with
    ``CutoverBlocked`` and nothing is posted. Where the reversal/replacement service
    already recorded the impact for the new checkpoint revision, that record stands
    unchanged and no second impact is written.

    Which checkpoint this command stands on (D1 remediation): the current
    checkpoint is read *inside* the write transaction, so the revision it posts
    against is the committed one, not the one a preview saw earlier. A caller
    that previewed a checkpoint passes ``expected_revision`` (the guided UI always
    does); when another reviewed change has already advanced the checkpoint, this
    confirmation is refused with ``CutoverConflict`` and nothing is posted, so two
    competing confirmations of one previewed checkpoint can never both post a
    positive opening. An identical repeat of the checkpoint that already stands is
    still idempotent even though the revision has advanced. SQLite cannot serialize
    this with ``select_for_update``; the durable guard is the ``PostingRecord``
    unique constraint on (event_key, revision) plus SQLite's rejection of a write
    whose read snapshot is stale (SQLITE_BUSY / SQLITE_BUSY_SNAPSHOT). Only those
    conditions are reported as ``CutoverConflict``: an unrelated integrity or
    operational failure is raised unchanged rather than called a race, and a
    collision whose committed revision is exactly the checkpoint this command was
    asked to record is reported as that checkpoint with ``created=False``. The
    returned ``created`` is derived from whether the checkpoint revision actually
    advanced inside this command's own transaction.

    Which exact effect the caller previewed (M4-005 extended review U1): a caller
    that previewed the effect passes ``expected_plan_fingerprint`` — the identity
    of the plan ``opening_plan`` produced for the facts it previewed. Inside this
    command's own serialized transaction the same plan is rebuilt from the
    checkpoint, bridges and superseded carries that actually stand, and a
    confirmation whose previewed plan no longer matches is refused with
    ``CutoverConflict`` before any reversal, replacement, bridge or carry-end
    correction is posted. The refusal is atomic: nothing is partly recorded, and
    the account's checkpoint, its bridges and its carries stay exactly as they
    were. An identical repeat of the checkpoint that already stands is still
    reported idempotently, before this guard runs.

    Which account this command runs on (C0 execution freshness): a guided
    confirmation also passes ``expected_source_identity`` — the account
    ownership, type, currency and ledger link identity its signed preview was
    produced against. The shared ``_require_previewed_source`` seam re-reads
    the account row and its ledger link inside this transaction, before this
    command charts, resolves the ledger account or posts anything, and refuses
    with ``CutoverConflict`` when the account changed after the preview (for
    example business to personal), leaving no chart, entry, posting, evidence
    or period-impact residue. The rest of the command then uses the freshly
    read row, never the caller's object."""
    if not isinstance(new_anchor_date, date):
        raise CutoverError("new_anchor_date must be a date.")
    if isinstance(new_closing_balance_cents, bool) or not isinstance(new_closing_balance_cents, int) or new_closing_balance_cents < 0:
        raise CutoverError("new_closing_balance_cents must be a non-negative integer cents.")
    if expected_revision is not None and (
        isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 1
    ):
        raise CutoverError("expected_revision must be a positive integer revision, or None.")
    if expected_plan_fingerprint is not None and (
        not isinstance(expected_plan_fingerprint, str) or not expected_plan_fingerprint.strip()
    ):
        raise CutoverError("expected_plan_fingerprint must be a preview plan fingerprint, or None.")
    if expected_source_identity is not None and not isinstance(expected_source_identity, dict):
        raise CutoverError("expected_source_identity must be a preview source identity, or None.")

    opening_key = _opening_event_key(account)
    checkpoint_ref = {
        "kind": "opening_checkpoint",
        "ref": source_ref["ref"] if isinstance(source_ref, dict) else str(source_ref),
        "account_id": account.pk,
        "closing_balance_cents": new_closing_balance_cents,
        "closing_date": new_anchor_date.isoformat(),
        "reviewer": reviewer,
    }
    try:
        with transaction.atomic(using=using):
            # C0 execution-freshness guard (shared seam): the previewed account
            # identity is enforced against the freshly read account row and its
            # ledger link before this command charts, resolves the ledger
            # account or posts anything; a post-preview account change refuses
            # with nothing written. From here on the fresh row is used.
            fresh_account = _require_previewed_source(
                expected_source_identity=expected_source_identity,
                account=account, using=using, command="reanchor",
            )
            if fresh_account is not None:
                account = fresh_account
            ledger.ensure_chart()
            ledger_account = _ledger_for_fa(account, using)
            if account.ownership != OWNERSHIP_BUSINESS or ledger_account is None:
                raise CutoverBlocked("Reanchor applies to a business-owned account with a ledger balance.")
            opening_equity = _opening_equity(using)
            # Read the checkpoint inside the write transaction: the revision this
            # command posts against is the one that is actually committed now.
            opening_record = _current_revision(opening_key, using)
            checkpoint = _checkpoint_facts(opening_record, account, using=using)
            if checkpoint is None:
                raise CutoverNotFound("There is no verified opening checkpoint to reanchor.")
            # Idempotency first: the same reviewed reanchor (same source reference,
            # closing balance and closing date on the current confirmed checkpoint)
            # must return the existing result instead of reversing or re-posting a
            # second time, even if the revision has since advanced.
            if _checkpoint_matches(checkpoint, checkpoint_ref):
                return ReanchorResult(
                    event_key=opening_key, revision=checkpoint["revision"],
                    entry_id=checkpoint["entry"].pk if checkpoint["entry"] is not None else None,
                    posting_record_id=opening_record.pk, created=False,
                    anchor_date=checkpoint["economic_date"],
                    closing_balance_cents=checkpoint["closing_balance_cents"],
                    has_journal=checkpoint["has_journal"],
                )
            # A stale confirmation is refused here, at the domain boundary, not
            # only in the view: the previewed checkpoint no longer stands.
            if expected_revision is not None and checkpoint["revision"] != expected_revision:
                raise CutoverConflict(
                    f"The verified opening checkpoint for {account.name} is now revision "
                    f"{checkpoint['revision']} ({checkpoint['closing_balance_cents']} cents on "
                    f"{checkpoint['economic_date']}, evidence "
                    f"{(checkpoint['source_ref'] or {}).get('ref')}), not the revision "
                    f"{expected_revision} this confirmation was previewed against. Another "
                    f"reviewed change was recorded in the meantime; preview again against the "
                    f"current checkpoint. Nothing was posted."
                )
            # Period safety (M4_004_TICKET.md / M4_005 review D2): the range this
            # reanchor affects is the old checkpoint date, the new anchor date and
            # every bridge date it is about to remove. A formally locked
            # reconciliation overlapping *either* end, or a bridge removal inside a
            # locked range, refuses the whole command before anything is posted.
            bridge_dispositions = _bridge_dispositions(ledger_account, new_anchor_date, using)
            carry_ends = _carry_end_dispositions(
                opening_key, ledger_account, checkpoint["entry"], new_anchor_date, using
            )
            bridges_to_remove = [
                (key, entry) for key, entry, _ref, relocate in bridge_dispositions if not relocate
            ]
            bridges_to_relocate = [
                (key, entry, ref) for key, entry, ref, relocate in bridge_dispositions if relocate
            ]
            # The previewed effect is enforced here, at the serialized domain
            # boundary (review finding U1): the plan rebuilt from the facts that
            # actually stand now must be the plan the preview showed. A checkpoint
            # that moved, a bridge that appeared or was corrected, a carry whose
            # active end changed, or an account whose ownership, type, currency or
            # ledger identity changed since the preview all change this fingerprint,
            # and the confirmation is refused before anything is posted.
            if expected_plan_fingerprint is not None:
                actual_fingerprint = _plan_fingerprint(
                    _opening_plan_payload(
                        account=account,
                        ledger_account=ledger_account,
                        opening_equity=opening_equity,
                        currency=currency,
                        new_anchor_date=new_anchor_date,
                        new_closing_balance_cents=new_closing_balance_cents,
                        reviewer=reviewer,
                        reason=reason,
                        source_ref=source_ref,
                        checkpoint=checkpoint,
                        bridge_dispositions=bridge_dispositions,
                        carry_ends=carry_ends,
                    )
                )
                if actual_fingerprint != expected_plan_fingerprint:
                    raise CutoverConflict(
                        f"The exact effect previewed for {account.name} no longer matches what "
                        f"the checkpoint, bridges and superseded carries that stand now would "
                        f"produce. Something was reviewed and recorded since this preview; "
                        f"preview again against the current state. Nothing was posted."
                    )
            # The zero-to-positive branch posts its opening here, so its planned
            # lines are part of the affected accounts; the reversal/replacement
            # branches report their own lines through the correction service.
            planned_lines = (
                _opening_lines(ledger_account, opening_equity, new_closing_balance_cents)
                if new_closing_balance_cents and checkpoint["entry"] is None
                else []
            )
            codes, _real_account_ids, date_from, date_to, reconciliations = _period_scope(
                ledger_account,
                [checkpoint["entry"]]
                + [entry for _key, entry, _ref, _r in bridge_dispositions]
                + [entry for _record, entry, _lines, _on in carry_ends],
                [checkpoint["economic_date"], new_anchor_date]
                + [entry.economic_date for _key, entry, _ref, _r in bridge_dispositions]
                + [entry.economic_date for _record, entry, _lines, _on in carry_ends]
                + [on for _record, _entry, _lines, on in carry_ends],
                using,
                planned_lines=planned_lines,
            )
            _refuse_locked_periods(reconciliations, "reanchor")
            # A linked reversal never predates the entry it reverses. When the
            # superseded checkpoint is dated *after* the new anchor, its reversal
            # stands at its own economic date and the reviewed replacement stands
            # at the newly verified anchor date; otherwise both stand at the new
            # anchor date, the accepted generic behavior. A superseded checkpoint
            # dated *before* the new anchor keeps its verified balance live right up
            # to the date that replaces it: the ledger never asserts a balance the
            # owner did not verify, and never leaves a superseded balance standing
            # past the new checkpoint (see ``_carry_end_dispositions``, which moves
            # exactly those carries).
            opening_reversal_date = (
                max(checkpoint["entry"].economic_date, new_anchor_date)
                if checkpoint["entry"] is not None
                else new_anchor_date
            )
            # A superseded carry this new checkpoint date now falls inside is ended
            # where it has to end, before the new checkpoint posts: the carry end is
            # reversed at its own economic date and replaced by the same lines at the
            # date the carry must stop contributing, through the same auditable
            # correction service and the same reviewed evidence as the reanchor.
            for carry_record, carry_entry, carry_lines, carry_end_date in carry_ends:
                corrections.reverse_and_replace(
                    opening_key,
                    target_revision=carry_record.revision,
                    replacement_lines=carry_lines,
                    actor=reviewer,
                    reason=reason,
                    economic_date=carry_end_date,
                    reversal_economic_date=carry_entry.economic_date,
                    currency=currency,
                    source_refs=[checkpoint_ref],
                    using=using,
                )
            if new_closing_balance_cents == 0 and checkpoint["entry"] is None:
                # Zero verified balance re-verified as zero: nothing to reverse and
                # nothing to invent, so the new checkpoint is a further no-post
                # revision of the same stable opening event.
                posting.post_event(
                    event_key=opening_key,
                    revision=_next_revision(opening_key, using),
                    currency=currency,
                    economic_date=new_anchor_date,
                    actor=reviewer,
                    reason=reason,
                    lines=[],
                    source_refs=[checkpoint_ref],
                    entry_type=JOURNAL_ENTRY_OPENING,
                    confirmed=True,
                    no_business_posting=True,
                    using=using,
                )
            elif new_closing_balance_cents == 0:
                # The posted opening is explicitly reversed; the verified zero
                # balance stands as an explicit no-post decision at the next
                # revision, through the same auditable correction service.
                corrections.reverse_to_no_post(
                    opening_key,
                    target_revision=checkpoint["revision"],
                    actor=reviewer,
                    reason=reason,
                    economic_date=new_anchor_date,
                    reversal_economic_date=opening_reversal_date,
                    currency=currency,
                    source_refs=[checkpoint_ref],
                    using=using,
                )
            elif checkpoint["entry"] is None:
                # A verified zero-balance checkpoint re-verified with a real balance:
                # there is no journal to reverse, so the new balance-only opening
                # position posts at the next revision of the same event.
                posting.post_event(
                    event_key=opening_key,
                    revision=_next_revision(opening_key, using),
                    currency=currency,
                    economic_date=new_anchor_date,
                    actor=reviewer,
                    reason=reason,
                    lines=_opening_lines(ledger_account, opening_equity, new_closing_balance_cents),
                    source_refs=[checkpoint_ref],
                    entry_type=JOURNAL_ENTRY_OPENING,
                    confirmed=True,
                    using=using,
                )
            else:
                corrections.reverse_and_replace(
                    opening_key,
                    target_revision=checkpoint["revision"],
                    replacement_lines=_opening_lines(ledger_account, opening_equity, new_closing_balance_cents),
                    actor=reviewer,
                    reason=reason,
                    economic_date=new_anchor_date,
                    reversal_economic_date=opening_reversal_date,
                    currency=currency,
                    source_refs=[checkpoint_ref],
                    using=using,
                )
            for bridge_event_key, active_bridge in bridges_to_remove:
                _reverse_only(
                    bridge_event_key, active_bridge, reviewer,
                    "bridge removed by reanchor", active_bridge.economic_date, currency, using,
                )
            for bridge_event_key, active_bridge, bridge_ref in bridges_to_relocate:
                _reverse_only(
                    bridge_event_key, active_bridge, reviewer,
                    "bridge relocated by reanchor", active_bridge.economic_date, currency, using,
                )
                _relocate_bridge(
                    bridge_event_key, active_bridge, bridge_ref, ledger_account,
                    opening_equity, new_anchor_date, reviewer,
                    "opening bridge relocated by reanchor", currency, using,
                )
            # The current confirmed checkpoint of the opening lineage, resolved from
            # preserved metadata so a verified zero balance is reported too.
            latest = _current_revision(opening_key, using)
            current = _checkpoint_facts(latest, account, using=using)
            if current is None:
                raise CutoverError(
                    "The reanchor did not leave a verified opening checkpoint; "
                    "nothing was committed."
                )
            # The affected account/date span is recorded for every branch, including
            # the two that post without a reversal, and the reconciled periods it
            # covers move to Needs Recheck with their prior review retained. Where
            # the reversal/replacement service already recorded the impact for this
            # revision, the record stands as it was written there: one impact per
            # command, never a second one for the same checkpoint revision.
            corrections._record_impact(
                opening_key, latest.revision, "reanchor", reviewer, reason,
                codes, date_from, date_to, using,
            )
            corrections._mark_recheck(reconciliations, using)
    except IntegrityError as exc:
        if not _is_revision_identity_collision(exc):
            # An unrelated integrity failure — an immutability trigger, a foreign key,
            # some other unique constraint — is not a concurrency conflict. It is
            # reported as what it is instead of being relabelled as a race.
            raise
        replayed = _replayed_checkpoint(opening_key, account, checkpoint_ref, using)
        if replayed is not None:
            # The revision this command wanted already stands with exactly these
            # reviewed facts, so the honest answer is the checkpoint that stands:
            # nothing was created and there is nothing to review again.
            return replayed
        raise CutoverConflict(
            f"Another reviewed cutover command claimed {opening_key} at the same checkpoint "
            f"revision with different facts. Only one checkpoint revision was recorded; "
            f"preview again against the current checkpoint. Nothing else was posted."
        ) from exc
    except OperationalError as exc:
        if not _is_serialization_conflict(exc):
            raise
        replayed = _replayed_checkpoint(opening_key, account, checkpoint_ref, using)
        if replayed is not None:
            return replayed
        raise CutoverConflict(
            f"A competing reviewed change committed against {account.name}'s opening "
            f"checkpoint while this command was running. The database refused this stale "
            f"write, so nothing was posted; preview again against the current checkpoint."
        ) from exc
    # Honest reporting of what this command did: it created a new checkpoint revision
    # only when the checkpoint that now stands is a later revision than the one it read
    # inside its own transaction. A posting whose identity was already taken leaves the
    # revision where it was, and is reported that way.
    return ReanchorResult(
        event_key=opening_key, revision=current["revision"],
        entry_id=current["entry"].pk if current["entry"] is not None else None,
        posting_record_id=latest.pk, created=current["revision"] != checkpoint["revision"],
        anchor_date=current["economic_date"],
        closing_balance_cents=current["closing_balance_cents"],
        has_journal=current["has_journal"],
    )


def inspect_journal(*, account=None, date_from=None, date_to=None, using="default"):
    """Read-only readable journal: economic date, recorded time, description,
    debit/credit lines, source references and correction/reversal links. Opening
    and bridge entries are labeled balance-only, and so is every linked
    correction or reversal of one (see ``balance_only_lineage``). Read-only in the
    strict sense (review finding U5): it never ensures the chart, so opening the
    journal for an account that has no ledger account yet creates no rows."""
    entries = JournalEntry.objects.using(using).all()
    if account is not None:
        ledger_account = _linked_ledger_account(account, using)
        if ledger_account is None:
            return []
        entries = entries.filter(lines__account_id=ledger_account.pk)
    if date_from is not None:
        entries = entries.filter(economic_date__gte=date_from)
    if date_to is not None:
        entries = entries.filter(economic_date__lte=date_to)
    entries = entries.prefetch_related("lines__account").order_by("economic_date", "id")
    lineage = balance_only_lineage(using=using)
    seen = []
    for entry in entries:
        if entry.pk in seen:
            continue
        seen.append(entry.pk)
        lines = [
            {
                "code": line.account.code,
                "label": line.account.label,
                "direction": line.direction,
                "amount_cents": line.amount_cents,
            }
            for line in entry.lines.all()
        ]
        yield {
            "entry_id": entry.pk,
            "entry_type": entry.entry_type,
            "balance_only": entry.pk in lineage,
            "balance_only_root_type": lineage[entry.pk]["root_type"] if entry.pk in lineage else None,
            "balance_only_root_entry_id": lineage[entry.pk]["root_entry_id"] if entry.pk in lineage else None,
            "balance_only_is_root": lineage[entry.pk]["is_root"] if entry.pk in lineage else False,
            "economic_date": entry.economic_date,
            "recorded_at": entry.recorded_at,
            "actor": entry.actor,
            "description": entry.reason,
            "source_refs": entry.source_refs,
            "lines": lines,
            "reverses_id": entry.reverses_id,
            "replaces_id": entry.replaces_id,
            "reversed_by_ids": [e.pk for e in entry.reversed_by.all()],
            "replaced_by_ids": [e.pk for e in entry.replaced_by.all()],
        }


def trial_balance(*, using="default"):
    """Control-total / trial-balance diagnostic proving ledger integrity.

    Reports per-account debit and credit totals and net, proves debits equal
    credits overall, and separates operating income/expense from balance-only
    entries — opening and bridge positions, and any linked correction or reversal
    of one (which are excluded from income/expense totals). Read-only: like
    ``inspect_journal`` it never ensures the chart (review finding U5)."""
    from django.db.models import Sum

    accounts = {}
    for line in JournalLine.objects.using(using).select_related("account", "entry"):
        account = line.account
        row = accounts.setdefault(
            account.code,
            {
                "code": account.code,
                "label": account.label,
                "category": account.category,
                "role": account.role,
                "debit_total": 0,
                "credit_total": 0,
            },
        )
        if line.direction == JOURNAL_DIRECTION_DEBIT:
            row["debit_total"] += line.amount_cents
        else:
            row["credit_total"] += line.amount_cents
        row["net"] = row["debit_total"] - row["credit_total"]

    total_debit = sum(r["debit_total"] for r in accounts.values())
    total_credit = sum(r["credit_total"] for r in accounts.values())

    income_net = 0
    expense_net = 0
    lineage = balance_only_lineage(using=using)
    for line in JournalLine.objects.using(using).select_related("account", "entry"):
        if line.entry_id in lineage:
            continue  # balance-only chain: opening, bridge, or a linked correction/reversal of one
        category = line.account.category
        signed = line.amount_cents if line.direction == JOURNAL_DIRECTION_CREDIT else -line.amount_cents
        if category == LEDGER_CATEGORY_INCOME:
            income_net += signed
        elif category == LEDGER_CATEGORY_EXPENSE:
            expense_net += -signed  # expense debit increases expense
    balance_only_count = len(lineage)
    return {
        "accounts": sorted(accounts.values(), key=lambda r: r["code"]),
        "total_debit": total_debit,
        "total_credit": total_credit,
        "balanced": total_debit == total_credit,
        "income_net_cents": income_net,
        "expense_net_cents": expense_net,
        "balance_only_entry_count": balance_only_count,
    }
