"""M3-001 receivables projection service.

Controlling documents: M3_001_TICKET.md, M3_ROADMAP.md (DEC-M3-QUEUE-001,
DEC-M3-RECEIPT-001), M0_INVOICE_CONTRACT.md (invoice lifecycle is separate
from payment status), M0_ACCOUNTING_CONTRACT.md (operational receivables;
an issued but unpaid invoice is not cash-basis revenue), M0_ACCEPTANCE.md
A-01/A-02/A-14/A-17.

This module is the single calculation interface the Receivables page uses.
Balance and payment status are DERIVED from the immutable invoice snapshot
amount plus confirmed payment applications. There is no writable "paid" flag
(M0_INVOICE_CONTRACT.md; roadmap rule 7).

M3-001 boundary: no payment model exists yet, so `confirmed_applications`
returns zero applied for every invoice and the full frozen amount shows as
outstanding. M3-002 extends that one function with confirmed receipts/credit
applications; the projection, aging and view code stay unchanged.

Reading this module (and the receivables view) must never create receipts,
payments, journal entries, or state transitions (M3-001 R5).
"""

import datetime

from django.db.models import Prefetch

from .models import (
    APPLICATION_APPLIED,
    CLIENT_PAYMENT_RECEIVED,
    INVOICE_STATUS_DRAFT,
    INVOICE_STATUS_FINALIZED,
    INVOICE_STATUS_SUBMITTED,
    INVOICE_STATUS_VOID,
    Invoice,
    LegacyInvoice,
    PaymentApplication,
    WORK_WEEK_CONFIRMED,
    WorkWeek,
)

# --- Derived payment status (separate from invoice lifecycle status) ---------

PAYMENT_STATUS_UNPAID = "unpaid"
PAYMENT_STATUS_PARTIAL = "partially_paid"
PAYMENT_STATUS_PAID = "paid"

PAYMENT_STATUS_LABELS = {
    PAYMENT_STATUS_UNPAID: "Unpaid",
    PAYMENT_STATUS_PARTIAL: "Partially Paid",
    PAYMENT_STATUS_PAID: "Paid",
}

# --- Proposed aging buckets (M3-001 scope item 2) -----------------------------

AGING_CURRENT = "current"
AGING_1_30 = "1_30"
AGING_31_60 = "31_60"
AGING_61_90 = "61_90"
AGING_91_PLUS = "91_plus"

AGING_BUCKETS = [AGING_CURRENT, AGING_1_30, AGING_31_60, AGING_61_90, AGING_91_PLUS]

AGING_LABELS = {
    AGING_CURRENT: "Current (not yet due)",
    AGING_1_30: "1–30 days past due",
    AGING_31_60: "31–60 days past due",
    AGING_61_90: "61–90 days past due",
    AGING_91_PLUS: "91+ days past due",
}


def aging_bucket(days_past_due: int) -> str:
    """Bucket one past-due day count into the proposed aging buckets."""
    if days_past_due <= 0:
        return AGING_CURRENT
    if days_past_due <= 30:
        return AGING_1_30
    if days_past_due <= 60:
        return AGING_31_60
    if days_past_due <= 90:
        return AGING_61_90
    return AGING_91_PLUS


# --- Payment application seam (extended by M3-002) ----------------------------


def confirmed_applications(invoice: Invoice) -> dict:
    """Confirmed money applied to one invoice, in integer cents.

    M3-002 rule (RECOVERY_HANDOFF review item 2; LOCKED M3-DEST-001;
    DEC-M3-EVIDENCE-001): only applications that are currently `applied`
    (never reversed) AND funded by a `received`/confirmed ClientPayment
    (never a pending payment notice) may reduce an invoice balance. Pending
    evidence and reversed money are counted as zero here.

    Client-credit applications arrive in M3-003 and will be added to this
    same projection; until then only PaymentApplication rows count.
    """
    from . import models as core_models

    application_model = getattr(core_models, "PaymentApplication", None)
    if application_model is None:
        return {"applied_cents": 0, "applications": []}
    rows = list(
        application_model.objects.filter(
            invoice=invoice,
            status=core_models.APPLICATION_APPLIED,
            payment__status=core_models.CLIENT_PAYMENT_RECEIVED,
        ).select_related("payment")
    )
    applied = sum(int(getattr(row, "amount_cents", 0)) for row in rows)
    return {"applied_cents": applied, "applications": rows}


# --- Invoice projection -------------------------------------------------------


def invoice_total_cents(invoice: Invoice) -> int:
    """The amount the receivables projection uses.

    Finalized/submitted invoices use the immutable frozen snapshot
    (M2-005/M2-006). A draft has no frozen total; its current computed total
    is used only so a draft can be shown informationally — drafts are not
    active A/R.
    """
    if invoice.frozen_total_cents is not None:
        return int(invoice.frozen_total_cents)
    return int(invoice.total_cents)


def is_active_receivable(invoice: Invoice) -> bool:
    """True when this invoice belongs in current active A/R.

    - Drafts are building records, not receivables.
    - Void invoices and retracted/replaced originals (superseded_by set)
      leave active A/R but stay searchable (M3-001 scope item 4).
    - A replacement becomes the active invoice in its chain only once it is
      itself finalized/submitted; while it is still a draft it is not yet
      an active receivable.
    - A retracted invoice (retracted_at set) leaves active A/R immediately,
      even in the intermediate state where a linked replacement has not yet
      been created and superseded_by is still empty (RECOVERY_HANDOFF review
      item 1; M3_001_TICKET scope item 4).
    """
    if invoice.status not in (INVOICE_STATUS_FINALIZED, INVOICE_STATUS_SUBMITTED):
        return False
    if invoice.superseded_by_id is not None:
        return False
    if invoice.retracted_at is not None:
        return False
    return True


def is_awaiting_submission(invoice: Invoice) -> bool:
    """LOCKED DEC-M3-QUEUE-001: finalized but unsubmitted invoices stay in
    Awaiting submission even when their accepted due date is past."""
    return (
        invoice.status == INVOICE_STATUS_FINALIZED
        and invoice.submission_date is None
        and invoice.superseded_by_id is None
    )


def invoice_projection(invoice: Invoice, as_of: datetime.date, *, applied=None) -> dict:
    """Derived receivables projection for one invoice as of a civil date.

    Returns: total_cents, applied_cents, balance_cents, payment_status,
    payment_status_label, due_date, awaiting_submission, due_date_passed,
    is_overdue, days_past_due, aging_bucket, aging_label, active.
    """
    total = invoice_total_cents(invoice)
    if applied is None:
        applied = confirmed_applications(invoice)["applied_cents"]
    # SQLite-safe cap: applications can never drive a balance negative here;
    # M3-002 caps funding consumption at the service/constraint layer.
    balance = max(total - applied, 0)

    if total > 0 and balance == 0:
        payment_status = PAYMENT_STATUS_PAID
    elif applied > 0:
        payment_status = PAYMENT_STATUS_PARTIAL
    else:
        payment_status = PAYMENT_STATUS_UNPAID

    awaiting = is_awaiting_submission(invoice)
    active = is_active_receivable(invoice)
    submitted = invoice.status == INVOICE_STATUS_SUBMITTED
    due_date = invoice.due_date

    # Aging applies only to submitted invoices with a positive balance. A
    # finalized-but-unsubmitted invoice is never called overdue, even when its
    # accepted due date has passed (LOCKED DEC-M3-QUEUE-001).
    days_past_due = 0
    if active and submitted and balance > 0 and due_date is not None and as_of > due_date:
        days_past_due = (as_of - due_date).days

    # An unsubmitted invoice may show a past accepted due date without being
    # called submitted/overdue (M3-001 scope item 1; DEC-M3-QUEUE-001).
    due_date_passed = bool(due_date is not None and as_of > due_date)
    is_overdue = bool(days_past_due > 0)

    return {
        "invoice": invoice,
        "total_cents": total,
        "applied_cents": applied,
        "balance_cents": balance,
        "payment_status": payment_status,
        "payment_status_label": PAYMENT_STATUS_LABELS[payment_status],
        "due_date": due_date,
        "awaiting_submission": awaiting,
        "due_date_passed": due_date_passed,
        "is_overdue": is_overdue,
        "days_past_due": days_past_due,
        "aging_bucket": aging_bucket(days_past_due) if (active and submitted) else AGING_CURRENT,
        "aging_label": AGING_LABELS[aging_bucket(days_past_due)] if is_overdue else AGING_LABELS[AGING_CURRENT],
        "active": active,
    }


# --- Receivables page data ----------------------------------------------------


def _historical_invoices():
    """Retracted/replaced/voided records: searchable, outside active A/R."""
    from django.db.models import Q

    return (
        Invoice.objects.select_related("client", "superseded_by")
        .filter(
            Q(status=INVOICE_STATUS_VOID)
            | Q(superseded_by__isnull=False)
            | Q(retracted_at__isnull=False)
            | Q(status=INVOICE_STATUS_DRAFT, replacement_for__isnull=False)
        )
        .order_by("-updated_at")
    )


def available_client_funds() -> list[dict]:
    """Derived per-client available client funds (M3-003).

    Groups confirmed received receipts by client and shows each receipt's
    applied/reserved/available cents with its preserved purpose. Available funds
    are the unapplied remainder of real receipts — never a fabricated payment.
    Pending refund reservations are shown separately so they are visible but not
    spendable. Read-only; creates no money movement.
    """
    from . import models as core_models
    from .funds import payment_funds_summary

    payments = (
        core_models.ClientPayment.objects
        .select_related("client", "classification")
        .prefetch_related("correction_credits")
        .filter(status=core_models.CLIENT_PAYMENT_RECEIVED)
        .order_by("client__name", "-recorded_at")
    )
    grouped: dict = {}
    for payment in payments:
        grouped.setdefault(payment.client, []).append(payment_funds_summary(payment))

    result = []
    for client, rows in grouped.items():
        available = sum(r["available_cents"] for r in rows)
        reserved = sum(r["reserved_cents"] for r in rows)
        if available or reserved:
            result.append(
                {
                    "client": client,
                    "payments": rows,
                    "available_cents": available,
                    "reserved_cents": reserved,
                }
            )
    result.sort(key=lambda item: item["client"].name)
    return result


# --- Reviewed legacy archive projection (M3-005) ------------------------------

LEGACY_STATUS_LABELS = {
    "unknown_balance": "Unknown balance — needs review",
    "externally_settled": "Externally settled (no new application)",
    "covered": "Covered by new evidence",
    "open": "Open reviewed balance",
    "needs_review": "Not yet reviewed — needs review",
}


def legacy_applied_cents(legacy: LegacyInvoice) -> int:
    """Confirmed money applied to a reviewed legacy archive (M3-005 common target)."""
    from django.db.models import Sum

    result = PaymentApplication.objects.filter(
        legacy_invoice=legacy,
        status=APPLICATION_APPLIED,
        payment__status=CLIENT_PAYMENT_RECEIVED,
    ).aggregate(total=Sum("amount_cents"))
    return int(result["total"] or 0)


def legacy_projection(legacy: LegacyInvoice, as_of: datetime.date) -> dict:
    """Derived view of one reviewed legacy archive.

    The reviewed known balance is the baseline and is never overwritten by new
    applications (M3_005_TICKET behavior 1–3). New confirmed applications reduce a
    *derived remaining* only; they never rewrite the reviewed baseline and never
    invent a dated cash event for the unknown original history. An externally
    settled or unknown-balance archive is a reconstruction gap, not an ordinary
    receivable, and cannot receive an ordinary application.

    R9: an archive that has not been reviewed yet (`reviewed_at` is null) is a
    review-queue gap regardless of any imported balance. It is never shown or
    counted as an "Open reviewed balance"; it stays in the reconstruction/review
    queue and outside reviewed totals and applicable targets until a reviewer
    establishes the baseline.
    """
    applied = legacy_applied_cents(legacy)
    known_balance = legacy.known_balance_cents
    if legacy.reviewed_at is None:
        status = "needs_review"
        remaining = None
    elif known_balance is None:
        status = "unknown_balance"
        remaining = None
    elif legacy.externally_settled:
        status = "externally_settled"
        remaining = None
    else:
        remaining = max(int(known_balance) - applied, 0)
        status = "covered" if remaining == 0 else "open"
    due_date = legacy.due_date
    is_overdue = bool(remaining and due_date and due_date < as_of)
    return {
        "legacy": legacy,
        "known_balance_cents": known_balance,
        "applied_cents": applied,
        "remaining_cents": remaining,
        "status": status,
        "status_label": LEGACY_STATUS_LABELS[status],
        "evidence_label": legacy.evidence_label,
        "payment_history_unknown": legacy.payment_history_unknown,
        "externally_settled": legacy.externally_settled,
        "needs_reconstruction": status in ("unknown_balance", "externally_settled", "needs_review"),
        "is_overdue": is_overdue,
        "due_date": due_date,
    }


def unallocated_weeks():
    """Load exact signed adjustments once for each read-only queue."""
    return (WorkWeek.objects.filter(status=WORK_WEEK_CONFIRMED, allocations__isnull=True)
            .exclude(legacy_coverage__is_reviewed=True)
            .prefetch_related(Prefetch("adjustments", to_attr="queue_adjustments")))


def unbilled_work_count() -> int:
    """Confirmed positive-hour weeks not allocated and not legacy-covered.

    Mirrors M2's existing unbilled queue (core.views.workweek_unbilled_list)
    for the attention count only; the page links to that queue instead of
    recreating its selection logic (M3_001_TICKET.md dependency check).
    """
    return sum(1 for ww in unallocated_weeks() if ww.effective_hours > 0)


def build_receivables(as_of: datetime.date) -> dict:
    """Assemble every Receivables section as of one civil date.

    Read-only: no receipt, payment, journal, or state transition is created.
    """
    active_rows = []
    awaiting = []
    open_submitted = []
    paid = []
    applications = PaymentApplication.objects.filter(
        status=APPLICATION_APPLIED, payment__status=CLIENT_PAYMENT_RECEIVED)
    invoices = Invoice.objects.select_related("client").prefetch_related(
        Prefetch("payment_applications", queryset=applications, to_attr="queue_applications"))
    for invoice in invoices:
        if not is_active_receivable(invoice):
            continue
        projection = invoice_projection(
            invoice, as_of, applied=sum(a.amount_cents for a in invoice.queue_applications))
        active_rows.append(projection)
        if projection["awaiting_submission"]:
            awaiting.append(projection)
        elif projection["payment_status"] == PAYMENT_STATUS_PAID:
            paid.append(projection)
        else:
            open_submitted.append(projection)

    aging_groups = {bucket: [] for bucket in AGING_BUCKETS}
    for projection in open_submitted:
        aging_groups[projection["aging_bucket"]].append(projection)
    for bucket in aging_groups:
        aging_groups[bucket].sort(key=lambda p: (p["invoice"].client.name, p["invoice"].number or ""))
    awaiting.sort(key=lambda p: (p["invoice"].client.name, p["invoice"].number or ""))
    paid.sort(key=lambda p: (p["invoice"].client.name, p["invoice"].number or ""))

    historical = [
        {
            "invoice": invoice,
            "total_cents": invoice_total_cents(invoice),
            "kind": (
                "Void" if invoice.status == INVOICE_STATUS_VOID
                else "Replaced (historical)" if invoice.superseded_by_id is not None
                else "Retracted (awaiting replacement)" if invoice.retracted_at is not None
                else "Replacement draft in progress"
            ),
        }
        for invoice in _historical_invoices()
    ]

    legacy_rows = [
        legacy_projection(legacy, as_of)
        for legacy in LegacyInvoice.objects.select_related("client").order_by("-issue_date", "-created_at")
    ]
    legacy_open = [row for row in legacy_rows if row["status"] == "open"]
    legacy_covered = [row for row in legacy_rows if row["status"] == "covered"]
    legacy_reconstruction = [row for row in legacy_rows if row["needs_reconstruction"]]
    legacy_outstanding_cents = sum(row["remaining_cents"] or 0 for row in legacy_open)

    overdue = [p for p in open_submitted if p["is_overdue"]]
    outstanding_cents = sum(p["balance_cents"] for p in open_submitted)

    return {
        "as_of": as_of,
        "awaiting_submission": awaiting,
        "open_submitted": open_submitted,
        "aging_groups": aging_groups,
        "paid": paid,
        "historical": historical,
        "legacy": legacy_rows,
        "legacy_open": legacy_open,
        "legacy_covered": legacy_covered,
        "legacy_reconstruction": legacy_reconstruction,
        "attention": {
            "awaiting_count": len(awaiting),
            "overdue_count": len(overdue),
            "open_count": len(open_submitted),
            "outstanding_cents": outstanding_cents,
            "unbilled_count": unbilled_work_count(),
            "legacy_open_count": len(legacy_open),
            "legacy_outstanding_cents": legacy_outstanding_cents,
            "legacy_reconstruction_count": len(legacy_reconstruction),
        },
    }
