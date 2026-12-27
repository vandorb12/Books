"""Link confirmed wholly business expense captures to reimbursable purchases (M5-003).

A confirmed, wholly business capture becomes a dated client purchase so the amount can be
recharged. "Wholly business" is judged on the expense's current recorded basis — the
confirmed review, or its latest auditable correction when one was recorded — through the
same read-only criteria the billing guard uses (core.purchases.review_billing_blocker),
so a review corrected after the fact is judged on the newest recorded facts and never on
a superseded row. The link is one-way, idempotent for the same client/engagement, preserves existing
purchase facts and writes no journal entry. The capture's current receipt joins the purchase
workflow as a ReceiptDocument metadata row over the same content-addressed protected bytes
(both models share core.purchases._receipt_dir): no storage writes, no duplicated bytes, only
the current version copied while the capture keeps every version. A capture receipt is
optional per M2; purchases link without one and the copy step is skipped when absent.
get_purchase_recovery is a read-only view: recovery is reported only from active allocations
(PurchaseAllocation.amount_cents_snapshot), the current issued PDF snapshot and confirmed
receipt component reviews attached to direct payment applications, and it never writes.
"""
from __future__ import annotations

from time import sleep

from django.core.exceptions import ValidationError
from django.db import OperationalError, transaction
from django.db.models import Sum

from core.db_conflicts import is_serialization_conflict
from core.expenses import ExpenseServiceError, verify_capture_receipt_hash
from core.models import (
    Client,
    Engagement,
    ExpenseCapture,
    ExpenseReview,
    PaymentApplication,
    PostingRecord,
    ReceiptComponentReview,
)
from core.purchases import (
    attach_capture_receipt_to_purchase,
    create_purchase,
    review_billing_blocker,
)

MAX_LINK_ATTEMPTS = 3


class ExpenseReimbursementError(ValidationError):
    """Actionable reimbursement conflict the owner must resolve in the UI."""


def link_expense_to_purchase(capture_id, *, client_id, engagement_id=None):
    """Return the ReimbursablePurchase linked to a confirmed business capture."""
    last_conflict: OperationalError | None = None
    for attempt in range(MAX_LINK_ATTEMPTS):
        try:
            with transaction.atomic():
                return _link_once(capture_id, client_id=client_id, engagement_id=engagement_id)
        except OperationalError as exc:
            if not is_serialization_conflict(exc):
                raise
            last_conflict = exc
            # The atomic block has unwound; brief backoff avoids re-colliding.
            if attempt + 1 < MAX_LINK_ATTEMPTS:
                sleep(0.025 * (2 ** attempt))
    raise ExpenseReimbursementError(
        "Expense reimbursement linking kept conflicting with concurrent writes; reload "
        "the capture and link it again."
    ) from last_conflict


def _link_once(capture_id, *, client_id, engagement_id):
    capture = ExpenseCapture.objects.filter(pk=capture_id).first()
    if capture is None:
        raise ExpenseReimbursementError(f"Expense capture {capture_id} was not found.")

    # Replay is matched by IDs before the active rules, so re-linking a capture already
    # linked to this client/engagement stays idempotent even if either has since been
    # deactivated; only a new link must satisfy the active rules below.
    existing = getattr(capture, "linked_purchase", None)
    if existing is not None:
        if existing.client_id == client_id and existing.engagement_id == engagement_id:
            return existing
        raise ExpenseReimbursementError(
            "Already reimbursed through a different client or engagement; correct the "
            "existing purchase instead of re-linking."
        )

    client = Client.objects.filter(pk=client_id).first()
    if client is None:
        raise ExpenseReimbursementError(f"Client {client_id} was not found.")
    _require_active(client, "Client")

    engagement = None
    if engagement_id is not None:
        engagement = Engagement.objects.filter(pk=engagement_id).first()
        if engagement is None:
            raise ExpenseReimbursementError(f"Engagement {engagement_id} was not found.")
        _require_active(engagement, "Engagement")
        if engagement.client_id != client.id:
            raise ExpenseReimbursementError(
                f"Engagement {engagement_id} belongs to a different client than the one chosen."
            )

    review = ExpenseReview.objects.filter(capture=capture).first()
    if review is None:
        raise ExpenseReimbursementError("Confirm the expense review before reimbursing.")

    # One acceptance decision, made on the expense's current recorded basis: the
    # confirmed review, or its latest auditable correction when one was recorded.
    # A reviewed decision is immutable, so a mixed review later corrected to
    # wholly business — or a wholly business review later corrected to mixed —
    # stands or falls on the newest recorded facts, never on the superseded
    # original row. The basis must carry no personal cents, its business part must
    # be the whole capture amount, no vendor refund may touch it, and its posting
    # chain must be unambiguous; otherwise the recharge amount is undecided and no
    # purchase is created at all — the capture stays a Needs Review item instead of
    # becoming a billable line. (core.purchases.review_billing_blocker is the same
    # criteria that stops an already-linked purchase from being added to an
    # invoice, and the same one the reimbursement page uses to decide whether to
    # offer this form at all.)
    blocked = review_billing_blocker(capture, review, capture.amount_cents)
    if blocked is not None:
        if blocked["kind"] == "vendor_refunds":
            raise ExpenseReimbursementError(
                f"This expense carries {blocked['refund_count']} recorded vendor refund(s) "
                f"totalling {blocked['refunded_cents']} cents "
                f"({blocked['refunded_business_cents']} business / "
                f"{blocked['refunded_personal_cents']} personal), most recently received on "
                f"{blocked['latest_refund_date']}. The vendor money changed what the business "
                "actually paid, and no accepted rule decides what part of this expense should "
                "still be recharged to a client. Review the refunds first; the expense cannot "
                "be reimbursed as a purchase yet."
            )
        if blocked["kind"] == "not_wholly_business":
            basis_row = blocked["basis_row"]
            source = (
                f"correction {basis_row.request_id} (effective {basis_row.effective_date})"
                if blocked["corrected"]
                else "the confirmed review"
            )
            raise ExpenseReimbursementError(
                f"This expense now records {blocked['basis_total_cents']} cents through "
                f"{source} as {blocked['basis_business_cents']} cents business and "
                f"{blocked['basis_personal_cents']} cents personal. Only a wholly business "
                "expense can be reimbursed as a client purchase; correct the split first."
            )
        raise ExpenseReimbursementError(
            f"{blocked['chain_detail']}. The books cannot show what part of this expense is "
            "still a wholly business cost, so it cannot be reimbursed as a client purchase "
            "until the posting chain is reviewed."
        )

    # A current receipt is optional per M2: link without one when absent, and only verify
    # the current receipt's hash when the capture actually carries it.
    evidence = capture.current_evidence
    if evidence is not None:
        try:
            hash_matches = verify_capture_receipt_hash(evidence)
        except ExpenseServiceError as exc:
            raise ExpenseReimbursementError(
                "The stored receipt file is missing from protected storage; re-upload it "
                "before reimbursing."
            ) from exc
        if not hash_matches:
            raise ExpenseReimbursementError(
                "The stored receipt no longer matches its recorded hash; re-upload it first."
            )

    purchase = create_purchase(
        client=client,
        purchase_date=capture.capture_date,
        description=capture.description or capture.vendor,
        amount_cents=capture.amount_cents,
        engagement=engagement,
        vendor=capture.vendor,
        business_purpose=capture.business_purpose,
    )
    capture.linked_purchase = purchase
    capture.save(update_fields=["linked_purchase"])

    if evidence is not None:
        attach_capture_receipt_to_purchase(purchase, evidence)
    return purchase


RECOVERY_LABELS = {
    "unbilled": "Not billed",
    "reserved": "Reserved on a draft invoice",
    "billed": "Billed, awaiting recovery",
    "needs_review": "Recovery needs review",
    "resolved": "Reimbursement recovered",
}


def get_purchase_recovery(purchase):
    """Return the read-only reimbursement recovery state for a reimbursable purchase.

    Recovery is derived only from active PurchaseAllocation rows (amount_cents_snapshot),
    the frozen purchase snapshot on the current issued PDF, and confirmed receipt
    component reviews attached to direct payment applications. Nothing is written,
    posted, or marked here; every amount is exact integer cents.
    """
    from core.receivables import confirmed_applications, is_active_receivable

    active = list(purchase.allocations.filter(is_active=True).select_related("invoice"))
    if not active:
        if purchase.legacy_invoices.exists():
            return _recovery_result(
                "needs_review", None, 0, None, None,
                "A legacy invoice references this purchase, but invoice coverage alone "
                "never proves a reimbursement receipt was recovered.",
            )
        if purchase.allocations.filter(is_active=False).exists():
            return _recovery_result(
                "needs_review", None, 0, None, None,
                "Historical allocations exist without an active reservation; review them "
                "before re-billing this purchase.",
            )
        return _recovery_result(
            "unbilled", None, 0, None, None,
            "No active allocation reserves or bills this purchase.",
        )

    draft = [a for a in active if a.invoice.status == "draft" and a.invoice.abandoned_at is None]
    issued = [a for a in active if a not in draft]
    if draft and not issued:
        reserved_cents = draft[0].amount_cents_snapshot
        return _recovery_result(
            "reserved", draft[0].invoice, reserved_cents, None, None,
            f"A draft invoice already reserves {reserved_cents} cents for this purchase.",
        )
    if draft:
        return _recovery_result(
            "needs_review", draft[0].invoice, 0, None, None,
            "This purchase is both reserved on a draft invoice and billed on an issued "
            "invoice; review the allocations.",
        )
    if len(issued) > 1 or len({a.invoice_id for a in issued}) > 1:
        return _recovery_result(
            "needs_review", issued[0].invoice, 0, None, None,
            "This purchase has more than one active allocation on issued invoices; review "
            "them before reporting recovery.",
        )

    invoice = issued[0].invoice
    if not is_active_receivable(invoice):
        return _recovery_result(
            "needs_review", invoice, issued[0].amount_cents_snapshot, None, None,
            "The issued invoice is not an active receivable, so its recovery cannot be "
            "evaluated yet; review its lifecycle.",
        )

    # Recovery may only be reported against the frozen purchase snapshot of a real
    # issued PDF: the current version's per-purchase cents must equal every active
    # allocation exactly and sum exactly to the invoice's frozen reimbursements.
    frozen = invoice.frozen_reimbursements_cents
    pdf = invoice.pdf_versions.filter(is_current=True).first()
    snapshot_map = _snapshot_purchase_map(pdf)
    if isinstance(snapshot_map, str):
        return _recovery_result(
            "needs_review", invoice, issued[0].amount_cents_snapshot, None, None, snapshot_map
        )
    allocation_map = {
        a.purchase_id: a.amount_cents_snapshot
        for a in invoice.purchase_allocations.filter(is_active=True)
    }
    if snapshot_map != allocation_map or sum(snapshot_map.values()) != frozen:
        return _recovery_result(
            "needs_review", invoice, issued[0].amount_cents_snapshot, None, None,
            "The active allocations do not match the frozen purchase snapshot on the "
            f"current issued PDF exactly (snapshot total {sum(snapshot_map.values())} "
            f"cents vs frozen reimbursements {frozen} cents).",
        )
    billed_cents = snapshot_map[purchase.pk]

    # Only confirmed direct payment facts may mark recovery: one applied application
    # per payment, with a clean receipt component review and live journal entry.
    applications = confirmed_applications(invoice)["applications"]
    by_payment = {}
    for app in applications:
        by_payment.setdefault(app.payment_id, []).append(app)

    reimb_total = 0
    ambiguous_reason = None
    for payment_id, payment_apps in by_payment.items():
        app = payment_apps[0]
        blocked = _application_blocker(app, invoice, payment_id)
        if blocked is None and len(payment_apps) > 1:
            blocked = (
                f"Payment {payment_id} has multiple applications on this invoice; defer "
                "recovery attribution."
            )
        if blocked is None:
            review = (
                ReceiptComponentReview.objects
                .select_related("posting_record__entry")
                .filter(payment_id=payment_id)
                .first()
            )
            if review is None:
                blocked = (
                    f"Payment {payment_id} has no confirmed receipt component review."
                )
        if blocked is None:
            record = review.posting_record
            entry = record.entry
            if (
                record.status != "posted"
                or record.entry_id is None
                or entry.reversed_by.exists()
                or entry.replaced_by.exists()
                or PostingRecord.objects.filter(event_key=record.event_key)
                .exclude(pk=record.pk).exists()
            ):
                blocked = (
                    f"Payment {payment_id} receipt review posting is missing, corrected, "
                    "reversed, or duplicated; it cannot mark a recovery."
                )
        if blocked is None and review.reimbursement_cents > 0:
            credited = (
                entry.lines.filter(account__code="4100", direction="credit")
                .aggregate(total=Sum("amount_cents"))["total"] or 0
            )
            if credited != review.reimbursement_cents:
                blocked = (
                    f"Payment {payment_id} journal credit on account 4100 ({credited} "
                    f"cents) does not equal the approved reimbursement "
                    f"({review.reimbursement_cents} cents)."
                )
        if blocked is None:
            components = review.service_cents + review.reimbursement_cents
            if app.amount_cents != components:
                blocked = (
                    f"Payment {payment_id} applies {app.amount_cents} cents, which does "
                    f"not match its reviewed service and reimbursement components "
                    f"({components} cents)."
                )
        if blocked is not None:
            ambiguous_reason = ambiguous_reason or blocked
            continue
        reimb_total += review.reimbursement_cents  # each payment is summed exactly once

    grouped = len(snapshot_map)
    if ambiguous_reason is not None:
        return _recovery_result(
            "needs_review", invoice, billed_cents, None,
            reimb_total if reimb_total > 0 else None, ambiguous_reason
        )
    if reimb_total == frozen:
        return _recovery_result(
            "resolved", invoice, billed_cents, billed_cents, frozen,
            f"Verified receipt components recover the full {frozen} cents frozen across "
            f"{grouped} grouped purchase(s) on this invoice.",
        )
    if reimb_total == 0:
        return _recovery_result(
            "billed", invoice, billed_cents, 0, 0,
            "No confirmed receipt component has recovered this purchase's reimbursement; "
            "it stays billed and awaits recovery.",
        )
    if grouped == 1:
        return _recovery_result(
            "billed", invoice, billed_cents, reimb_total, reimb_total,
            f"Verified receipts recover {reimb_total} of the {billed_cents} billed cents; "
            f"{billed_cents - reimb_total} cents remain unrecovered.",
        )
    return _recovery_result(
        "needs_review", invoice, billed_cents, None, reimb_total,
        f"Verified receipts recover {reimb_total} cents at invoice level across {grouped} "
        "grouped purchases; item-level attribution needs review.",
    )


def _snapshot_purchase_map(pdf):
    """Return {purchase_id: cents} from the current PDF snapshot, or a reason string."""
    if pdf is None:
        return (
            "No current issued PDF exists for this invoice, so its frozen reimbursements "
            "cannot be verified."
        )
    snapshot = pdf.snapshot
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("purchases"), list):
        return (
            "The current issued PDF has no usable purchase snapshot, so its frozen "
            "reimbursements cannot be verified."
        )
    result = {}
    for entry in snapshot["purchases"]:
        if not isinstance(entry, dict):
            return "The issued PDF purchase snapshot contains a malformed entry."
        purchase_id = entry.get("purchase_id")
        cents = entry.get("cents")
        if (
            isinstance(purchase_id, bool) or not isinstance(purchase_id, int) or purchase_id <= 0
            or isinstance(cents, bool) or not isinstance(cents, int) or cents <= 0
        ):
            return (
                "The issued PDF purchase snapshot contains a malformed purchase_id or "
                "cents value; review the invoice before reporting recovery."
            )
        if purchase_id in result:
            return (
                "The issued PDF snapshot lists the same purchase more than once; review "
                "the invoice before reporting recovery."
            )
        result[purchase_id] = cents
    return result


def _application_blocker(app, invoice, payment_id):
    """Return why this payment application cannot support a recovery, or None if it can."""
    if app.funding_kind != "direct":
        return (
            f"Payment {payment_id} is applied with {app.funding_kind} funding, not direct "
            "funding; its provenance needs review before marking a recovery."
        )
    if app.invoice_id != invoice.pk:
        return f"Payment application {app.pk} is not linked to this invoice."
    if app.payment_id is None or app.payment is None:
        return f"Payment {payment_id} application does not expose its payment record."
    if app.payment.applications.filter(status="applied").exclude(pk=app.pk).exists():
        return (
            f"Payment {payment_id} carries more than one applied application; defer "
            "recovery attribution."
        )
    if app.payment.correction_credits.exists():
        return (
            f"Payment {payment_id} carries correction credits; recovery cannot be marked "
            "from corrected money."
        )
    if app.payment.refunds.filter(status="disbursed").exists():
        return (
            f"Payment {payment_id} has a disbursed refund; recovery cannot be marked "
            "from returned money."
        )
    return None




def _recovery_result(state, invoice, billed_cents, recovered_cents, invoice_recovered_cents, reason):
    return {
        "state": state,
        "label": RECOVERY_LABELS[state],
        "invoice": invoice,
        "billed_cents": int(billed_cents),
        "recovered_cents": None if recovered_cents is None else int(recovered_cents),
        "invoice_recovered_cents": (
            None if invoice_recovered_cents is None else int(invoice_recovered_cents)
        ),
        "reason": reason,
    }


def _require_active(instance, label):
    if hasattr(instance, "is_active") and not instance.is_active:
        raise ExpenseReimbursementError(f"{label} {instance.pk} is not active.")
