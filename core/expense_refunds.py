"""M5-004 vendor refunds: preview one refund, then confirm and post it once.

``prepare_expense_refund`` shows the owner exactly what confirming one vendor
refund would do: the expense's current basis (the reviewed facts themselves, or
its latest auditable correction), the account the vendor money actually landed
in, the reversed journal lines, the overlapping reconciliation periods, the
remaining unrefunded cents, and a salted digest over every fact the preview
promises. Nothing here writes a journal row; the accepted chart ensure is the
only side effect the prepare entry performs.

``confirm_expense_refund`` reuses the same read-only builder unchanged, matches
the digest it showed the owner, and posts exactly the previewed lines in one
transaction under a stable event key derived from the refund's own request id.
A refund is a separate dated economic event: it never edits the original charge,
its posting or its evidence. Amounts already refunded reduce the remaining total
and the matching business/personal capacity, so a second refund that exceeds
what is left is refused. A refund whose interaction with already-issued client
billing the frozen contracts cannot resolve is recorded with
``billing_review_required`` and stays an explicit review item: issued invoices,
their PDFs and receivables history are never silently adjusted. Formal period
locks block a refund; affected reconciled periods move to Needs Recheck.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, replace
from datetime import date, datetime
from time import sleep
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.db.utils import OperationalError
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from . import (
    db_conflicts,
    expense_review,
    ledger,
    ledger_corrections,
    ledger_cutover,
    ledger_mapping,
    posting,
)
from .models import (
    ExpenseRefund,
    ExpenseReview,
    FinancialAccount,
    JOURNAL_DIRECTION_CREDIT,
    JOURNAL_DIRECTION_DEBIT,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    PostingRecord,
)

PERIOD = "default"
MEMO = "Vendor refund"
DIGEST_SALT = "exp-refund"
MAX_CONFIRM_ATTEMPTS = 3
HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


class ExpenseRefundError(ValidationError):
    """A vendor refund preview cannot be prepared from the current books."""


@dataclass
class ExpenseRefundPlan:
    """What confirming one vendor refund would do, read-only."""

    review: ExpenseReview
    basis: Any  # the review itself, or its latest auditable correction
    request_id: uuid.UUID
    destination_account: FinancialAccount
    received_on: date
    amount_cents: int
    business_cents: int
    personal_cents: int
    reason: str
    evidence: str
    lines: tuple[posting.PostingLine, ...]
    accounts: tuple[LedgerAccount, ...]
    reconciliations: tuple
    remaining_cents: tuple[int, int, int]
    billing_review_required: bool
    digest: str


def prepare_expense_refund(capture_id, *, request_id, destination_account_id, received_on,
                           amount_cents, business_cents, personal_cents, reason, evidence=""):
    """Accepted prepare entry: ensure the chart, then build the read-only preview."""
    ledger.ensure_chart()
    return _build_refund_plan(
        capture_id, request_id=request_id, destination_account_id=destination_account_id,
        received_on=received_on, amount_cents=amount_cents, business_cents=business_cents,
        personal_cents=personal_cents, reason=reason, evidence=evidence)


def _current_basis(review):
    """The expense's current facts as one tuple: (row, posting, amount, business,
    personal, effective date, funding account, ownership, expense ledger). The
    latest auditable correction is the basis; without one the reviewed facts are."""
    correction = (
        review.expense_corrections
        .select_related("posting_record", "funding_account", "expense_ledger")
        .order_by("-posting_record__revision")
        .first()
    )
    if correction is not None:
        return (correction, correction.posting_record, correction.amount_cents,
                correction.business_cents, correction.personal_cents, correction.effective_date,
                correction.funding_account, correction.funding_ownership, correction.expense_ledger)
    return (review, review.posting_record, review.capture_amount_cents, review.business_cents,
            review.personal_cents, review.capture.capture_date, review.funding_account,
            review.funding_ownership, review.expense_ledger)


def refund_capacity(capture_id):
    """Read-only: the expense's current recorded basis and what is still unrefunded.

    The page shows this before anything is typed, so the owner always sees the
    capacity a refund is measured against: the recorded totals (the reviewed facts
    or their latest auditable correction), the cents already refunded in total and
    in each part, and the refunds recorded so far. ``None`` when no accepted review
    exists to refund against. Writes nothing.
    """
    review = (
        ExpenseReview.objects
        .select_related("capture", "posting_record", "funding_account", "expense_ledger")
        .filter(capture_id=capture_id)
        .first()
    )
    if review is None:
        return None
    basis_row, basis_posting, total_cents, business_cents, personal_cents, effective_date, \
        funding_account, funding_ownership, expense_ledger = _current_basis(review)
    prior = ExpenseRefund.objects.filter(review=review).aggregate(
        amount=Sum("amount_cents"), business=Sum("business_cents"),
        personal=Sum("personal_cents"))
    refunded = (prior["amount"] or 0, prior["business"] or 0, prior["personal"] or 0)
    return {
        "review": review,
        "basis": basis_row,
        "posting": basis_posting,
        "amount_cents": total_cents,
        "business_cents": business_cents,
        "personal_cents": personal_cents,
        "effective_date": effective_date,
        "funding_account": funding_account,
        "funding_ownership": funding_ownership,
        "expense_ledger": expense_ledger,
        "refunded_cents": refunded,
        "remaining": (total_cents - refunded[0],
                      business_cents - refunded[1],
                      personal_cents - refunded[2]),
        "refunds": list(
            ExpenseRefund.objects.filter(review=review)
            .select_related("destination_account", "posting_record")
            .order_by("received_on", "pk")
        ),
    }


def _build_refund_plan(capture_id, *, request_id, destination_account_id, received_on,
                       amount_cents, business_cents, personal_cents, reason, evidence):
    """Validate every refund fact and build the preview. Posts and writes nothing."""
    try:
        request_id = uuid.UUID(str(request_id))
        if not isinstance(received_on, date) or isinstance(received_on, datetime):
            raise ExpenseRefundError("received_on must be a plain calendar date.")
        reason = (reason or "").strip()
        if not reason:
            raise ExpenseRefundError("Record why this refund happened before previewing it.")
        for label, value in (("amount", amount_cents), ("business", business_cents),
                             ("personal", personal_cents)):
            if isinstance(value, bool) or not isinstance(value, int):
                raise ExpenseRefundError(f"{label}_cents must be exact integer cents.")
        if amount_cents <= 0:
            raise ExpenseRefundError("A vendor refund must be a positive amount.")
        if business_cents < 0 or personal_cents < 0 or business_cents + personal_cents != amount_cents:
            raise ExpenseRefundError("The refund split must be nonnegative and add up exactly.")

        review = (
            ExpenseReview.objects
            .select_related("capture", "posting_record", "funding_account", "expense_ledger")
            .filter(capture_id=capture_id).first()
        )
        if review is None:
            raise ExpenseRefundError(
                f"Capture {capture_id} has no confirmed expense review to refund against.")
        basis_row, basis_posting, total_cents, total_business, total_personal, effective_date, \
            funding_account, funding_ownership, expense_ledger = _current_basis(review)
        latest = (PostingRecord.objects.filter(event_key=basis_posting.event_key)
                  .order_by("-revision").first())
        if latest is None or latest.pk != basis_posting.pk:
            raise ExpenseRefundError(
                "The expense's newest posted revision no longer matches the posting this "
                "refund would offset; re-read the expense and preview again.")
        prior = ExpenseRefund.objects.filter(review=review).aggregate(
            amount=Sum("amount_cents"), business=Sum("business_cents"),
            personal=Sum("personal_cents"))
        remaining = (
            total_cents - (prior["amount"] or 0),
            total_business - (prior["business"] or 0),
            total_personal - (prior["personal"] or 0),
        )
        if amount_cents > remaining[0]:
            raise ExpenseRefundError(
                f"That refund exceeds the {remaining[0]} cents still unrefunded on this expense.")
        if business_cents > remaining[1] or personal_cents > remaining[2]:
            raise ExpenseRefundError(
                "The refund split exceeds the unrefunded business or personal part.")
        original_date = effective_date
        if received_on < original_date:
            raise ExpenseRefundError(
                f"A refund dated {received_on} cannot precede the original expense on "
                f"{original_date}.")
        if received_on > timezone.localdate():
            raise ExpenseRefundError(f"A refund dated {received_on} is in the future.")

        destination = FinancialAccount.objects.filter(pk=destination_account_id).first()
        if destination is None:
            raise ExpenseRefundError(f"Destination account {destination_account_id} does not exist.")
        if not destination.is_active:
            raise ExpenseRefundError(f"Destination account {destination.name} is not active.")
        if destination.ownership != funding_ownership:
            raise ExpenseRefundError(
                f"This expense was funded through a {funding_ownership} account, but "
                f"{destination.name} is {destination.ownership}. A vendor refund crossing "
                "business and personal ownership is an owner contribution or draw decision: "
                "it is recorded through its own reviewed path, never previewed as a refund.")
        if destination.currency != review.currency:
            raise ExpenseRefundError(
                f"Destination account {destination.name} is {destination.currency}, not "
                f"{review.currency}; one refund is settled in one currency.")

        lines = tuple(
            replace(
                line,
                direction=(JOURNAL_DIRECTION_CREDIT if line.direction == JOURNAL_DIRECTION_DEBIT
                           else JOURNAL_DIRECTION_DEBIT),
                memo=MEMO,
            )
            for line in ledger_mapping.expense_purchase_lines(
                funding_account=destination,
                expense_ledger_code=expense_ledger.code if expense_ledger is not None else None,
                business_cents=business_cents,
                personal_cents=personal_cents,
                currency=review.currency,
                funding_ledger_resolver=expense_review._resolve_funding_ledger_account,
            )
        )
        if lines:
            posting._validate_lines(list(lines), review.currency, PERIOD)
        accounts = tuple(
            LedgerAccount.objects.filter(pk__in={line.account_id for line in lines}).order_by("code")
        )
        reconciliations = tuple(ledger_corrections._overlapping_reconciliations(
            [destination.pk], received_on, received_on, PERIOD))
        ledger_corrections._refuse_locked_periods(list(reconciliations))
        checkpoint = ledger_cutover.current_checkpoint_state(destination, using=PERIOD)
        if (funding_ownership == OWNERSHIP_BUSINESS and checkpoint is not None
                and checkpoint["is_checkpoint"] and checkpoint["closing_date"] is not None
                and received_on <= checkpoint["closing_date"]):
            raise ExpenseRefundError(
                f"{received_on} is on or before the verified opening checkpoint of "
                f"{destination.name} (revision {checkpoint['revision']} closes "
                f"{checkpoint['closing_date']}). History inside an already-verified window "
                "is posted through the reviewed backfill path, never as a new entry.")

        purchase = review.capture.linked_purchase
        billing_review_required = purchase is not None and (
            purchase.allocations.exists() or purchase.legacy_invoices.exists())
        digest = _preview_digest(
            review=review, basis_row=basis_row, basis_posting=basis_posting,
            request_id=request_id, destination=destination, funding_ownership=funding_ownership,
            expense_ledger=expense_ledger, received_on=received_on, effective_date=effective_date,
            amount_cents=amount_cents, business_cents=business_cents, personal_cents=personal_cents,
            remaining=remaining, lines=lines, accounts=accounts, reconciliations=reconciliations,
            checkpoint=checkpoint, purchase=purchase,
            billing_review_required=billing_review_required, reason=reason, evidence=evidence)
        return ExpenseRefundPlan(
            review=review, basis=basis_row, request_id=request_id,
            destination_account=destination, received_on=received_on, amount_cents=amount_cents,
            business_cents=business_cents, personal_cents=personal_cents, reason=reason,
            evidence=evidence, lines=lines, accounts=accounts, reconciliations=reconciliations,
            remaining_cents=remaining, billing_review_required=billing_review_required,
            digest=digest)
    except ExpenseRefundError:
        raise
    except ValidationError as exc:
        raise ExpenseRefundError(f"Refund preview refused: {exc}") from exc


def _preview_digest(*, review, basis_row, basis_posting, request_id, destination,
                    funding_ownership, expense_ledger, received_on, effective_date,
                    amount_cents, business_cents, personal_cents, remaining, lines, accounts,
                    reconciliations, checkpoint, purchase, billing_review_required, reason,
                    evidence) -> str:
    """SHA-256 salted HMAC over the facts this preview promises. A changed basis
    revision, destination, period lock, checkpoint, billing history, split or line
    set changes the digest, so a stale preview can never be confirmed."""
    payload = {
        "request_id": str(request_id),
        "review_id": review.pk,
        "capture_id": review.capture_id,
        "basis": {
            "kind": "review" if basis_row is review else "correction",
            "id": basis_row.pk,
            "posting_id": basis_posting.pk,
            "posting_revision": basis_posting.revision,
            "event_key": basis_posting.event_key,
        },
        "original_expense": {
            "capture_date": review.capture.capture_date,
            "effective_date": effective_date,
            "funding_ownership": funding_ownership,
            "expense_ledger": (
                None if expense_ledger is None else
                {"id": expense_ledger.pk, "code": expense_ledger.code,
                 "label": expense_ledger.label}
            ),
            "currency": review.currency,
        },
        "destination_account": {
            "id": destination.pk, "name": destination.name,
            "ownership": destination.ownership, "currency": destination.currency,
        },
        "received_on": received_on,
        "amount_cents": amount_cents,
        "business_cents": business_cents,
        "personal_cents": personal_cents,
        "remaining_cents": list(remaining),
        "lines": [
            {"account_id": line.account_id, "direction": line.direction,
             "amount_cents": line.amount_cents, "currency": line.currency, "memo": line.memo}
            for line in lines
        ],
        "accounts": [
            {"id": account.pk, "code": account.code, "label": account.label}
            for account in accounts
        ],
        "reconciliations": [
            {"id": row.pk, "status": row.status, "period_start": row.period_start,
             "period_end": row.period_end}
            for row in reconciliations
        ],
        "checkpoint": checkpoint,
        "purchase": (
            None if purchase is None else
            {"id": purchase.pk, "purchase_date": purchase.purchase_date,
             "amount_cents": purchase.amount_cents,
             "allocations": purchase.allocations.count(),
             "legacy_invoices": purchase.legacy_invoices.count()}
        ),
        "billing_review_required": billing_review_required,
        "reason": reason,
        "evidence": evidence,
    }
    canonical = json.dumps(payload, default=str, sort_keys=True)
    return salted_hmac(DIGEST_SALT, canonical, algorithm="sha256").hexdigest()


def confirm_expense_refund(capture_id, *, request_id, destination_account_id, received_on,
                           amount_cents, business_cents, personal_cents, reason, evidence="",
                           actor, expected_digest) -> ExpenseRefund:
    """Confirm one previewed vendor refund: re-derive the plan, post it once.

    No chart mutation (no ``ensure_chart``): rebuild the read-only plan through
    the same builder ``prepare_expense_refund`` uses, compare the re-derived
    digest with ``expected_digest`` in constant time, and post exactly the
    previewed lines in one transaction. A same-facts replay of ``request_id``
    returns the stored refund; changed facts conflict. Conflicts are retried.
    """
    if (not isinstance(expected_digest, str) or len(expected_digest) != 64
            or not HEX_DIGITS.issuperset(expected_digest)):
        raise ExpenseRefundError("expected_digest must be a 64-character hex digest.")
    try:
        request_uuid = uuid.UUID(str(request_id))
    except (ValueError, TypeError) as exc:
        raise ExpenseRefundError(f"request_id {request_id!r} is not a valid UUID.") from exc
    reason = (reason or "").strip()

    last_conflict: OperationalError | None = None
    for attempt in range(MAX_CONFIRM_ATTEMPTS):
        try:
            with transaction.atomic():
                return _confirm_expense_refund_once(
                    capture_id, request_uuid=request_uuid,
                    destination_account_id=destination_account_id, received_on=received_on,
                    amount_cents=amount_cents, business_cents=business_cents,
                    personal_cents=personal_cents, reason=reason, evidence=evidence,
                    actor=actor, expected_digest=expected_digest)
        except OperationalError as exc:
            if not db_conflicts.is_serialization_conflict(exc):
                raise
            last_conflict = exc
            # The atomic block has unwound; back off so a retry does not re-collide.
            if attempt + 1 < MAX_CONFIRM_ATTEMPTS:
                sleep(0.025 * (2 ** attempt))

    raise ExpenseRefundError(
        "Vendor refund confirmation kept conflicting with concurrent writes; "
        "reload the preview and confirm again.") from last_conflict


def _confirm_expense_refund_once(capture_id, *, request_uuid, destination_account_id,
                                 received_on, amount_cents, business_cents, personal_cents,
                                 reason, evidence, actor, expected_digest) -> ExpenseRefund:
    """One complete confirm attempt: replay check, plan rebuild, post, record.

    Runs inside the caller's ``transaction.atomic`` block; any failure unwinds it.
    """
    existing = ExpenseRefund.objects.filter(request_id=request_uuid).first()
    if existing is not None:
        # A replay returns the stored refund only on a constant-time digest
        # match AND facts exactly equal to the stored row's facts.
        stored_facts = (
            str(existing.review.capture_id), str(existing.destination_account_id),
            existing.received_on, existing.amount_cents, existing.business_cents,
            existing.personal_cents, existing.reason, existing.evidence)
        submitted_facts = (
            str(capture_id), str(destination_account_id), received_on, amount_cents,
            business_cents, personal_cents, reason, evidence)
        if (existing.preview_digest and constant_time_compare(
                existing.preview_digest, expected_digest) and submitted_facts == stored_facts):
            return existing
        raise ExpenseRefundError(
            "A vendor refund with this request id is already recorded and the "
            "submitted facts differ; offset a wrong refund with a new reviewed one.")

    plan = _build_refund_plan(
        capture_id, request_id=request_uuid, destination_account_id=destination_account_id,
        received_on=received_on, amount_cents=amount_cents, business_cents=business_cents,
        personal_cents=personal_cents, reason=reason, evidence=evidence)
    if not constant_time_compare(plan.digest, expected_digest):
        raise ExpenseRefundError(
            "The refund preview changed since it was shown; nothing was posted. "
            "Re-prepare the refund and confirm the new preview.")

    event_key = f"evt-expense-refund-{plan.request_id}"
    try:
        result = posting.post_event(
            event_key=event_key, revision=1, currency=plan.review.currency,
            economic_date=plan.received_on, actor=actor, reason=plan.reason,
            lines=list(plan.lines), no_business_posting=not plan.lines,
            source_refs=[{"kind": "expense_capture", "ref": str(capture_id)},
                         {"kind": "expense_vendor_refund", "ref": str(plan.request_id)}],
        )
    except posting.PostingError as exc:
        raise ExpenseRefundError(str(exc)) from exc
    if result is None or result.posting_record_id is None:
        raise ExpenseRefundError("The posting layer returned no posting record id; the "
                                 "vendor refund was not recorded.")

    refund = ExpenseRefund.objects.create(
        request_id=plan.request_id, review=plan.review,
        original_posting=plan.basis.posting_record,
        destination_account=plan.destination_account, received_on=plan.received_on,
        amount_cents=plan.amount_cents, business_cents=plan.business_cents,
        personal_cents=plan.personal_cents, currency=plan.review.currency,
        billing_review_required=plan.billing_review_required, evidence=plan.evidence,
        actor=actor, reason=plan.reason, preview_digest=plan.digest,
        posting_record_id=result.posting_record_id,
    )
    if plan.reconciliations:
        ledger_corrections._mark_recheck(list(plan.reconciliations), PERIOD)
        ledger_corrections._record_impact(
            event_key, 1, "expense_refund", actor, plan.reason,
            sorted({account.code for account in plan.accounts}), plan.received_on,
            plan.received_on, PERIOD)
    return refund
