"""M6-004 correction slice: preview and confirm a reviewed correction of one
already-posted historical expense, atomically.

Controlling contracts: ``M6_004_TICKET.md`` and its closing note (reuse the
guided backfill write boundary; never browser-supplied journal lines),
``M6_PROGRESS.md`` (the outstanding M6-004 correction gap: ``HistoricalBatchCorrection``
is payment-keyed, so the durable expense item had no correction command),
``M0_POSTING_RULES.md`` rules 2/5/7, ``M0_ACCOUNTING_CONTRACT.md`` ("Two scopes,
one source event"), ``M0_CUTOVER_CONTRACT.md`` (backfill, bridges, checkpoint
preservation), and the accepted M5-004 forward-correction guards this seam
inherits (refund capacity, category pinned by recorded business refunds, issued
billing conflict, locked-period refusal).

What this seam owns
-------------------
``prepare_historical_expense_correction(item_id, *, request_id, classification,
business_cents, personal_cents, expense_ledger_id, reason)``
    Read-only. It reports exactly what one confirmation would do: the item's
    recorded facts (the newest durable expense correction if one stands,
    otherwise the batch's accepted expense review), the proposed corrected
    category and exact business/personal split, the reversal and replacement
    journal lines (built by the same pure builder the accepted M5 review confirms
    from), the opening-bridge recomputation that keeps the verified anchor
    balance unchanged, the overlapping reconciliation rows and whether any
    reconciled period will move to Needs Recheck, and a salted-HMAC digest
    binding all of it. It writes nothing: no correction row, no posting, no
    bridge, no chart row, no period mark.

``confirm_historical_expense_correction(item_id, ..., request_id, reviewer,
reason, expected_digest, reviewed_on=None)``
    One signed atomic command. It re-reads every effect-determining fact,
    rebuilds the plan, and refuses a stale or mismatched preview before any
    write. Then, inside one transaction and in this order, it claims the durable
    correction row (``HistoricalExpenseCorrection``, replay-safe on
    ``request_id`` and on the confirmed signature), corrects the event and its
    linked bridge through the canonical ``ledger_cutover.correct_backfill_event``
    command — the same auditable reversal/replacement boundary the guided receipt
    backfill corrections use, at the current revision's economic date and with
    the bridge recomputed against the verified anchor — attaches the correction's
    own lineage (the register csv_row, the reviewed batch key, the correction
    request) to the replacement revision through ``posting.link_evidence``, and
    fills the correction row's posting links from the committed chain. A late
    failure rolls the whole unit back: no partial correction row, reversal,
    replacement, bridge revision, evidence link or period mark survives. An
    exact replay of a confirmed request id or confirmed signature returns the
    stored correction and posts nothing new. The reviewer who confirmed a
    correction is part of that recorded identity: a replay is recognized only for
    the same normalized reviewer, so the same request id and the same rest of the
    payload submitted by a different reviewer is refused as a different reviewed
    decision. The reviewed date is part of the identity the same way when the
    caller asserts one — an explicitly supplied ``reviewed_on`` must be the date
    the first confirmation recorded, while a retry that omits ``reviewed_on``
    replays whatever date that first confirmation generated, even on a later day.

What a historical expense correction may change is exactly the reviewed category
and the exact business/personal split. The funding account, the economic date and
the gross are the durable item's own recorded facts: a correction that would move
funding or the date is refused with a named reason instead of being routed
somewhere else. The original batch item, its expense review, its capture, its
statement rows and its original posting stay exactly as they were; the auditable
history is appended, never overwritten.

Refusals (each with its own named reason, nothing changed):
- the anchor the batch was confirmed against moved or was reanchored (the current
  checkpoint revision, closing date or closing balance no longer matches the
  batch's preserved anchor facts), or the checkpoint was removed;
- the item's posting chain or opening bridge no longer stands as recorded;
- a formally locked reconciliation range covers the event date or the anchor date
  (M4-PERIOD-001 stays OPEN — a locked period is refused here, never adjusted);
- recorded vendor refunds would be left unsupported by the corrected split, or a
  recorded business refund pins the expense category while it stands;
- already-issued client billing rests on the recorded business part the split
  change would re-split;
- the corrected facts already match the recorded facts (nothing to correct);
- the split does not add up to the recorded gross, the category is unusable, or a
  funding/date change is asked for — funding and date changes belong to no
  historical route this slice offers.

The accepted M5 forward correction keeps its own pre-anchor guard intact and is
never used here: this seam calls ``ledger_cutover.correct_backfill_event``
directly, the same command the guided receipt backfill corrections use. Money is
integer cents. The event key, revision, journal lines, bridge lines, anchor date
and anchor balance are derived from the durable item and the canonical checkpoint
state, never supplied by a caller.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import date
from time import sleep
from typing import Optional

from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Sum
from django.utils.crypto import constant_time_compare, salted_hmac

from . import (
    db_conflicts,
    expense_review,
    ledger_corrections as corrections,
    ledger_cutover as cv,
    ledger_mapping as lm,
    posting,
    statement_classification as forward,
    statement_historical_expense as hx,
)
from .models import (
    EXPENSE_CLASS_BUSINESS,
    EXPENSE_CLASS_MIXED,
    EXPENSE_CLASS_PERSONAL,
    RECONCILIATION_RECONCILED,
    ExpenseRefund,
    ExpenseReview,
    FinancialAccount,
    HistoricalBackfillBatch,
    HistoricalExpenseBatchItem,
    HistoricalExpenseCorrection,
    JOURNAL_DIRECTION_CREDIT,
    JOURNAL_DIRECTION_DEBIT,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    PostingRecord,
)

PERIOD = "default"
DIGEST_SALT = "hist-exp-correction"
MAX_CONFIRM_ATTEMPTS = 3
HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
VALID_CLASSIFICATIONS = (EXPENSE_CLASS_BUSINESS, EXPENSE_CLASS_PERSONAL, EXPENSE_CLASS_MIXED)

#: Evidence kind the correction itself attaches to the replacement revision, so
#: the durable event explains every reviewed command that shaped its chain.
CORRECTION_SOURCE_KIND = "historical_expense_correction"


class HistoricalExpenseCorrectionError(Exception):
    """Base for the reviewed historical-expense correction seam."""


class HistoricalExpenseCorrectionUnresolved(HistoricalExpenseCorrectionError):
    """Required reviewed facts are missing; nothing is inferred."""


class HistoricalExpenseCorrectionBlocked(HistoricalExpenseCorrectionError):
    """A recorded fact (anchor, refund, billing, lock, chain) refuses this correction."""


class HistoricalExpenseCorrectionStale(HistoricalExpenseCorrectionError):
    """The books moved since the preview was shown; confirm against the current preview."""


class HistoricalExpenseCorrectionConflict(HistoricalExpenseCorrectionError):
    """A competing correction or a replay with different facts."""


@dataclass
class HistoricalExpenseCorrectionPlan:
    """What confirming one historical expense correction would do, read-only."""

    item: HistoricalExpenseBatchItem
    batch: HistoricalBackfillBatch
    review: ExpenseReview
    request_id: uuid.UUID
    target_posting: PostingRecord
    current: dict
    funding_account: FinancialAccount
    funding_ledger: LedgerAccount
    classification: str
    business_cents: int
    personal_cents: int
    expense_ledger: Optional[LedgerAccount]
    amount_cents: int
    economic_date: date
    currency: str
    reversal_lines: tuple
    replacement_lines: tuple
    accounts: tuple
    account_codes: tuple
    bridge_before: Optional[dict]
    bridge_after: Optional[dict]
    checkpoint: dict
    batch_anchor: dict
    period_from: date
    period_to: date
    reconciliations: tuple
    needs_recheck: bool
    refunded_cents: tuple
    remaining_cents: tuple
    billing_conflict: Optional[str]
    reason: str
    digest: str


# --- shared read helpers -------------------------------------------------------


def _iso(value):
    if isinstance(value, date):
        return value.isoformat()
    return value


def _signed_lines(lines):
    return sorted((line["code"], line["direction"], line["amount_cents"])
                  for line in lines)


def _line_facts(lines):
    if not lines:
        return []
    codes = {account.pk: account.code for account in LedgerAccount.objects.filter(
        pk__in={line.account_id for line in lines})}
    return [{"code": codes.get(line.account_id, f"ledger-account-{line.account_id}"),
             "direction": line.direction, "amount_cents": line.amount_cents,
             "currency": line.currency, "memo": line.memo} for line in lines]


def _json_lines(lines) -> list:
    """`_signed_lines` in JSON-native form: lists of lists, never tuples, so the
    durable ``reviewed_facts`` block reads back exactly as it was written."""
    return [list(row) for row in _signed_lines(lines)]


def _entry_line_facts(entry):
    return [
        {"account_id": line.account_id, "direction": line.direction,
         "amount_cents": line.amount_cents, "currency": line.currency}
        for line in entry.lines.all()
    ]


def _net_on(ledger_account, lines):
    net = 0
    for raw in lines:
        if raw["account_id"] != ledger_account.pk:
            continue
        net += (raw["amount_cents"] if raw["direction"] == JOURNAL_DIRECTION_DEBIT
                else -raw["amount_cents"])
    return net


def _current_backfill_revision(event_key, using=PERIOD):
    return (
        PostingRecord.objects.using(using)
        .filter(event_key=event_key)
        .select_related("entry")
        .order_by("-revision")
        .first()
    )


def _current_basis(item) -> dict:
    """The expense's currently recorded decision: the newest durable historical
    expense correction if one stands, otherwise the batch's accepted review."""
    latest = (
        HistoricalExpenseCorrection.objects
        .filter(item=item)
        .order_by("-revision", "-pk")
        .first()
    )
    if latest is not None:
        return {
            "kind": "correction",
            "row": latest,
            "classification": latest.classification,
            "business_cents": latest.business_cents,
            "personal_cents": latest.personal_cents,
            "expense_ledger": latest.expense_ledger,
        }
    review = item.expense_review
    return {
        "kind": "review",
        "row": review,
        "classification": review.classification,
        "business_cents": review.business_cents,
        "personal_cents": review.personal_cents,
        "expense_ledger": review.expense_ledger,
    }


def _refund_capacity(item, current) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    """Recorded refund cents (total, business, personal) already offsetting this
    historical expense, and the cents still unrefunded against the recorded basis
    — the same guard the accepted M5 forward correction applies."""
    totals = ExpenseRefund.objects.filter(review_id=item.expense_review_id).aggregate(
        amount=Sum("amount_cents"), business=Sum("business_cents"),
        personal=Sum("personal_cents"),
    )
    refunded = (totals["amount"] or 0, totals["business"] or 0, totals["personal"] or 0)
    remaining = (
        item.amount_cents - refunded[0],
        current["business_cents"] - refunded[1],
        current["personal_cents"] - refunded[2],
    )
    return refunded, remaining


def _billing_conflict(item, proposed_business_cents: int, current_business_cents: int):
    """Issued or historical billing this correction would re-split, or ``None``.

    The same guard the accepted M5 forward correction applies: reversing the
    expense an issued invoice recovers on, and posting a different business
    amount, would silently change what that invoice recovers. Issued invoices,
    their PDFs and receivables history are never adjusted here, so the conflict
    is named and the correction stays unconfirmed.
    """
    purchase = item.expense_review.capture.linked_purchase
    if purchase is None or proposed_business_cents == current_business_cents:
        return None
    billed = purchase.allocations.exists()
    historical = purchase.legacy_invoices.exists()
    if not (billed or historical):
        return None
    whose = (
        "a draft or final invoice already bills it on"
        if billed
        else "historical invoice records name it"
    )
    return (
        f"Client purchase #{purchase.pk} ({whose}), so the {current_business_cents} "
        f"cents already recorded as a business expense is what issued billing "
        f"recovers. Changing the business part to {proposed_business_cents} cents "
        "would silently adjust what that invoice recovers, and issued invoices, "
        "their PDFs and receivables history are never adjusted by a historical "
        "expense correction. Resolve the client billing through the client credit "
        "and refund workflow first; this correction stays unconfirmed."
    )


# --- the read-only plan ---------------------------------------------------------


def prepare_historical_expense_correction(
    item_id,
    *,
    request_id,
    classification,
    business_cents,
    personal_cents,
    expense_ledger_id,
    reason,
) -> HistoricalExpenseCorrectionPlan:
    """Build the read-only correction preview for one request id. Writes nothing.

    The confirmation must carry the same ``request_id`` and ``plan.digest`` this
    preview returns: the digest binds the request id to the exact facts the preview
    promised, so a preview cannot be confirmed against a book that has moved or
    under a changed split. The reviewer is not part of the previewed facts — the
    preview is a read of the books, not a decision — so the reviewer is bound to the
    durable identity by the confirmation instead (see ``_replay_or_conflict``).
    """
    return _build_correction_plan(
        item_id, request_id=request_id, classification=classification,
        business_cents=business_cents, personal_cents=personal_cents,
        expense_ledger_id=expense_ledger_id, reason=reason,
    )


def _build_correction_plan(
    item_id,
    *,
    request_id,
    classification,
    business_cents,
    personal_cents,
    expense_ledger_id,
    reason,
) -> HistoricalExpenseCorrectionPlan:
    try:
        request_id = uuid.UUID(str(request_id))
    except (ValueError, TypeError) as exc:
        raise HistoricalExpenseCorrectionUnresolved(
            f"request_id {request_id!r} is not a valid UUID.") from exc
    if classification not in VALID_CLASSIFICATIONS:
        raise HistoricalExpenseCorrectionUnresolved(
            "Classification must be one of: " + ", ".join(VALID_CLASSIFICATIONS) + "."
        )
    reason = (reason or "").strip()
    if not reason:
        raise HistoricalExpenseCorrectionUnresolved(
            "Record why this correction is needed before previewing it."
        )

    item = (
        HistoricalExpenseBatchItem.objects
        .select_related("batch", "batch__account", "movement", "movement__account",
                       "expense_review", "expense_review__capture",
                       "expense_review__expense_ledger")
        .filter(pk=item_id).first()
    )
    if item is None:
        raise HistoricalExpenseCorrectionUnresolved(
            f"Historical expense item {item_id} does not exist. A correction names a "
            "durable reviewed batch item, never a caller's guess at one."
        )
    batch = item.batch
    review = item.expense_review
    capture = review.capture
    account = batch.account
    if account.pk != item.movement.account_id:
        raise HistoricalExpenseCorrectionBlocked(
            "The item's register movement no longer sits on the account its reviewed "
            "batch confirmed against; re-read the batch history before correcting it."
        )
    if account.ownership != OWNERSHIP_BUSINESS:
        raise HistoricalExpenseCorrectionBlocked(
            f"{account.name} is a {account.ownership}-ownership account: the reviewed "
            "historical bridge and its correction exist for a business-owned account "
            "with a verified opening checkpoint."
        )

    # The funding account and the economic date are the item's recorded facts: a
    # historical expense correction changes the category and the split, nothing
    # else. Funding and date changes belong to no route this slice offers.
    funding_account = account
    economic_date = item.economic_date
    current = _current_basis(item)

    # The correction targets the newest revision of the item's own event identity.
    target = _current_backfill_revision(item.event_key)
    if target is None:
        raise HistoricalExpenseCorrectionBlocked(
            f"The posting chain for {item.event_key} no longer exists; the durable "
            "item cannot be corrected against a posting that is gone."
        )
    if target.entry is None:
        raise HistoricalExpenseCorrectionBlocked(
            f"Event {item.event_key} revision {target.revision} is an explicit "
            "no-post decision: a posted historical expense is corrected against the "
            "posted revision that stands, not against a removal."
        )
    if target.entry.replaced_by.exists():
        raise HistoricalExpenseCorrectionStale(
            f"Event {item.event_key} revision {target.revision} already has a linked "
            "correction; re-read the current revision and preview again."
        )
    if target.entry.economic_date != economic_date:
        raise HistoricalExpenseCorrectionBlocked(
            f"The revision that stands for {item.event_key} is dated "
            f"{target.entry.economic_date}, not the item's recorded {economic_date}: "
            "the chain no longer matches the durable item, so this preview is refused."
        )

    # The verified anchor the batch was confirmed against must still stand, fact
    # for fact. A reanchor, a moved balance or a removed checkpoint is named, and
    # the correction stays unconfirmed: its bridge was balanced against that exact
    # anchor, and silently rebalancing against a different one is not this seam's
    # decision.
    checkpoint = cv.current_checkpoint_state(account, using=PERIOD)
    batch_anchor = {
        "anchor_date": _iso(batch.anchor_date),
        "closing_balance_cents": batch.anchor_balance_cents,
        "revision": batch.anchor_revision,
        "source_ref": batch.anchor_source_ref,
    }
    if checkpoint is None or not checkpoint["is_checkpoint"] \
            or checkpoint["closing_date"] is None:
        raise HistoricalExpenseCorrectionBlocked(
            f"{account.name} no longer has a verified opening checkpoint: the batch's "
            "bridge was confirmed against the anchor recorded on the batch row, and a "
            "correction cannot rebalance it against a checkpoint that is gone. Reanchor "
            "through the reviewed opening path first; this correction stays unconfirmed."
        )
    anchor_date = checkpoint["closing_date"]
    if isinstance(anchor_date, str):
        anchor_date = date.fromisoformat(anchor_date)
    if (checkpoint["revision"] != batch.anchor_revision
            or anchor_date != batch.anchor_date
            or checkpoint["closing_balance_cents"] != batch.anchor_balance_cents):
        raise HistoricalExpenseCorrectionBlocked(
            f"The verified opening anchor of {account.name} has moved since batch "
            f"{batch.batch_key} was confirmed (batch anchor: revision "
            f"{batch.anchor_revision} closing {batch.anchor_date} at "
            f"{batch.anchor_balance_cents} cents; current checkpoint: revision "
            f"{checkpoint['revision']} closing {anchor_date} at "
            f"{checkpoint['closing_balance_cents']} cents). This item's bridge was "
            "balanced against the anchor the batch preserved; correct it only after "
            "reviewing what the reanchor did to this batch's bridges."
        )

    # The item's own bridge must still stand as recorded.
    bridge_key = cv._bridge_event_key(item.event_key)
    bridge_record = _current_backfill_revision(bridge_key)
    if bridge_record is None or bridge_record.entry is None:
        raise HistoricalExpenseCorrectionBlocked(
            f"The opening bridge for {item.event_key} no longer stands as a posted "
            "revision; the durable item cannot be corrected against a bridge that is "
            "gone or already removed."
        )

    # Split and category validation, through the accepted M5 validators against the
    # durable capture the batch confirmation wrote.
    try:
        expense_review._validate_split(capture, classification, business_cents, personal_cents)
    except expense_review.ExpenseReviewError as exc:
        if business_cents + personal_cents != item.amount_cents:
            raise HistoricalExpenseCorrectionError(
                f"A correction changes the split, not the total: this historical "
                f"expense is recorded as {item.amount_cents} cents, and "
                f"{business_cents} + {personal_cents} cents does not match it."
            ) from exc
        raise HistoricalExpenseCorrectionError(str(exc)) from exc
    try:
        expense_review._validate_funding_account(funding_account, capture)
    except expense_review.ExpenseReviewError as exc:
        raise HistoricalExpenseCorrectionBlocked(str(exc)) from exc
    expense_ledger = (
        None if expense_ledger_id is None
        else LedgerAccount.objects.filter(pk=expense_ledger_id).first()
    )
    if expense_ledger_id is not None and expense_ledger is None:
        raise HistoricalExpenseCorrectionUnresolved(
            f"Expense ledger account {expense_ledger_id} does not exist."
        )
    try:
        expense_review._validate_expense_ledger(expense_ledger, capture, business_cents)
    except expense_review.ExpenseReviewError as exc:
        raise HistoricalExpenseCorrectionError(str(exc)) from exc

    current_ledger_id = current["expense_ledger"].pk if current["expense_ledger"] else None
    if (
        classification == current["classification"]
        and business_cents == current["business_cents"]
        and personal_cents == current["personal_cents"]
        and (expense_ledger.pk if expense_ledger else None) == current_ledger_id
    ):
        raise HistoricalExpenseCorrectionError(
            "Nothing to correct: the proposed classification, split and category "
            "already match the recorded facts of this historical expense."
        )

    # Recorded refunds and issued billing are authoritative prior history — the
    # same guards the accepted M5 forward correction applies.
    refunded, remaining = _refund_capacity(item, current)
    if business_cents < refunded[1] or personal_cents < refunded[2]:
        raise HistoricalExpenseCorrectionBlocked(
            f"This historical expense already has {refunded[1]} cents of recorded "
            f"business refunds and {refunded[2]} cents of recorded personal refunds "
            f"against it. A corrected split of {business_cents} business and "
            f"{personal_cents} personal cents would leave those recorded refunds "
            "unsupported. Correct the recorded refunds first, through their own "
            "reviewed correction; this correction stays unconfirmed."
        )
    if refunded[1] > 0 and (expense_ledger.pk if expense_ledger else None) != current_ledger_id:
        recorded_into = (
            f"{current['expense_ledger'].label} ({current['expense_ledger'].code})"
            if current["expense_ledger"] is not None else "no expense category"
        )
        moved_to = (
            f"{expense_ledger.label} ({expense_ledger.code})"
            if expense_ledger is not None else "no expense category"
        )
        raise HistoricalExpenseCorrectionBlocked(
            f"This historical expense has {refunded[1]} cents of recorded vendor "
            f"refunds credited to {recorded_into} through their business part. "
            f"Changing the expense category to {moved_to} would move the whole charge "
            "to the new category while those recorded refunds stayed credited against "
            "the original one. Resolve the recorded refunds first, through their own "
            "reviewed correction; this correction stays unconfirmed."
        )
    billing_conflict = _billing_conflict(item, business_cents, current["business_cents"])
    if billing_conflict is not None:
        raise HistoricalExpenseCorrectionBlocked(billing_conflict)

    # The replacement lines are built by the same pure builder the accepted
    # historical confirmation used, against the item's own already-linked funding
    # ledger: the preview reads the chart link as it stands and never creates one.
    try:
        funding_ledger = forward._funding_ledger(account)
    except forward.StatementClassificationReviewBlocked as exc:
        raise HistoricalExpenseCorrectionBlocked(str(exc)) from exc
    try:
        built = lm.expense_purchase_lines(
            funding_account=funding_account,
            expense_ledger_code=expense_ledger.code if expense_ledger is not None else None,
            business_cents=business_cents,
            personal_cents=personal_cents,
            currency=item.currency,
            funding_ledger_resolver=lambda _account: funding_ledger,
        )
    except lm.MappingError as exc:
        raise HistoricalExpenseCorrectionBlocked(
            f"the accepted expense mapping refuses this corrected split: {exc}"
        ) from exc
    replacement_lines = tuple(built)
    replacement_dicts = [
        {"account_id": line.account_id, "direction": line.direction,
         "amount_cents": line.amount_cents, "currency": line.currency,
         "memo": line.memo}
        for line in replacement_lines
    ]
    try:
        posting._validate_lines(list(replacement_lines), item.currency, PERIOD)
    except posting.PostingError as exc:
        raise HistoricalExpenseCorrectionError(str(exc)) from exc

    reversal_lines = tuple(corrections._mirror_lines(target.entry))
    codes, statement_account_ids, period_from, period_to = corrections._affected_scope(
        target.entry, replacement_dicts, economic_date, PERIOD,
        reversal_economic_date=economic_date,
    )
    # The bridge correction lands at the anchor date too; consult it as well.
    period_to = max(period_to, anchor_date)
    real_account_ids = sorted(set(statement_account_ids) | {account.pk})
    reconciliations = tuple(
        corrections._overlapping_reconciliations(real_account_ids, period_from, period_to, PERIOD)
    )
    try:
        corrections._refuse_locked_periods(list(reconciliations))
    except corrections.LedgerCorrectionBlocked as exc:
        raise HistoricalExpenseCorrectionBlocked(str(exc)) from exc
    needs_recheck = any(
        reconciliation.status == RECONCILIATION_RECONCILED for reconciliation in reconciliations
    )

    # The bridge the canonical command will recompute, previewed with the
    # canonical sign so the previewed bridge *is* the executed one. The bridge
    # net is the funding account's net across the *event* lines — the same
    # computation ``correct_backfill_event`` performs on the replacement lines —
    # so the before/after comparison is event-net to event-net. The gross is
    # unchanged, so for a business-funded historical expense the bridge net —
    # and with it the verified anchor balance — is preserved exactly; the
    # preview shows that rather than asserting it.
    bridge_before_net = _net_on(funding_ledger, _entry_line_facts(target.entry))
    bridge_after_net = cv._anchor_net(funding_ledger, replacement_dicts)
    bridge_before = (
        {"economic_date": _iso(bridge_record.entry.economic_date),
         "lines": hx._bridge_preview(funding_ledger.code, bridge_before_net)}
        if bridge_before_net != 0 else None
    )
    bridge_after = (
        {"economic_date": _iso(anchor_date),
         "lines": hx._bridge_preview(funding_ledger.code, bridge_after_net)}
        if bridge_after_net != 0 else None
    )
    if bridge_after_net != bridge_before_net:
        raise HistoricalExpenseCorrectionBlocked(
            f"The corrected lines move the anchor account by {bridge_after_net} cents "
            f"where the recorded event moved it by {bridge_before_net} cents: a "
            "historical expense correction must keep the verified anchor balance "
            "unchanged. This is the named boundary this seam refuses rather than "
            "rebalancing the anchor."
        )

    account_ids = {line.account_id for line in replacement_lines}
    account_ids.update(line["account_id"] for line in reversal_lines)
    accounts = tuple(LedgerAccount.objects.filter(pk__in=account_ids).order_by("code"))

    digest = _preview_digest(
        item=item, batch=batch, review=review, current=current, target=target,
        request_id=request_id, classification=classification,
        funding_account=funding_account, expense_ledger=expense_ledger,
        business_cents=business_cents, personal_cents=personal_cents,
        economic_date=economic_date, reversal_lines=reversal_lines,
        replacement_lines=replacement_dicts, accounts=accounts, codes=codes,
        period_from=period_from, period_to=period_to, reconciliations=reconciliations,
        checkpoint=checkpoint, anchor_date=anchor_date, batch_anchor=batch_anchor,
        bridge_before=bridge_before, bridge_after=bridge_after,
        refunded=refunded, remaining=remaining, reason=reason,
    )
    return HistoricalExpenseCorrectionPlan(
        item=item, batch=batch, review=review, request_id=request_id,
        target_posting=target, current=current, funding_account=funding_account,
        funding_ledger=funding_ledger, classification=classification,
        business_cents=business_cents, personal_cents=personal_cents,
        expense_ledger=expense_ledger, amount_cents=item.amount_cents,
        economic_date=economic_date, currency=item.currency,
        reversal_lines=reversal_lines, replacement_lines=replacement_lines,
        accounts=accounts, account_codes=tuple(sorted(codes)),
        bridge_before=bridge_before, bridge_after=bridge_after,
        checkpoint={"revision": checkpoint["revision"],
                    "closing_date": _iso(anchor_date),
                    "closing_balance_cents": checkpoint["closing_balance_cents"],
                    "source_ref": checkpoint["source_ref"]},
        batch_anchor=batch_anchor, period_from=period_from, period_to=period_to,
        reconciliations=reconciliations, needs_recheck=needs_recheck,
        refunded_cents=refunded, remaining_cents=remaining,
        billing_conflict=billing_conflict, reason=reason, digest=digest,
    )


def _preview_digest(
    *, item, batch, review, current, target, request_id, classification,
    funding_account, expense_ledger, business_cents, personal_cents, economic_date,
    reversal_lines, replacement_lines, accounts, codes, period_from, period_to,
    reconciliations, checkpoint, anchor_date, batch_anchor, bridge_before,
    bridge_after, refunded, remaining, reason,
) -> str:
    """Salted HMAC over the facts this preview promises.

    A changed target revision, anchor, checkpoint, bridge, refund history,
    reconciliation state, split or line set changes the digest, so a stale preview
    can never be confirmed against a book that has moved underneath it. The digest
    deliberately covers the previewed books and the request id, not the reviewer or
    the reviewed date: those belong to the confirmation, and the confirmation binds
    them to the durable correction row's replay identity.
    """
    payload = {
        "request_id": str(request_id),
        "item": {
            "id": item.pk, "batch_key": batch.batch_key, "event_key": item.event_key,
            "movement_id": item.movement_id, "expense_review_id": review.pk,
            "capture_id": review.capture_id, "economic_date": _iso(item.economic_date),
            "amount_cents": item.amount_cents, "currency": item.currency,
        },
        "target": {
            "id": target.pk, "event_key": target.event_key, "revision": target.revision,
            "entry_id": target.entry_id,
            "economic_date": _iso(target.entry.economic_date),
        },
        "current": {
            "kind": current["kind"], "id": current["row"].pk,
            "classification": current["classification"],
            "business_cents": current["business_cents"],
            "personal_cents": current["personal_cents"],
            "expense_ledger": (
                None if current["expense_ledger"] is None else current["expense_ledger"].code
            ),
        },
        "proposed": {
            "classification": classification,
            "business_cents": business_cents,
            "personal_cents": personal_cents,
            "expense_ledger": None if expense_ledger is None else expense_ledger.code,
            "funding_account": {
                "id": funding_account.pk, "name": funding_account.name,
                "ownership": funding_account.ownership, "currency": funding_account.currency,
            },
            "economic_date": _iso(economic_date),
            "strategy": "reverse_and_replace",
        },
        "currency": item.currency,
        "reversal_lines": [
            {"account_id": line["account_id"], "direction": line["direction"],
             "amount_cents": line["amount_cents"], "currency": line["currency"]}
            for line in reversal_lines
        ],
        "replacement_lines": [
            {"account_id": line["account_id"], "direction": line["direction"],
             "amount_cents": line["amount_cents"], "currency": line["currency"],
             "memo": line["memo"]}
            for line in replacement_lines
        ],
        "accounts": [
            {"id": account.pk, "code": account.code, "label": account.label}
            for account in accounts
        ],
        "account_codes": sorted(codes),
        "period": {"from": _iso(period_from), "to": _iso(period_to)},
        "reconciliations": [
            {"id": row.pk, "status": row.status, "period_start": _iso(row.period_start),
             "period_end": _iso(row.period_end)}
            for row in reconciliations
        ],
        "checkpoint": {
            "revision": checkpoint["revision"], "closing_date": _iso(anchor_date),
            "closing_balance_cents": checkpoint["closing_balance_cents"],
            "source_ref": checkpoint["source_ref"],
        },
        "batch_anchor": batch_anchor,
        "bridge_before": bridge_before,
        "bridge_after": bridge_after,
        "refunded_cents": list(refunded),
        "remaining_cents": list(remaining),
        "reason": reason,
    }
    canonical = json.dumps(payload, default=str, sort_keys=True)
    return salted_hmac(DIGEST_SALT, canonical, algorithm="sha256").hexdigest()


# --- the reviewed reviewed_facts block ------------------------------------------


def _reviewed_facts(plan: HistoricalExpenseCorrectionPlan, reviewer: str,
                    reviewed_on: date) -> dict:
    """The durable auditable record this correction writes: what stood, what the
    owner reviewed, and the exact journal consequence the canonical command
    derives from it."""
    current_entry = plan.target_posting.entry
    code_map = {account.pk: account.code for account in plan.accounts}
    return {
        "route": "historical_expense_correction",
        "item": {
            "id": plan.item.pk, "batch_key": plan.batch.batch_key,
            "event_key": plan.item.event_key, "movement_id": plan.item.movement_id,
            "expense_review_id": plan.review.pk, "capture_id": plan.review.capture_id,
        },
        "superseded": {
            "posting_id": plan.target_posting.pk,
            "revision": plan.target_posting.revision,
            "entry_id": current_entry.pk,
            "economic_date": _iso(current_entry.economic_date),
            "lines": _json_lines(_line_facts(current_entry.lines.all())),
        },
        "previous_decision": {
            "kind": plan.current["kind"], "id": plan.current["row"].pk,
            "classification": plan.current["classification"],
            "business_cents": plan.current["business_cents"],
            "personal_cents": plan.current["personal_cents"],
            "expense_ledger": (
                None if plan.current["expense_ledger"] is None
                else {"id": plan.current["expense_ledger"].pk,
                      "code": plan.current["expense_ledger"].code}
            ),
        },
        "corrected_decision": {
            "classification": plan.classification,
            "business_cents": plan.business_cents,
            "personal_cents": plan.personal_cents,
            "expense_ledger": (
                None if plan.expense_ledger is None
                else {"id": plan.expense_ledger.pk, "code": plan.expense_ledger.code}
            ),
            "lines": _json_lines(_line_facts(plan.replacement_lines)),
        },
        "funding": {
            "account_id": plan.funding_account.pk, "name": plan.funding_account.name,
            "ownership": plan.funding_account.ownership,
            "ledger_code": plan.funding_ledger.code,
            "unchanged": True,
        },
        "economic_date": _iso(plan.economic_date),
        "amount_cents": plan.amount_cents,
        "currency": plan.currency,
        "anchor": {
            "batch_preserved": plan.batch_anchor,
            "current_checkpoint": plan.checkpoint,
            "preserved_by_bridge": True,
        },
        "bridge_before": plan.bridge_before,
        "bridge_after": plan.bridge_after,
        "reversal_lines": _json_lines([
            {"code": code_map.get(line["account_id"], f"ledger-account-{line['account_id']}"),
             "direction": line["direction"], "amount_cents": line["amount_cents"]}
            for line in plan.reversal_lines
        ]),
        "period": {"from": _iso(plan.period_from), "to": _iso(plan.period_to),
                   "needs_recheck": plan.needs_recheck},
        "refunded_cents": list(plan.refunded_cents),
        "remaining_cents": list(plan.remaining_cents),
        "reviewed_by": reviewer,
        "reviewed_on": reviewed_on.isoformat(),
    }


# --- the confirmation -------------------------------------------------------------


def confirm_historical_expense_correction(
    item_id,
    *,
    request_id,
    classification,
    business_cents,
    personal_cents,
    expense_ledger_id,
    reviewer,
    reason,
    expected_digest,
    reviewed_on=None,
) -> HistoricalExpenseCorrection:
    """Confirm one previewed historical-expense correction: re-derive the plan,
    correct once, record the durable correction row.

    No chart mutation and no browser-supplied posting facts: the plan is rebuilt
    through the same read-only builder the preview used, the re-derived digest is
    compared in constant time, and the event reversal/replacement, the bridge
    recomputation against the verified anchor, the period impacts and the Needs
    Recheck marks run inside this confirmation's single transaction through the
    canonical ``ledger_cutover.correct_backfill_event`` command. A same-facts
    replay of ``request_id`` or of the confirmed signature returns the stored
    correction; changed facts conflict. The normalized ``reviewer`` is one of those
    facts: a recorded confirmation cannot be replayed as another reviewer's
    decision. ``reviewed_on`` is compared only when the caller asserts it — an
    asserted date must equal the recorded one, and an omitted one replays the date
    the first confirmation generated.
    """
    if (not isinstance(expected_digest, str) or len(expected_digest) != 64
            or not HEX_DIGITS.issuperset(expected_digest)):
        raise HistoricalExpenseCorrectionUnresolved(
            "expected_digest must be a 64-character hex digest.")
    try:
        request_uuid = uuid.UUID(str(request_id))
    except (ValueError, TypeError) as exc:
        raise HistoricalExpenseCorrectionUnresolved(
            f"request_id {request_id!r} is not a valid UUID.") from exc
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise HistoricalExpenseCorrectionUnresolved("A correction needs a reviewer.")
    reviewer = _normalize_reviewer(reviewer)
    reason = (reason or "").strip()
    if not reason:
        raise HistoricalExpenseCorrectionUnresolved("A correction needs a reason.")
    if reviewed_on is not None and not isinstance(reviewed_on, date):
        raise HistoricalExpenseCorrectionUnresolved("reviewed_on must be a date.")
    # The reviewed date is only part of the replayed identity when the caller
    # asserts one. The default is generated once, at the first confirmation, so a
    # retry that omits ``reviewed_on`` replays the date that confirmation recorded
    # even on a later day; an asserted date must be that recorded date.
    asserted_reviewed_on = reviewed_on
    if reviewed_on is None:
        reviewed_on = date.today()

    last_conflict: Optional[OperationalError] = None
    for attempt in range(MAX_CONFIRM_ATTEMPTS):
        try:
            with transaction.atomic():
                return _confirm_once(
                    item_id, request_uuid=request_uuid, classification=classification,
                    business_cents=business_cents, personal_cents=personal_cents,
                    expense_ledger_id=expense_ledger_id, reviewer=reviewer,
                    reason=reason, expected_digest=expected_digest,
                    reviewed_on=reviewed_on, asserted_reviewed_on=asserted_reviewed_on,
                )
        except OperationalError as exc:
            if not db_conflicts.is_serialization_conflict(exc):
                raise
            last_conflict = exc
            if attempt + 1 < MAX_CONFIRM_ATTEMPTS:
                sleep(0.025 * (2 ** attempt))

    raise HistoricalExpenseCorrectionConflict(
        "The historical expense correction kept conflicting with concurrent writes; "
        "reload the preview and confirm again.") from last_conflict


def _normalize_reviewer(value) -> str:
    """The reviewer identity the replay comparison uses: one name with its whitespace
    collapsed. Case is preserved, because two differently-cased names are two people."""
    return " ".join(str(value or "").split())


def _submitted_facts(item_id, classification, business_cents, personal_cents,
                     expense_ledger_id, reason, reviewer) -> tuple:
    """What this submission says it decided — including who decided it. The reviewer
    is part of the replayed identity, so the same request id and the same rest of the
    payload cannot be replayed as somebody else's reviewed decision."""
    return (
        str(item_id), classification, business_cents, personal_cents,
        str(expense_ledger_id) if expense_ledger_id is not None else None, reason,
        _normalize_reviewer(reviewer),
    )


def _stored_facts(row: HistoricalExpenseCorrection) -> tuple:
    """What the durable correction row actually recorded, in the same shape."""
    return (
        str(row.item_id), row.classification, row.business_cents, row.personal_cents,
        str(row.expense_ledger_id) if row.expense_ledger_id is not None else None,
        row.reason, _normalize_reviewer(row.reviewer),
    )


def _reviewed_on_replays(row: HistoricalExpenseCorrection, asserted_reviewed_on) -> bool:
    """Whether this submission's reviewed date is compatible with the recorded one.

    A retry that asserts no date replays the date the first confirmation generated;
    an asserted date must be exactly the recorded date, or the submission is stating a
    different reviewed decision rather than replaying the recorded one.
    """
    if asserted_reviewed_on is None:
        return True
    return row.reviewed_on is not None and row.reviewed_on == asserted_reviewed_on


def _replay_or_conflict(row: HistoricalExpenseCorrection, *, submitted, reviewer,
                        asserted_reviewed_on, expected_digest):
    """Recognize a replay only when this submission restates the recorded decision
    exactly: the same facts, the same normalized reviewer, a matching confirmed
    signature, and a reviewed date that does not contradict the recorded one."""
    if (row.correction_signature and constant_time_compare(
            row.correction_signature, expected_digest) and _stored_facts(row) == submitted
            and _reviewed_on_replays(row, asserted_reviewed_on)):
        return row
    recorded_reviewer = _normalize_reviewer(row.reviewer)
    submitted_reviewer = _normalize_reviewer(reviewer)
    if recorded_reviewer != submitted_reviewer:
        raise HistoricalExpenseCorrectionConflict(
            f"A different reviewer cannot replay this confirmation: historical expense "
            f"correction {row.request_id} already stands recorded as reviewed by "
            f"{recorded_reviewer!r}, and the reviewer who confirmed it is part of that "
            f"correction's durable identity. This submission names {submitted_reviewer!r}. "
            "Confirm a new correction under a new request id, or record a later "
            "correction; nothing was changed.")
    if not _reviewed_on_replays(row, asserted_reviewed_on):
        raise HistoricalExpenseCorrectionConflict(
            f"Historical expense correction {row.request_id} already stands recorded as "
            f"reviewed on {row.reviewed_on.isoformat()}; this confirmation asserts "
            f"{asserted_reviewed_on.isoformat()}, which is a different reviewed decision "
            "rather than a replay of the recorded one. A recorded confirmation replays "
            "with the date its first confirmation recorded, or with no date at all; "
            "record a later correction under a new request id instead. Nothing was "
            "changed.")
    raise HistoricalExpenseCorrectionConflict(
        "A historical expense correction with this identity is already recorded and "
        "the submitted facts differ; record a later correction instead of reusing "
        "this identity.")


def _confirm_once(
    item_id,
    *,
    request_uuid,
    classification,
    business_cents,
    personal_cents,
    expense_ledger_id,
    reviewer,
    reason,
    expected_digest,
    reviewed_on,
    asserted_reviewed_on,
) -> HistoricalExpenseCorrection:
    """One complete confirm attempt: replay check, plan rebuild, correct, record."""
    submitted = _submitted_facts(
        item_id, classification, business_cents, personal_cents, expense_ledger_id,
        reason, reviewer)

    def replay(row):
        return _replay_or_conflict(
            row, submitted=submitted, reviewer=reviewer,
            asserted_reviewed_on=asserted_reviewed_on, expected_digest=expected_digest)

    existing = HistoricalExpenseCorrection.objects.filter(request_id=request_uuid).first()
    if existing is not None:
        if str(existing.item_id) != str(item_id):
            raise HistoricalExpenseCorrectionConflict(
                "This request id already corrects a different historical expense "
                "item; a confirmation identity belongs to one item.")
        return replay(existing)

    existing = HistoricalExpenseCorrection.objects.filter(
        item_id=item_id, correction_signature=expected_digest).first()
    if existing is not None:
        return replay(existing)

    plan = _build_correction_plan(
        item_id, request_id=request_uuid, classification=classification,
        business_cents=business_cents, personal_cents=personal_cents,
        expense_ledger_id=expense_ledger_id, reason=reason,
    )
    if not constant_time_compare(plan.digest, expected_digest):
        raise HistoricalExpenseCorrectionStale(
            "The correction preview the reviewer confirmed no longer matches the "
            "current anchor, checkpoint, posting revision, refund state or split. "
            "Preview again and confirm the current correction; nothing was changed.")

    with transaction.atomic():
        # The durable correction row claims the reviewed identity first: a
        # competing identical correction loses on the unique keys and is
        # recognized as a replay of the one that committed.
        try:
            with transaction.atomic():
                row = HistoricalExpenseCorrection.objects.create(
                    request_id=request_uuid,
                    batch=plan.batch,
                    item=plan.item,
                    expense_review=plan.review,
                    target_posting=plan.target_posting,
                    event_key=plan.item.event_key,
                    previous_revision=plan.target_posting.revision,
                    revision=0,
                    economic_date=plan.economic_date,
                    currency=plan.currency,
                    amount_cents=plan.amount_cents,
                    previous_classification=plan.current["classification"],
                    classification=plan.classification,
                    previous_business_cents=plan.current["business_cents"],
                    previous_personal_cents=plan.current["personal_cents"],
                    business_cents=plan.business_cents,
                    personal_cents=plan.personal_cents,
                    funding_account=plan.funding_account,
                    funding_ownership=plan.funding_account.ownership,
                    previous_expense_ledger=plan.current["expense_ledger"],
                    expense_ledger=plan.expense_ledger,
                    reviewed_facts=_reviewed_facts(plan, reviewer, reviewed_on),
                    correction_signature=plan.digest,
                    reviewer=reviewer,
                    reason=reason,
                    reviewed_on=reviewed_on,
                )
        except IntegrityError:
            winner = (
                HistoricalExpenseCorrection.objects.filter(request_id=request_uuid).first()
                or HistoricalExpenseCorrection.objects.filter(
                    item_id=item_id, correction_signature=expected_digest).first()
            )
            if winner is not None:
                return replay(winner)
            raise HistoricalExpenseCorrectionConflict(
                "A competing reviewed correction committed against this historical "
                "expense while this confirmation was running; nothing was changed.")

        # The corrected effect runs through the canonical backfill correction
        # command: it reverses and replaces the event at the revision that
        # stands, recomputes the linked bridge against the verified anchor, and
        # records the period impacts and Needs Recheck marks through the
        # accepted correction boundary. A failure leaves neither a half-corrected
        # event nor a partial bridge.
        try:
            cv.correct_backfill_event(
                account=plan.funding_account,
                item_event_key=plan.item.event_key,
                target_revision=plan.target_posting.revision,
                replacement_lines=[
                    {"account_id": line.account_id, "direction": line.direction,
                     "amount_cents": line.amount_cents, "currency": line.currency,
                     "memo": line.memo}
                    for line in plan.replacement_lines
                ],
                reviewer=reviewer,
                reason=reason,
                anchor_date=plan.batch.anchor_date,
                currency=plan.currency,
                using=PERIOD,
            )
        except (cv.CutoverBlocked, corrections.LedgerCorrectionBlocked) as exc:
            raise HistoricalExpenseCorrectionBlocked(str(exc)) from exc
        except (cv.CutoverConflict, corrections.LedgerCorrectionConflict) as exc:
            raise HistoricalExpenseCorrectionConflict(str(exc)) from exc
        except (cv.CutoverError, corrections.LedgerCorrectionError,
                posting.PostingError) as exc:
            raise HistoricalExpenseCorrectionError(str(exc)) from exc

        after = _current_backfill_revision(plan.item.event_key)
        bridge_after = _current_backfill_revision(cv._bridge_event_key(plan.item.event_key))
        if after is None or after.entry is None or after.revision <= plan.target_posting.revision:
            raise HistoricalExpenseCorrectionConflict(
                "The corrected event revision is not visible after the correction; "
                "nothing was left recorded.")

        # The corrected revision carries its own lineage forward: the register
        # rows the batch attached, the reviewed batch that posted the original,
        # and this correction's own reviewed request.
        for source_row_id in plan.item.movement.sources.values_list(
                "source_row_id", flat=True):
            posting.link_evidence(
                after.event_key, after.revision,
                {"kind": "csv_row", "ref": str(source_row_id)}, using=PERIOD)
        posting.link_evidence(
            after.event_key, after.revision,
            {"kind": hx.EVENT_SOURCE_KIND, "ref": plan.batch.batch_key},
            using=PERIOD)
        posting.link_evidence(
            after.event_key, after.revision,
            {"kind": CORRECTION_SOURCE_KIND, "ref": str(request_uuid)},
            using=PERIOD)

        row.revision = after.revision
        row.entry_id = after.entry_id
        row.posting_record_id = after.pk
        row.bridge_entry_id = bridge_after.entry_id if bridge_after is not None else None
        row.save(using=PERIOD,
                 update_fields=["revision", "entry_id", "posting_record_id",
                                "bridge_entry_id"])

    return row
