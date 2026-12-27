"""M5-004 expense corrections: preview a corrected expense decision, confirm it once.

``prepare_expense_correction`` shows the owner the current recorded facts, the
proposed facts, the linked reversal and replacement journal lines, the period the
correction touches and which reconciled periods move to Needs Recheck — before
anything is confirmed. Nothing here writes.

``confirm_expense_correction`` reuses the same read-only builder unchanged,
matches the digest it showed the owner, and runs the accepted M4-004 correction
boundary in one transaction:

- the current posted revision is reversed and replaced by the reviewed corrected
  lines (``ledger_corrections.reverse_and_replace``);
- when the corrected decision carries no journal movement at all — a personal
  part of a personally funded purchase becomes wholly personal use — the posted
  entry is reversed and the decision recorded as an explicit no-post revision
  (``ledger_corrections.reverse_to_no_post``), never as an empty journal;
- when the expense was recorded as a no-post personal decision and the corrected
  facts do carry movement, there is nothing to reverse: the corrected decision
  posts the expense the no-post decision deliberately withheld, under its own
  stable event key.

A correction never edits the original posting, the capture or its evidence, and
never changes the total amount: it changes the business versus personal split,
the category, or the funding account. Already recorded vendor refunds and
already-issued client billing are authoritative prior history: a correction that
would leave less recorded than the refunds already recorded, or that would
re-split a purchase an invoice already bills, is refused with the specific
conflict named, and the invoice, PDF and receivables history stay untouched. The
business part of a recorded refund was credited against the category the expense
stood in when that refund was reviewed, so a correction that would move the
expense to a different category is refused while business refund cents stand
recorded until those refunds are resolved: otherwise the whole charge would move
and the recorded credit would stay behind in the original category. A wholly
personal refund credited no expense category at all — it settles against the
owner draw or contribution side — so it does not pin the category, and a
reclassification that keeps the recorded split is still previewed.
Formal period locks block the command; affected reconciled periods go to Needs
Recheck (M4-PERIOD-001 stays OPEN). The periods consulted are the accounts the
journal lines name *and* both funding accounts the correction moves: a
personally funded purchase carries no line of its own on the card the charge
ran through, because its business part settles against Owner Contribution, so
that card is consulted by account id — a lock there refuses the correction and a
reconciled period there is marked in the same correction transaction as the
posting itself.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from time import sleep
from typing import Any, Optional

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.db.utils import OperationalError
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from . import (
    db_conflicts,
    expense_refunds,
    expense_review,
    ledger,
    ledger_corrections,
    ledger_cutover,
    ledger_mapping,
    posting,
)
from .models import (
    EXPENSE_CLASS_BUSINESS,
    EXPENSE_CLASS_MIXED,
    EXPENSE_CLASS_PERSONAL,
    ExpenseCorrection,
    ExpenseRefund,
    ExpenseReview,
    FinancialAccount,
    JOURNAL_ENTRY_CORRECTION,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    PostingRecord,
)

PERIOD = "default"
DIGEST_SALT = "exp-correction"
MAX_CONFIRM_ATTEMPTS = 3
HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
VALID_CLASSIFICATIONS = (EXPENSE_CLASS_BUSINESS, EXPENSE_CLASS_PERSONAL, EXPENSE_CLASS_MIXED)


class ExpenseCorrectionError(ValidationError):
    """An expense correction cannot be prepared or confirmed from the current books."""


@dataclass
class ExpenseCorrectionPlan:
    """What confirming one expense correction would do, read-only."""

    review: ExpenseReview
    basis: Any  # the review itself, or its latest auditable correction
    request_id: uuid.UUID
    target_posting: PostingRecord
    strategy: str  # reverse_and_replace | reverse_to_no_post | replace_no_post
    classification: str
    funding_account: FinancialAccount
    expense_ledger: Optional[LedgerAccount]
    amount_cents: int
    business_cents: int
    personal_cents: int
    effective_date: date
    reason: str
    reversal_lines: tuple
    replacement_lines: tuple[posting.PostingLine, ...]
    accounts: tuple[LedgerAccount, ...]
    account_codes: tuple[str, ...]
    period_from: date
    period_to: date
    reconciliations: tuple
    # Overlapping reconciliations only the funding accounts contribute: the
    # correction boundary reads the periods its own journal lines touch, and a
    # personally funded purchase leaves the card it ran through out of the
    # journal, so these are the rows the boundary itself cannot mark.
    funding_reconciliations: tuple
    needs_recheck: bool
    refunded_cents: tuple[int, int, int]
    billing_conflict: Optional[str]
    digest: str


def prepare_expense_correction(
    capture_id,
    *,
    request_id,
    classification,
    funding_account_id,
    expense_ledger_id,
    business_cents,
    personal_cents,
    effective_date,
    reason,
) -> ExpenseCorrectionPlan:
    """Accepted prepare entry: ensure the chart, then build the read-only preview."""
    ledger.ensure_chart()
    return _build_correction_plan(
        capture_id,
        request_id=request_id,
        classification=classification,
        funding_account_id=funding_account_id,
        expense_ledger_id=expense_ledger_id,
        business_cents=business_cents,
        personal_cents=personal_cents,
        effective_date=effective_date,
        reason=reason,
    )


def _current_facts(review) -> dict:
    """The expense's currently recorded decision as one plain dict."""
    basis_row, basis_posting, total_cents, business, personal, effective, funding, \
        ownership, expense_ledger = expense_refunds._current_basis(review)
    return {
        "row": basis_row,
        "posting": basis_posting,
        "amount_cents": total_cents,
        "business_cents": business,
        "personal_cents": personal,
        "effective_date": effective,
        "funding_account": funding,
        "funding_ownership": ownership,
        "expense_ledger": expense_ledger,
        "classification": basis_row.classification,
    }


def _billing_conflict(review, proposed_business_cents: int, current_business_cents: int):
    """Issued or historical billing this correction would re-split, or ``None``.

    A recoverable the books already bill on is authoritative prior history
    (M2_003_TICKET.md, M0_INVOICE_CONTRACT.md): reversing the expense it rests on
    and posting a different business amount would silently change what an issued
    invoice recovers. The invoice, its PDF and the receivables history are never
    adjusted here, so the conflict is named and the correction stays unconfirmed.
    """
    purchase = review.capture.linked_purchase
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
        "their PDFs and receivables history are never adjusted by an expense "
        "correction. Resolve the client billing through the client credit and "
        "refund workflow first; this correction stays unconfirmed."
    )


def _refund_capacity(review, current) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    """Recorded refund cents (total, business, personal) already offsetting this
    expense, and the cents still unrefunded in total and in each part against
    the recorded basis. The per-part remainders are bound into the preview
    digest so a capacity that moved under a shown preview changes it."""
    totals = ExpenseRefund.objects.filter(review=review).aggregate(
        amount=Sum("amount_cents"), business=Sum("business_cents"), personal=Sum("personal_cents")
    )
    refunded = (totals["amount"] or 0, totals["business"] or 0, totals["personal"] or 0)
    remaining = (
        current["amount_cents"] - refunded[0],
        current["business_cents"] - refunded[1],
        current["personal_cents"] - refunded[2],
    )
    return refunded, remaining


def _period_account_ids(statement_account_ids, funding_account_ids) -> list:
    """The real accounts whose statement periods this correction touches.

    The journal names some of them and the review names the others. A personally
    funded purchase settles the business part against Owner Contribution, a chart
    account with no linked statement account, so the card the charge actually ran
    through carries no journal line of its own: reading the periods from the
    journal lines alone would never consult that card's reconciliation. Both the
    account the recorded basis stands on and the account being proposed are
    therefore read alongside the accounts the lines name, whatever the strategy,
    and a funding account already named by a line is counted once.
    """
    return list(dict.fromkeys(list(statement_account_ids) + sorted(funding_account_ids)))


def _build_correction_plan(
    capture_id,
    *,
    request_id,
    classification,
    funding_account_id,
    expense_ledger_id,
    business_cents,
    personal_cents,
    effective_date,
    reason,
) -> ExpenseCorrectionPlan:
    """Validate every correction fact and build the preview. Posts and writes nothing."""
    try:
        request_id = uuid.UUID(str(request_id))
        if classification not in VALID_CLASSIFICATIONS:
            raise ExpenseCorrectionError(
                "Classification must be one of: " + ", ".join(VALID_CLASSIFICATIONS) + "."
            )
        if not isinstance(effective_date, date) or isinstance(effective_date, datetime):
            raise ExpenseCorrectionError("effective_date must be a plain calendar date.")
        reason = (reason or "").strip()
        if not reason:
            raise ExpenseCorrectionError("Record why this correction is needed before previewing it.")

        review = (
            ExpenseReview.objects
            .select_related("capture", "posting_record", "funding_account", "expense_ledger")
            .filter(capture_id=capture_id)
            .first()
        )
        if review is None:
            raise ExpenseCorrectionError(
                f"Capture {capture_id} has no confirmed expense review to correct. An "
                "unreviewed capture is corrected by reviewing it, not by correcting a "
                "decision that was never made."
            )
        capture = review.capture
        current = _current_facts(review)

        # The correction targets the newest revision of the posting its basis stands on.
        target = PostingRecord.objects.filter(
            event_key=current["posting"].event_key
        ).order_by("-revision").first()
        if target is None or target.pk != current["posting"].pk:
            raise ExpenseCorrectionError(
                "The expense's newest posted revision no longer matches the posting this "
                "correction targets; re-read the expense and preview again."
            )
        target_entry = target.entry

        total_cents = current["amount_cents"]
        try:
            expense_review._validate_split(
                capture, classification, business_cents, personal_cents
            )
        except expense_review.ExpenseReviewError as exc:
            if business_cents + personal_cents != total_cents:
                raise ExpenseCorrectionError(
                    f"A correction changes the split, not the total: this expense is "
                    f"recorded as {total_cents} cents, and "
                    f"{business_cents} + {personal_cents} cents does not match it."
                ) from exc
            raise ExpenseCorrectionError(str(exc)) from exc

        funding_account = FinancialAccount.objects.filter(pk=funding_account_id).first()
        if funding_account is None:
            raise ExpenseCorrectionError(f"Funding account {funding_account_id} does not exist.")
        expense_ledger = (
            None if expense_ledger_id is None
            else LedgerAccount.objects.filter(pk=expense_ledger_id).first()
        )
        if expense_ledger_id is not None and expense_ledger is None:
            raise ExpenseCorrectionError(
                f"Expense ledger account {expense_ledger_id} does not exist."
            )
        try:
            expense_review._validate_funding_account(funding_account, capture)
            expense_review._validate_expense_ledger(expense_ledger, capture, business_cents)
        except expense_review.ExpenseReviewError as exc:
            raise ExpenseCorrectionError(str(exc)) from exc

        if (
            classification == current["classification"]
            and business_cents == current["business_cents"]
            and personal_cents == current["personal_cents"]
            and funding_account.pk == current["funding_account"].pk
            and (expense_ledger.pk if expense_ledger else None)
            == (current["expense_ledger"].pk if current["expense_ledger"] else None)
        ):
            raise ExpenseCorrectionError(
                "Nothing to correct: the proposed classification, split, funding account "
                "and category already match the recorded facts."
            )

        if effective_date > timezone.localdate():
            raise ExpenseCorrectionError(f"A correction effective on {effective_date} is in the future.")
        if target_entry is not None and effective_date < target_entry.economic_date:
            raise ExpenseCorrectionError(
                f"A linked reversal cannot predate the entry it reverses: "
                f"{effective_date} is earlier than the posted entry dated "
                f"{target_entry.economic_date}."
            )

        # Already-recorded vendor refunds are authoritative prior history.
        refunded, remaining = _refund_capacity(review, current)
        if business_cents < refunded[1] or personal_cents < refunded[2]:
            raise ExpenseCorrectionError(
                f"This expense already has {refunded[1]} cents of recorded business "
                f"refunds and {refunded[2]} cents of recorded personal refunds against "
                f"it. A corrected split of {business_cents} business and {personal_cents} "
                "personal cents would leave those recorded refunds unsupported. Correct "
                "the recorded refunds first, through their own reviewed correction, so "
                "the refund history stays truthful."
            )

        # Only the business part of a recorded refund is credited against the
        # expense category: the reviewed refund reuses the expense's own lines, so
        # Dr Expense / Cr funding becomes Dr funding / Cr that category, while the
        # personal part always settles against the owner draw or contribution side
        # and never touches an expense category. Changing the category would move
        # the whole business charge to the new account and leave that recorded
        # credit where it was, so the refund history and the expense category would
        # no longer agree: the refunds are resolved first and the category change
        # follows them. A wholly personal refund credited no expense category at all,
        # so it does not pin the category, and a reclassification that keeps the
        # recorded split is still previewed.
        current_ledger_id = current["expense_ledger"].pk if current["expense_ledger"] else None
        if refunded[1] > 0 and (expense_ledger.pk if expense_ledger else None) != current_ledger_id:
            recorded_into = (
                f"{current['expense_ledger'].label} ({current['expense_ledger'].code})"
                if current["expense_ledger"] is not None else "no expense category"
            )
            moved_to = (
                f"{expense_ledger.label} ({expense_ledger.code})"
                if expense_ledger is not None else "no expense category"
            )
            raise ExpenseCorrectionError(
                f"This expense has {refunded[1]} cents of recorded vendor refunds credited "
                f"to {recorded_into} through their business part. Changing the expense "
                f"category to {moved_to} would "
                "move the whole charge to the new category while those recorded refunds "
                "stayed credited against the original one, so the refund history would no "
                "longer match the expense category. Resolve the recorded refunds first, "
                "through their own reviewed correction, before changing the expense "
                "category; this correction stays unconfirmed."
            )

        billing_conflict = _billing_conflict(review, business_cents, current["business_cents"])
        if billing_conflict is not None:
            raise ExpenseCorrectionError(billing_conflict)

        replacement_lines = tuple(
            ledger_mapping.expense_purchase_lines(
                funding_account=funding_account,
                expense_ledger_code=expense_ledger.code if expense_ledger is not None else None,
                business_cents=business_cents,
                personal_cents=personal_cents,
                currency=review.currency,
                funding_ledger_resolver=expense_review._resolve_funding_ledger_account,
            )
        )
        if replacement_lines:
            try:
                posting._validate_lines(list(replacement_lines), review.currency, PERIOD)
            except posting.PostingError as exc:
                raise ExpenseCorrectionError(str(exc)) from exc

        if target_entry is None and not replacement_lines:
            raise ExpenseCorrectionError(
                "This expense is recorded as a no-post personal decision and the "
                "corrected facts carry no business movement either: there is nothing "
                "to correct and nothing was posted."
            )

        # Every statement account the correction moves, journal-named or not:
        # the account the recorded basis stands on and the account being
        # proposed are both read for period locks and Needs Recheck.
        funding_account_ids = {current["funding_account"].pk, funding_account.pk}

        if target_entry is not None:
            reversal_lines = tuple(ledger_corrections._mirror_lines(target_entry))
            codes, statement_account_ids, period_from, period_to = ledger_corrections._affected_scope(
                target_entry, list(replacement_lines), effective_date, PERIOD,
                reversal_economic_date=effective_date,
            )
            real_account_ids = _period_account_ids(statement_account_ids, funding_account_ids)
            if replacement_lines:
                strategy = "reverse_and_replace"
            else:
                strategy = "reverse_to_no_post"
        else:
            # A no-post decision has no journal to reverse: the corrected decision
            # posts the movement it withheld, under its own stable event identity.
            reversal_lines = ()
            strategy = "replace_no_post"
            account_ids = {line.account_id for line in replacement_lines}
            codes = list(
                LedgerAccount.objects.filter(pk__in=account_ids).values_list("code", flat=True)
            )
            statement_account_ids = list(
                LedgerAccount.objects.filter(
                    pk__in=account_ids, source_account__isnull=False
                ).values_list("source_account_id", flat=True)
            )
            real_account_ids = _period_account_ids(statement_account_ids, funding_account_ids)
            period_from = period_to = effective_date

        reconciliations = tuple(
            ledger_corrections._overlapping_reconciliations(
                real_account_ids, period_from, period_to, PERIOD
            )
        )
        # Rows only the funding accounts contribute: the reversal or replacement
        # the correction boundary posts never names those accounts, so only a
        # check made here can refuse a lock on them or mark them for recheck.
        funding_reconciliations = tuple(
            row for row in reconciliations
            if row.account_id in funding_account_ids
            and row.account_id not in statement_account_ids
        )
        try:
            ledger_corrections._refuse_locked_periods(list(reconciliations))
        except ledger_corrections.LedgerCorrectionBlocked as exc:
            raise ExpenseCorrectionError(str(exc)) from exc
        needs_recheck = any(
            reconciliation.status == "reconciled" for reconciliation in reconciliations
        )

        # Every surviving plan moves a journal: a reversal, a replacement, or
        # both. The linked reversal moves the ledger of the account the
        # recorded entry was actually funded through; the replacement moves
        # the proposed funding account's ledger. Neither movement may land on
        # or before either account's verified opening checkpoint —
        # ``current_checkpoint_state`` already answers with a calendar date,
        # so the comparison is direct. History inside an already-verified
        # window belongs to the reviewed backfill and reanchor path, never to
        # an ordinary correction, whatever the strategy.
        guarded_accounts = [funding_account]
        if current["funding_account"].pk != funding_account.pk:
            guarded_accounts.append(current["funding_account"])
        checkpoints = []
        for guarded_account in guarded_accounts:
            checkpoint = (
                ledger_cutover.current_checkpoint_state(guarded_account, using=PERIOD)
                if guarded_account.ownership == OWNERSHIP_BUSINESS
                else None
            )
            checkpoints.append({"account_id": guarded_account.pk, "checkpoint": checkpoint})
            if (checkpoint is not None and checkpoint["is_checkpoint"]
                    and checkpoint["closing_date"] is not None
                    and period_from <= checkpoint["closing_date"]):
                raise ExpenseCorrectionError(
                    f"{period_from} is on or before the verified opening checkpoint of "
                    f"{guarded_account.name} (revision {checkpoint['revision']} closes "
                    f"{checkpoint['closing_date']}). Movement inside an already-verified "
                    "window is handled through the reviewed backfill and reanchor path, "
                    "never as a new ordinary posting."
                )

        account_ids = {line.account_id for line in replacement_lines}
        account_ids.update(line["account_id"] for line in reversal_lines)
        accounts = tuple(LedgerAccount.objects.filter(pk__in=account_ids).order_by("code"))

        digest = _preview_digest(
            review=review, current=current, target=target, request_id=request_id,
            classification=classification, funding_account=funding_account,
            expense_ledger=expense_ledger, total_cents=total_cents,
            business_cents=business_cents, personal_cents=personal_cents,
            effective_date=effective_date, strategy=strategy, reversal_lines=reversal_lines,
            replacement_lines=replacement_lines, accounts=accounts, codes=codes,
            period_from=period_from, period_to=period_to, reconciliations=reconciliations,
            checkpoints=checkpoints, refunded=refunded, remaining=remaining, reason=reason,
        )
        return ExpenseCorrectionPlan(
            review=review, basis=current["row"], request_id=request_id, target_posting=target,
            strategy=strategy, classification=classification, funding_account=funding_account,
            expense_ledger=expense_ledger, amount_cents=total_cents,
            business_cents=business_cents, personal_cents=personal_cents,
            effective_date=effective_date, reason=reason, reversal_lines=reversal_lines,
            replacement_lines=replacement_lines, accounts=accounts,
            account_codes=tuple(sorted(codes)), period_from=period_from, period_to=period_to,
            reconciliations=reconciliations, funding_reconciliations=funding_reconciliations,
            needs_recheck=needs_recheck,
            refunded_cents=refunded, billing_conflict=billing_conflict, digest=digest,
        )
    except ExpenseCorrectionError:
        raise
    except ValidationError as exc:
        raise ExpenseCorrectionError(f"Correction preview refused: {exc}") from exc


def _preview_digest(
    *, review, current, target, request_id, classification, funding_account, expense_ledger,
    total_cents, business_cents, personal_cents, effective_date, strategy, reversal_lines,
    replacement_lines, accounts, codes, period_from, period_to, reconciliations, checkpoints,
    refunded, remaining, reason,
) -> str:
    """SHA-256 salted HMAC over the facts this preview promises.

    A changed target revision, funding account, period lock, checkpoint, refund
    history, split or line set changes the digest, so a stale preview can never be
    confirmed against a book that has moved underneath it.
    """
    payload = {
        "request_id": str(request_id),
        "review_id": review.pk,
        "capture_id": review.capture_id,
        "target": {
            "id": target.pk,
            "event_key": target.event_key,
            "revision": target.revision,
            "entry_id": target.entry_id,
            "economic_date": target.entry.economic_date if target.entry else None,
        },
        "current": {
            "kind": "review" if current["row"] is review else "correction",
            "id": current["row"].pk,
            "classification": current["classification"],
            "amount_cents": current["amount_cents"],
            "business_cents": current["business_cents"],
            "personal_cents": current["personal_cents"],
            "effective_date": current["effective_date"],
            "funding_account_id": current["funding_account"].pk,
            "funding_ownership": current["funding_ownership"],
            "expense_ledger": (
                None if current["expense_ledger"] is None else current["expense_ledger"].code
            ),
        },
        "proposed": {
            "classification": classification,
            "amount_cents": total_cents,
            "business_cents": business_cents,
            "personal_cents": personal_cents,
            "funding_account": {
                "id": funding_account.pk, "name": funding_account.name,
                "ownership": funding_account.ownership, "currency": funding_account.currency,
            },
            "expense_ledger": None if expense_ledger is None else expense_ledger.code,
            "effective_date": effective_date,
            "strategy": strategy,
        },
        "currency": review.currency,
        "reversal_lines": [
            {"account_id": line["account_id"], "direction": line["direction"],
             "amount_cents": line["amount_cents"], "currency": line["currency"]}
            for line in reversal_lines
        ],
        "replacement_lines": [
            {"account_id": line.account_id, "direction": line.direction,
             "amount_cents": line.amount_cents, "currency": line.currency, "memo": line.memo}
            for line in replacement_lines
        ],
        "accounts": [
            {"id": account.pk, "code": account.code, "label": account.label}
            for account in accounts
        ],
        "account_codes": sorted(codes),
        "period": {"from": period_from, "to": period_to},
        "reconciliations": [
            {"id": row.pk, "status": row.status, "period_start": row.period_start,
             "period_end": row.period_end}
            for row in reconciliations
        ],
        "checkpoints": checkpoints,
        "refunded_cents": list(refunded),
        "remaining_cents": list(remaining),
        "reason": reason,
    }
    canonical = json.dumps(payload, default=str, sort_keys=True)
    return salted_hmac(DIGEST_SALT, canonical, algorithm="sha256").hexdigest()


def confirm_expense_correction(
    capture_id,
    *,
    request_id,
    classification,
    funding_account_id,
    expense_ledger_id,
    business_cents,
    personal_cents,
    effective_date,
    reason,
    actor,
    expected_digest,
) -> ExpenseCorrection:
    """Confirm one previewed correction: re-derive the plan, correct once.

    No chart mutation: the plan is rebuilt through the same read-only builder
    ``prepare_expense_correction`` uses, the re-derived digest is compared in
    constant time, and the reversal, replacement, period impact and Needs Recheck
    mark run inside this confirmation's single transaction. A same-facts replay of
    ``request_id`` returns the stored correction; changed facts conflict.
    """
    if (not isinstance(expected_digest, str) or len(expected_digest) != 64
            or not HEX_DIGITS.issuperset(expected_digest)):
        raise ExpenseCorrectionError("expected_digest must be a 64-character hex digest.")
    try:
        request_uuid = uuid.UUID(str(request_id))
    except (ValueError, TypeError) as exc:
        raise ExpenseCorrectionError(f"request_id {request_id!r} is not a valid UUID.") from exc
    reason = (reason or "").strip()

    last_conflict: Optional[OperationalError] = None
    for attempt in range(MAX_CONFIRM_ATTEMPTS):
        try:
            with transaction.atomic():
                return _confirm_expense_correction_once(
                    capture_id, request_uuid=request_uuid, classification=classification,
                    funding_account_id=funding_account_id, expense_ledger_id=expense_ledger_id,
                    business_cents=business_cents, personal_cents=personal_cents,
                    effective_date=effective_date, reason=reason, actor=actor,
                    expected_digest=expected_digest,
                )
        except OperationalError as exc:
            if not db_conflicts.is_serialization_conflict(exc):
                raise
            last_conflict = exc
            # The atomic block has unwound; back off so a retry does not re-collide.
            if attempt + 1 < MAX_CONFIRM_ATTEMPTS:
                sleep(0.025 * (2 ** attempt))

    raise ExpenseCorrectionError(
        "Expense correction kept conflicting with concurrent writes; reload the "
        "preview and confirm again.") from last_conflict


def _confirm_expense_correction_once(
    capture_id,
    *,
    request_uuid,
    classification,
    funding_account_id,
    expense_ledger_id,
    business_cents,
    personal_cents,
    effective_date,
    reason,
    actor,
    expected_digest,
) -> ExpenseCorrection:
    """One complete confirm attempt: replay check, plan rebuild, correct, record."""
    existing = ExpenseCorrection.objects.filter(request_id=request_uuid).first()
    if existing is not None:
        # A replay returns the stored correction only on a constant-time digest
        # match AND facts exactly equal to the stored row's facts.
        stored_facts = (
            str(existing.review.capture_id), existing.classification,
            str(existing.funding_account_id),
            str(existing.expense_ledger_id) if existing.expense_ledger_id else None,
            existing.business_cents, existing.personal_cents, existing.effective_date,
            existing.reason,
        )
        submitted_facts = (
            str(capture_id), classification, str(funding_account_id),
            str(expense_ledger_id) if expense_ledger_id is not None else None,
            business_cents, personal_cents, effective_date, reason,
        )
        if (existing.preview_digest and constant_time_compare(
                existing.preview_digest, expected_digest) and submitted_facts == stored_facts):
            return existing
        raise ExpenseCorrectionError(
            "An expense correction with this request id is already recorded and the "
            "submitted facts differ; record a later correction instead of reusing "
            "this identity.")

    plan = _build_correction_plan(
        capture_id, request_id=request_uuid, classification=classification,
        funding_account_id=funding_account_id, expense_ledger_id=expense_ledger_id,
        business_cents=business_cents, personal_cents=personal_cents,
        effective_date=effective_date, reason=reason,
    )
    if not constant_time_compare(plan.digest, expected_digest):
        raise ExpenseCorrectionError(
            "The correction preview changed since it was shown; nothing was posted. "
            "Re-prepare the correction and confirm the new preview.")

    source_refs = [
        {"kind": "expense_capture", "ref": str(capture_id)},
        {"kind": "expense_correction", "ref": str(plan.request_id)},
    ]
    event_key = plan.target_posting.event_key
    try:
        if plan.strategy == "reverse_and_replace":
            result = ledger_corrections.reverse_and_replace(
                event_key,
                target_revision=plan.target_posting.revision,
                replacement_lines=list(plan.replacement_lines),
                actor=actor,
                reason=plan.reason,
                economic_date=plan.effective_date,
                currency=plan.review.currency,
                source_refs=source_refs,
                using=PERIOD,
            )
        elif plan.strategy == "reverse_to_no_post":
            result = ledger_corrections.reverse_to_no_post(
                event_key,
                target_revision=plan.target_posting.revision,
                actor=actor,
                reason=plan.reason,
                economic_date=plan.effective_date,
                currency=plan.review.currency,
                source_refs=source_refs,
                decision_entry_type=JOURNAL_ENTRY_CORRECTION,
                using=PERIOD,
            )
        else:  # replace_no_post: nothing to reverse, the original posted no movement.
            # The corrected decision is the next revision of the same stable event,
            # so the economic event keeps one identity instead of splitting into a
            # second event key. The revision is allocated inside the correction
            # boundary's own write transaction, exactly as the other two paths do.
            def _post_corrected_decision():
                revision = ledger_corrections._next_revision(event_key, PERIOD)
                posted = posting.post_event(
                    event_key=event_key,
                    revision=revision,
                    currency=plan.review.currency,
                    economic_date=plan.effective_date,
                    actor=actor,
                    reason=plan.reason,
                    lines=list(plan.replacement_lines),
                    source_refs=source_refs,
                    entry_type=JOURNAL_ENTRY_CORRECTION,
                    using=PERIOD,
                )
                ledger_corrections._record_impact(
                    event_key, posted.revision, "replace_no_post", actor, plan.reason,
                    sorted(plan.account_codes), plan.period_from, plan.period_to, PERIOD,
                )
                ledger_corrections._mark_recheck(list(plan.reconciliations), PERIOD)
                return posted

            result = ledger_corrections._serialized_write(
                _post_corrected_decision, event_key=event_key, using=PERIOD,
            )
    except (ledger_corrections.LedgerCorrectionError, posting.PostingError) as exc:
        raise ExpenseCorrectionError(str(exc)) from exc

    if result is None or result.posting_record_id is None:
        raise ExpenseCorrectionError(
            "The correction boundary returned no posting record id; the correction "
            "was not recorded."
        )

    # The boundary marks the reconciled periods its own journal lines touch. A
    # personally funded purchase — and any funding account the correction moves
    # to or away from — is not named by those lines, so its reconciled periods
    # are marked here, in this same correction transaction: the prior review is
    # preserved on the row, and a formally locked period on such an account was
    # already refused by the rebuilt preview before a single line was posted.
    # ``replace_no_post`` marks the whole set inside its own write boundary.
    if plan.strategy in ("reverse_and_replace", "reverse_to_no_post"):
        ledger_corrections._mark_recheck(list(plan.funding_reconciliations), PERIOD)

    return ExpenseCorrection.objects.create(
        request_id=plan.request_id,
        review=plan.review,
        target_posting=plan.target_posting,
        posting_record_id=result.posting_record_id,
        classification=plan.classification,
        effective_date=plan.effective_date,
        amount_cents=plan.amount_cents,
        business_cents=plan.business_cents,
        personal_cents=plan.personal_cents,
        funding_account=plan.funding_account,
        funding_ownership=plan.funding_account.ownership,
        expense_ledger=plan.expense_ledger,
        actor=actor,
        reason=plan.reason,
        preview_digest=plan.digest,
    )
