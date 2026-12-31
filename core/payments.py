"""M3-002 payment receipt and application service.

Controlling documents: M3_002_TICKET.md (behavior 1–8, acceptance P1–P7),
M3_ROADMAP.md (DEC-M3-RECEIPT-001, DEC-M3-EVIDENCE-001, LOCKED M3-DEST-001),
M3_IMPLEMENTATION_HANDOFF.md (implementation rules), M3_M4_HANDOFF.md (facts
M4 needs), M0_ACCOUNTING_CONTRACT.md (operational receivables; no cash-basis
revenue from an application), V1_PORTABILITY.md (stable IDs/links).

Boundary: no bank import, no client credit/advance/refund (M3-003), no funded
replacement (M3-004). Money is integer USD cents. A payment *notice* is separate
from confirmed received money (DEC-M3-EVIDENCE-001); a receipt is confirmed only
with an established receipt date AND the actual receiving account (LOCKED
M3-DEST-001). Pending evidence never funds an application or reduces an invoice
balance.

M4-003 C2a added one narrow posting seam: an application whose component amounts
the owner stated exactly, drawn from a source this receipt really has, is posted
through the single M4-002 boundary (`core.posting` via `core.ledger_mapping`)
inside the same transaction that creates the application row. Applications
without explicit reviewed components still post nothing and stay in Needs
Review: M4-PAY-001 (automatic component allocation) remains OPEN, so this
service never infers a split.
"""

import datetime
import hashlib
import json
import time
import uuid
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q, Sum
from django.db.utils import OperationalError
from django.utils import timezone

from . import ledger_mapping as lm
from . import ledger_corrections as lc
from . import source_facts
from .models import (
    APPLICATION_APPLIED,
    APPLICATION_REVERSED,
    CLIENT_PAYMENT_PENDING,
    CLIENT_PAYMENT_RECEIVED,
    CLIENT_PAYMENT_REVERSED,
    COMPONENT_REVIEWED,
    COMPONENT_UNREVIEWED,
    CURRENCY_USD,
    FUNDING_KIND_ADVANCE,
    FUNDING_KIND_CREDIT,
    FUNDING_KIND_DIRECT,
    INVOICE_STATUS_FINALIZED,
    INVOICE_STATUS_SUBMITTED,
    JOURNAL_ENTRY_NORMAL,
    ClientPayment,
    CorrectionCredit,
    Invoice,
    LegacyInvoice,
    PaymentApplication,
    PaymentCorrection,
    PostingRecord,
    REFUND_DISBURSED,
    REFUND_INTENT_PROPOSED,
    Refund,
    RefundIntent,
)


class PaymentServiceError(ValidationError):
    """Domain-level error for payment recording/application operations."""


def new_request_id() -> str:
    return uuid.uuid4().hex


def dollars_to_cents(value) -> int:
    """Parse a user-supplied dollar amount into exact integer cents.

    Never binary floating point (M0_TECHNICAL_PLAN.md). Rejects negatives and
    sub-cent precision so stored money is always a whole number of cents.
    """
    if value is None or str(value).strip() == "":
        raise PaymentServiceError("An amount is required.")
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise PaymentServiceError("Enter a valid amount.")
    if not dec.is_finite() or dec <= 0:
        raise PaymentServiceError("The amount must be a positive number.")
    if dec.as_tuple().exponent < -2:
        raise PaymentServiceError("Money is limited to cents (two decimal places).")
    cents = int((dec * 100).to_integral_value())
    if cents <= 0:
        raise PaymentServiceError("The amount must be at least $0.01.")
    return cents


def component_dollars_to_cents(value, *, label: str = "component") -> int:
    """Parse a user-supplied reviewed-component amount into exact integer cents.

    Same exact-money rules as `dollars_to_cents`, except zero is a valid
    component: a reviewed split can be entirely one kind (M4_003_TICKET C2a:
    exact components, never an inferred gap). Only an application as a whole must
    be positive.
    """
    if value is None or str(value).strip() == "":
        raise PaymentServiceError(f"A {label} amount is required.")
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise PaymentServiceError(f"Enter a valid {label} amount.")
    if not dec.is_finite() or dec < 0:
        raise PaymentServiceError(f"{label} must be zero or a positive amount.")
    if dec.as_tuple().exponent < -2:
        raise PaymentServiceError("Money is limited to cents (two decimal places).")
    return int((dec * 100).to_integral_value())


def whole_cents(value, *, label: str = "amount") -> int:
    """Coerce a cent input to an exact positive integer, rejecting anything that
    is not already whole cents (R13; AGENTS.md exact money protocol).

    Accepted: ``int`` and decimal/str representations that are finite and exactly
    integral (e.g. ``1200`` or ``"1200"`` or ``Decimal("1200")``). Rejected:
    fractional cents (``1.5``), non-finite values, and binary ``float`` inputs, so
    a public cent service never silently truncates 1.5 cents to 1.
    """
    if value is None:
        raise PaymentServiceError(f"A positive whole-cent {label} is required.")
    if isinstance(value, bool):
        raise PaymentServiceError(f"The {label} must be a whole number of cents.")
    if isinstance(value, float):
        raise PaymentServiceError(f"The {label} must be an exact integer or decimal number of cents.")
    if isinstance(value, int):
        cents = value
    else:
        try:
            dec = Decimal(str(value).strip())
        except (InvalidOperation, ValueError):
            raise PaymentServiceError(f"Enter a valid {label}.")
        if not dec.is_finite():
            raise PaymentServiceError(f"The {label} must be a finite number.")
        if dec != dec.to_integral_value():
            raise PaymentServiceError(f"The {label} must be a whole number of cents.")
        cents = int(dec)
    if cents <= 0:
        raise PaymentServiceError(f"A positive whole-cent {label} is required.")
    return cents


def _iso_date(value):
    """Canonical ISO string for a replayed effective date, for fact comparison."""
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


# --- Recording a payment (notice vs received) ---------------------------------


@transaction.atomic
def record_payment(
    client,
    amount_cents: int,
    *,
    request_id: str | None = None,
    notice_date: datetime.date | None = None,
    reference: str = "",
    evidence_note: str = "",
    actor: str = "owner",
    currency: str = CURRENCY_USD,
) -> ClientPayment:
    """Record client money as a PENDING payment.

    A recording alone is never a confirmed receipt: it has no receiving
    account and no established receipt date, so it cannot fund an application
    or reduce a balance (LOCKED M3-DEST-001; P4). `request_id` makes retried
    POSTs idempotent — the same request returns the same receipt. A matching
    client/date/amount on a *different* request is flagged as a duplicate
    candidate for review but is still recorded (P3: two genuine same-day
    payments stay possible).
    """
    amount_cents = whole_cents(amount_cents, label="payment amount")
    if currency != CURRENCY_USD:
        raise PaymentServiceError("Only USD receipts are supported in v1.")
    request_id = (request_id or "").strip() or new_request_id()

    existing = ClientPayment.objects.filter(request_id=request_id).first()
    if existing is not None:
        if (
            existing.client_id != client.id
            or existing.amount_cents != amount_cents
            or existing.notice_date != notice_date
            or existing.reference != (reference or "").strip()
            or existing.evidence_note != (evidence_note or "").strip()
        ):
            raise PaymentServiceError(
                "This operation identity was already used with different facts."
            )
        return existing

    payment = ClientPayment.objects.create(
        client=client,
        request_id=request_id,
        amount_cents=int(amount_cents),
        currency=currency,
        status=CLIENT_PAYMENT_PENDING,
        notice_date=notice_date,
        reference=(reference or "").strip(),
        evidence_note=(evidence_note or "").strip(),
        recorded_by=actor,
    )
    _flag_duplicate_candidate(payment)
    return payment


def _flag_duplicate_candidate(payment: ClientPayment) -> None:
    """Flag likely duplicates for owner review without suppressing them.

    R12: only actual known dates are compared. Two payments with no established
    date must not be treated as a match, and a candidate is re-evaluated whenever
    a known date (notice or confirmed receipt date) becomes available.
    """
    date_q = Q()
    if payment.notice_date is not None:
        date_q |= Q(notice_date=payment.notice_date)
    if payment.received_on is not None:
        date_q |= Q(received_on=payment.received_on)
    if not date_q:
        return  # no known date to compare against
    match = (
        ClientPayment.objects.filter(
            client=payment.client,
            amount_cents=payment.amount_cents,
            status__in=(CLIENT_PAYMENT_PENDING, CLIENT_PAYMENT_RECEIVED),
        )
        .exclude(pk=payment.pk)
        .filter(date_q)
        .order_by("recorded_at")
        .first()
    )
    if match is not None:
        payment.needs_review = True
        payment.duplicate_of = match
        payment.review_note = (
            "Same client, amount and date as an existing payment. Confirm these "
            "are two genuine receipts or a duplicate."
        )
        payment.save(update_fields=["needs_review", "duplicate_of", "review_note"])


@transaction.atomic
def confirm_payment(
    payment: ClientPayment,
    received_on: datetime.date,
    destination_account,
    *,
    bank_posted_on: datetime.date | None = None,
    acknowledge_duplicate: bool = False,
    actor: str = "owner",
) -> ClientPayment:
    """Promote a pending payment to a confirmed receipt.

    LOCKED M3-DEST-001: confirmation requires the established receipt date AND
    the actual receiving account (business or personal). Without both, the
    payment stays pending and unapplied. The money-arrival date is never
    inferred from a notice or the recording timestamp.

    R2: the promotion is a durable compare-and-set against the payment's CURRENT
    database status, so a stale pending instance loaded before a reversal can no
    longer resurrect a reversed receipt. A reversed or missing payment is
    rejected; an already-received payment is idempotent.

    R12: confirming a payment never silently clears a duplicate-candidate review.
    The now-known receipt date is used to re-evaluate the candidate, and the
    uncertainty stays visible until the owner explicitly acknowledges the receipts
    as distinct (`acknowledge_duplicate=True`), which records an audit resolution.
    """
    if received_on is None:
        raise PaymentServiceError("An established receipt date is required to confirm a payment.")
    if destination_account is None:
        raise PaymentServiceError(
            "Select the actual receiving account before saving a received payment."
        )

    confirmed = ClientPayment.objects.filter(
        pk=payment.pk, status=CLIENT_PAYMENT_PENDING
    ).update(
        status=CLIENT_PAYMENT_RECEIVED,
        received_on=received_on,
        destination_account=destination_account,
        bank_posted_on=bank_posted_on,
        confirmed_at=timezone.now(),
        confirmed_by=actor,
    )
    if confirmed == 0:
        current = ClientPayment.objects.filter(pk=payment.pk).first()
        if current is None:
            raise PaymentServiceError("This payment no longer exists.")
        if current.status == CLIENT_PAYMENT_RECEIVED:
            # B6: re-confirming an already-received payment is idempotent only when
            # the submitted receipt facts match what is already durable. A different
            # date or receiving account is a conflicting edit, not a retry, and is
            # routed to the auditable correction flow rather than silently ignored.
            if (
                current.received_on != received_on
                or current.destination_account_id != destination_account.pk
            ):
                raise PaymentServiceError(
                    "This payment is already confirmed as received on "
                    f"{current.received_on} into {current.destination_account}. "
                    "Use the payment correction flow to change confirmed receipt facts."
                )
            payment.refresh_from_db()
            return payment  # idempotent: already confirmed
        if current.status == CLIENT_PAYMENT_REVERSED:
            raise PaymentServiceError("A reversed payment cannot be confirmed.")
        raise PaymentServiceError("This payment cannot be confirmed in its current state.")
    payment.refresh_from_db()

    # Re-evaluate the duplicate candidate now that the real receipt date is known.
    _flag_duplicate_candidate(payment)
    if acknowledge_duplicate and payment.needs_review:
        PaymentCorrection.objects.create(
            payment=payment,
            application=None,
            field="review.duplicate",
            previous_value="flagged",
            new_value="acknowledged-distinct",
            reason="Owner confirmed these same-amount receipts are distinct.",
            actor=actor,
        )
        payment.needs_review = False
        payment.save(update_fields=["needs_review"])
    return payment


# --- Eligibility and exposure helpers -----------------------------------------


def invoice_total_cents(invoice: Invoice) -> int:
    if invoice.frozen_total_cents is not None:
        return int(invoice.frozen_total_cents)
    return int(invoice.total_cents)


def invoice_applied_cents(invoice: Invoice) -> int:
    """Confirmed (received + applied, non-reversed) money already on an invoice."""
    result = PaymentApplication.objects.filter(
        invoice=invoice,
        status=APPLICATION_APPLIED,
        payment__status=CLIENT_PAYMENT_RECEIVED,
    ).aggregate(total=Sum("amount_cents"))
    return int(result["total"] or 0)


def invoice_balance_cents(invoice: Invoice) -> int:
    return max(invoice_total_cents(invoice) - invoice_applied_cents(invoice), 0)


# --- Polymorphic application target (M3-005: invoice or reviewed legacy) -------


def target_total_cents(target) -> int | None:
    """The amount an application may be capped against for a target.

    Invoice: its immutable frozen/current total. Legacy: the reviewed known open
    balance. A legacy archive with an unknown balance returns None so allocation
    is blocked until reviewed (M3_005_TICKET behavior 2, L2).
    """
    if isinstance(target, LegacyInvoice):
        if target.known_balance_cents is None:
            return None
        return int(target.known_balance_cents)
    return invoice_total_cents(target)


def target_applied_cents(target) -> int:
    """Confirmed (received + applied, non-reversed) money on any target."""
    if isinstance(target, LegacyInvoice):
        rows = PaymentApplication.objects.filter(
            legacy_invoice=target,
            status=APPLICATION_APPLIED,
            payment__status=CLIENT_PAYMENT_RECEIVED,
        )
    else:
        rows = PaymentApplication.objects.filter(
            invoice=target,
            status=APPLICATION_APPLIED,
            payment__status=CLIENT_PAYMENT_RECEIVED,
        )
    result = rows.aggregate(total=Sum("amount_cents"))
    return int(result["total"] or 0)


def target_balance_cents(target) -> int | None:
    """Remaining balance for a target, or None when the total is unknown."""
    total = target_total_cents(target)
    if total is None:
        return None
    return max(total - target_applied_cents(target), 0)


def target_key(target) -> tuple:
    return ("legacy", target.pk) if isinstance(target, LegacyInvoice) else ("invoice", target.pk)


def verify_source_cap(payment: ClientPayment, *, label: str, error=None) -> int:
    """Re-check committed funds against the CURRENT reviewed source amount.

    M4-005 C3 F4. A conditional UPDATE can only be capped by the cap it was given.
    If an accepted historical-backfill correction committed between the read that
    produced that cap and this write, the freshly read current cap is lower than
    the guard used, so the committed funds are checked again against the CURRENT
    reviewed amount inside the same transaction. A breach raises and the whole
    operation rolls back: a draw never leaves a receipt applied beyond what the
    owner currently says it is, and no counter goes negative. ``error`` lets the
    calling service raise its own domain error type."""
    error = error or PaymentServiceError
    cap = source_facts.current_source_amount_cents(payment)
    committed = int(payment.consumed_cents) + int(payment.reserved_cents)
    if committed > cap:
        raise error(
            f"This receipt's reviewed source amount changed while {label} was running; "
            f"it now allows {cap / 100:.2f} and {committed / 100:.2f} was already "
            "committed. Nothing was changed."
        )
    return cap


def available_funds_cents(payment: ClientPayment) -> int:
    """Received funds not yet reserved by applications or a pending refund.

    M4-005 C3 F4: the cap is the receipt's CURRENT reviewed economic amount
    (`core.source_facts`), not the amount written on the original evidence row.
    For an ordinary receipt, or a backfilled source with no accepted correction,
    that is exactly ``payment.amount_cents`` and nothing changes. For a backfilled
    source the owner corrected downward, the corrected amount caps the funds while
    the original receipt row stays preserved as evidence (AGENTS.md rule 5)."""
    if payment.status != CLIENT_PAYMENT_RECEIVED:
        return 0
    return max(
        source_facts.current_source_amount_cents(payment)
        - int(payment.consumed_cents)
        - int(payment.reserved_cents),
        0,
    )


# --- Correction-origin credit derivation (B1/B2/B3) ---------------------------
#
# A correction credit's remaining balance is DERIVED from its durable sources so
# retries, reversals and multiple origins can never double-count or lose a
# source identity (M3_CODE_REVIEW.md B2/B3; M3_M4_HANDOFF.md line 20/23). It is
# the receipt's freed amount minus what its own applications, pending refund
# reservations and confirmed refunds have already consumed.

def _credit_applied_cents(credit: CorrectionCredit) -> int:
    total = PaymentApplication.objects.filter(
        correction_credit=credit,
        status=APPLICATION_APPLIED,
        payment__status=CLIENT_PAYMENT_RECEIVED,
    ).aggregate(s=Sum("amount_cents"))["s"]
    return int(total or 0)


def _credit_reserved_cents(credit: CorrectionCredit) -> int:
    total = RefundIntent.objects.filter(
        correction_credit=credit, status=REFUND_INTENT_PROPOSED
    ).aggregate(s=Sum("amount_cents"))["s"]
    return int(total or 0)


def _credit_refund_consumed_cents(credit: CorrectionCredit) -> int:
    total = Refund.objects.filter(
        intent__correction_credit=credit, status=REFUND_DISBURSED
    ).aggregate(s=Sum("amount_cents"))["s"]
    return int(total or 0)


def correction_credit_remaining(credit: CorrectionCredit) -> int:
    """Exact spendable balance of one correction credit, derived from sources."""
    return max(
        int(credit.amount_cents)
        - _credit_applied_cents(credit)
        - _credit_reserved_cents(credit)
        - _credit_refund_consumed_cents(credit),
        0,
    )


def correction_credit_spendable_cents(payment: ClientPayment) -> int:
    """Total correction-credit spendable remaining on a receipt (derived)."""
    return sum(
        correction_credit_remaining(c)
        for c in CorrectionCredit.objects.filter(payment=payment)
    )


def recompute_correction_credit(credit: CorrectionCredit) -> int:
    """Persist the derived remaining balance of a credit (idempotent)."""
    value = correction_credit_remaining(credit)
    if int(credit.remaining_cents) != value:
        credit.remaining_cents = value
        credit.save(update_fields=["remaining_cents", "updated_at"])
    else:
        credit.remaining_cents = value
    return value


def active_exposure_cents(invoice: Invoice) -> int:
    """Money a funded invoice currently owes back — the correction guard signal."""
    return invoice_applied_cents(invoice)


def eligible_invoices(payment: ClientPayment):
    """Current finalized invoices for this payment's client that can be funded.

    Includes submitted and awaiting-submission invoices; excludes drafts,
    void, retracted, superseded/historical and replacement drafts
    (M3_002_TICKET behavior 3). Legacy targets are M3-005.
    """
    return (
        Invoice.objects.select_related("client")
        .filter(
            client=payment.client,
            status__in=(INVOICE_STATUS_FINALIZED, INVOICE_STATUS_SUBMITTED),
            superseded_by__isnull=True,
            retracted_at__isnull=True,
        )
        .order_by("due_date", "number")
    )


def eligible_legacy(payment: ClientPayment):
    """Reviewed legacy archives for this client that can receive a new application.

    Only a reviewed archive with a known open balance and an ordinary (not
    externally settled) settlement is an ordinary application target. Unknown
    balance or externally settled archives are reconstruction gaps and are
    excluded here (M3_005_TICKET behavior 2, L2).
    """
    rows = (
        LegacyInvoice.objects.select_related("client")
        .filter(
            client=payment.client,
            reviewed_at__isnull=False,
            externally_settled=False,
            known_balance_cents__isnull=False,
        )
        .order_by("issue_date", "number")
    )
    return [legacy for legacy in rows if target_balance_cents(legacy) and target_balance_cents(legacy) > 0]


def _current_target(target):
    """Re-read a target's CURRENT database row so stale instances cannot be used.

    R2: application caps and eligibility must reflect the live invoice/legacy
    row (a total corrected after load, or a status/void change after load), not
    the values captured when the caller's instance was loaded.
    """
    model = LegacyInvoice if isinstance(target, LegacyInvoice) else Invoice
    fresh = model.objects.filter(pk=target.pk).first()
    if fresh is None:
        label = getattr(target, "number", None) or getattr(target, "original_id", None) or target.pk
        raise PaymentServiceError(f"Target {label} no longer exists.")
    return fresh


def _validate_target(payment: ClientPayment, target) -> None:
    if isinstance(target, LegacyInvoice):
        if target.client_id != payment.client_id:
            raise PaymentServiceError(
                f"Legacy archive {target.original_id or target.pk} belongs to a different client."
            )
        if target.reviewed_at is None:
            raise PaymentServiceError(
                f"Legacy archive {target.original_id or target.pk} has not been reviewed yet. "
                "Review it before applying money; unreviewed archives are not an ordinary target."
            )
        if target.externally_settled:
            raise PaymentServiceError(
                f"Legacy archive {target.original_id or target.pk} is externally settled. "
                "New evidence uses a reviewed reconstruction path, not an ordinary application."
            )
        if target.known_balance_cents is None:
            raise PaymentServiceError(
                f"Legacy archive {target.original_id or target.pk} has an unknown balance; "
                "review it before applying money."
            )
        return
    if target.client_id != payment.client_id:
        raise PaymentServiceError(
            f"Invoice {target.number or target.pk} belongs to a different client."
        )
    if target.status not in (INVOICE_STATUS_FINALIZED, INVOICE_STATUS_SUBMITTED):
        raise PaymentServiceError(
            f"Invoice {target.number or target.pk} is '{target.status}' and cannot receive a payment."
        )
    if target.superseded_by_id is not None or target.retracted_at is not None:
        raise PaymentServiceError(
            f"Invoice {target.number or target.pk} is historical/retracted and cannot receive a new payment."
        )


def current_pdf_version(target):
    if isinstance(target, LegacyInvoice):
        return None
    current = target.pdf_versions.filter(is_current=True).order_by("-version").first()
    if current is not None:
        return current.version
    return target.submitted_pdf_version


def legacy_review_baseline(legacy_invoice) -> tuple[str, dict]:
    """B7: capture the exact reviewed baseline/version a legacy application is
    applied against, so a later archive re-review cannot rewrite that application's
    historical identity (M3-005 behavior 2, R9 frozen review identity).

    This is a frozen copy of the archive's review state and coverage/evidence
    identity — reviewer, review time, evidence label/source, document hash, the
    reviewed known balance and original total, and each coverage row's evidence
    state. It preserves source identity and coverage/evidence state and infers no
    pre-cutover cash event (no ledger posting, no invented receipt). Returns a
    deterministic signature and the snapshot dict.
    """
    coverage = [
        {
            "week_id": row.week_id,
            "original_invoice_id": row.original_invoice_id,
            "evidence_label": row.evidence_label,
            "is_reviewed": bool(row.is_reviewed),
            "reviewer": row.reviewer,
            "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None,
        }
        for row in legacy_invoice.coverage.order_by("week_id", "original_invoice_id")
    ]
    snapshot = {
        "original_id": legacy_invoice.original_id,
        "number": legacy_invoice.number,
        "reviewer": legacy_invoice.reviewer,
        "reviewed_at": legacy_invoice.reviewed_at.isoformat() if legacy_invoice.reviewed_at else None,
        "evidence_label": legacy_invoice.evidence_label,
        "evidence_source": legacy_invoice.evidence_source,
        "document_sha256": legacy_invoice.document_sha256,
        "known_balance_cents": legacy_invoice.known_balance_cents,
        "original_total_cents": legacy_invoice.original_total_cents,
        "externally_settled": bool(legacy_invoice.externally_settled),
        "payment_history_unknown": bool(legacy_invoice.payment_history_unknown),
        "coverage": coverage,
    }
    canonical = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
    signature = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return signature, snapshot


# --- Reviewed funding pools (M4-003 C2a) --------------------------------------
#
# An accepted receipt component review is a durable statement of what the money
# on this receipt IS: service/reimbursement income, an accidental client credit,
# or an intentional service advance. Those reviewed amounts are real pools with
# real limits: a draw that consumes one must name it, and a draw may never
# silently spend another pool's money (M3_M4_HANDOFF funding provenance; AGENTS.md
# rule 4). Nothing here allocates a split — M4-PAY-001 stays OPEN, so an
# application that wants to post must state exact component cents.


POOL_LABELS = {
    FUNDING_KIND_CREDIT: "client-credit",
    FUNDING_KIND_ADVANCE: "service-advance",
    FUNDING_KIND_DIRECT: "service/reimbursement",
}


def reviewed_receipt_components(payment) -> dict | None:
    """The owner-accepted component review for one receipt, or None.

    Read-only. A review row exists only because an explicit confirmation posted
    it, so its presence also means this receipt's cash and reviewed income
    components are already in the ledger.

    M4-005 C3 F4: when an accepted historical-backfill correction stands for this
    source, the CURRENT reviewed split is the corrected one. The original review
    row is still preserved unchanged as evidence; the corrected components are
    what the pools are made of, so a draw can never spend more of a pool than the
    owner currently says that pool holds."""
    return source_facts.current_source_components(payment)


def reviewed_pool_drawn_cents(payment, funding_kind) -> int:
    """Money this receipt has already committed from its own reviewed component
    pool. Draws funded by a CorrectionCredit are excluded from the application
    side: they carry their own source limit (`correction_credit_remaining`).

    For the client-credit pool, a refund that returns this receipt's reviewed
    credit counts against the same pool as an application does — a proposed intent
    (reserved) and a disbursed refund both commit the credit, while a cancelled
    intent or a reversed refund releases it. This is what stops an application and
    a refund from consuming the same reviewed credit twice (M4_003_TICKET C2a)."""
    total = PaymentApplication.objects.filter(
        payment=payment,
        status=APPLICATION_APPLIED,
        funding_kind=funding_kind,
        correction_credit__isnull=True,
    ).aggregate(total=Sum("amount_cents"))["total"]
    committed = int(total or 0)
    if funding_kind == FUNDING_KIND_CREDIT:
        committed += int(
            Refund.objects.filter(
                payment=payment,
                intent__source_receipt_credit=True,
                status=REFUND_DISBURSED,
            ).aggregate(total=Sum("amount_cents"))["total"] or 0
        )
        committed += int(
            RefundIntent.objects.filter(
                payment=payment,
                source_receipt_credit=True,
                status=REFUND_INTENT_PROPOSED,
            ).aggregate(total=Sum("amount_cents"))["total"] or 0
        )
    return committed


def reviewed_pool_headroom_cents(payment, funding_kind) -> int | None:
    """What a new draw of this provenance may still take from the receipt's own
    reviewed pool, or None when nothing limits it yet: either the receipt has no
    accepted component review (the accepted M3 operational flow, where components
    are not yet reviewed) or the funding kind is not one of this receipt's own
    reviewed component pools (a CorrectionCredit draw has its own limit)."""
    reviewed = reviewed_receipt_components(payment)
    if reviewed is None:
        return None
    pools = {
        FUNDING_KIND_CREDIT: reviewed["credit_cents"],
        FUNDING_KIND_ADVANCE: reviewed["advance_cents"],
        FUNDING_KIND_DIRECT: reviewed["service_cents"] + reviewed["reimbursement_cents"] + reviewed.get("mileage_cents", 0),
    }
    if funding_kind not in pools:
        return None
    return max(pools[funding_kind] - reviewed_pool_drawn_cents(payment, funding_kind), 0)


def _reviewed_component_cents(value, *, label: str) -> int:
    """Exact reviewed component cents: zero is allowed, nothing fractional or
    negative is (AGENTS.md exact money protocol)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return 0
    if value == 0:
        return 0
    return whole_cents(value, label=label)


INCOME_PARTS = ("service_cents", "reimbursement_cents", "mileage_cents")


def remaining_invoice_parts(invoice):
    snapshot = invoice.document_snapshot or {}
    remaining = dict(zip(INCOME_PARTS, (
        int(invoice.frozen_service_cents or 0), int(invoice.frozen_reimbursements_cents or 0),
        int(snapshot.get("mileage_cents", 0)))))
    for app in PaymentApplication.objects.filter(invoice=invoice, status=APPLICATION_APPLIED,
                                                  payment__status=CLIENT_PAYMENT_RECEIVED):
        if app.component_review_status != COMPONENT_REVIEWED:
            raise PaymentServiceError("Review earlier payment splits before allocating mileage.")
        for part in INCOME_PARTS:
            remaining[part] -= getattr(app, part) or 0
    if min(remaining.values()) < 0 or sum(remaining.values()) != invoice_balance_cents(invoice):
        raise PaymentServiceError("Invoice components need review before applying mileage.")
    return remaining


def suggest_invoice_split(invoice, amount):
    """Largest remainders distribute leftover cents. This function never posts."""
    parts = remaining_invoice_parts(invoice)
    total = sum(parts.values())
    if not 0 < amount <= total:
        return None
    split = {key: amount * value // total for key, value in parts.items()}
    order = sorted(parts, key=lambda k: amount * parts[k] % total, reverse=True)
    for key in order[:amount - sum(split.values())]:
        split[key] += 1
    return split


def _validate_mileage_draws(payment, reviewed, entries):
    available = {k: (reviewed or {}).get(k, 0) for k in INCOME_PARTS}
    if available["mileage_cents"]:
        for app in payment.applications.filter(status=APPLICATION_APPLIED, funding_kind=FUNDING_KIND_DIRECT):
            if app.component_review_status != COMPONENT_REVIEWED:
                raise PaymentServiceError("Earlier applications need a reviewed split.")
            for key in INCOME_PARTS:
                available[key] -= getattr(app, key) or 0
    for row in entries:
        invoice = row["target"]
        priced = isinstance(invoice, Invoice) and (invoice.document_snapshot or {}).get("mileage_cents")
        direct = row["funding_kind"] == FUNDING_KIND_DIRECT
        if row["mileage_cents"] and not priced:
            raise PaymentServiceError("Mileage must be linked to an invoice with a mileage charge.")
        if not priced and not ((reviewed or {}).get("mileage_cents") and direct):
            continue
        if not direct or row["component_review_status"] != COMPONENT_REVIEWED:
            raise PaymentServiceError(
                "For mileage, use Review ledger split on the receipt first, then enter the "
                "service, purchase and mileage amounts from that direct payment."
            )
        if priced:
            remaining = remaining_invoice_parts(invoice)
            if any(row[k] > remaining[k] for k in INCOME_PARTS):
                raise PaymentServiceError("The split exceeds a remaining invoice component.")
        for key in INCOME_PARTS:
            available[key] -= row[key]
        if min(available.values()) < 0:
            raise PaymentServiceError("The split exceeds a reviewed receipt component.")


def _component_fact(status, service_cents, reimbursement_cents, mileage_cents) -> tuple:
    """One row's reviewed-split fact, normalized for exact replay comparison
    (C2a remediation F1): the review status and both component amounts must
    match stored values cent-for-cent; None (never stated) is distinct from 0
    (explicitly stated as zero of that kind)."""
    return (
        status,
        -1 if service_cents is None else int(service_cents),
        -1 if reimbursement_cents is None else int(reimbursement_cents),
        int(mileage_cents or 0),
    )


# --- Applying money to invoices ------------------------------------------------


def apply_payment(
    payment: ClientPayment, applications, *, actor: str = "owner", request_id: str | None = None,
    reason: str | None = None,
) -> list[PaymentApplication]:
    """Apply confirmed received money to one or more targets atomically.

    `applications` is an iterable of dicts: {invoice, amount_cents,
    effective_date, funding_kind?, source_credit?}. A `source_credit` names the
    exact correction-origin credit a row draws from, so the ordinary/credit pool
    split is derived from real source identity — never from a caller-supplied
    numeric allowance (C4). M4-003 C2a adds the receipt's own reviewed pools:
    `source_receipt_credit` / `source_receipt_advance` name the credit or advance
    component an accepted review established on this receipt, and exact
    `service_cents`/`reimbursement_cents` state the reviewed income effect. A row
    with stated components posts through the single ledger boundary in this same
    transaction; a row without them stays operational-only (OPEN M4-PAY-001).
    Guarantees (M3_002_TICKET behavior 4, 6; P2, P6; C1/C3):
    - the whole batch (every target, every source and every posting) is one
      atomic operation;
    - only a received payment can fund applications;
    - per-invoice confirmed coverage never exceeds its current total;
    - total applications never exceed available received funds;
    - each distinct-source draw never exceeds that source credit's remaining;
    - each reviewed-pool draw never exceeds that pool's own reviewed amount;
    - funding is reserved with a conditional UPDATE so concurrent attempts
      cannot over-consume a receipt (SQLite-safe, no select_for_update);
    - a durable request_id returns the original rows for a replay and rejects a
      changed-fact reuse — including a changed reviewed split or funding source —
      before any headroom validation.
    """
    attempts = 0
    while True:
        try:
            return _apply_payment_atomic(
                payment, applications, actor=actor, request_id=request_id, reason=reason,
            )
        except OperationalError as exc:
            attempts += 1
            if attempts >= 6:
                raise PaymentServiceError(
                    "This record was being changed by another action; try again."
                ) from exc
            time.sleep(0.05 * attempts)


@transaction.atomic
def _apply_payment_atomic(
    payment: ClientPayment, applications, *, actor: str = "owner", request_id: str | None = None,
    reason: str | None = None,
) -> list[PaymentApplication]:
    items = list(applications)
    if not items:
        raise PaymentServiceError("Choose at least one invoice to apply this payment to.")

    # C2a: the accepted component review (if any) is the only real source of a
    # receipt's own credit/advance/service pools. Read it once, before any write.
    accepted_review = reviewed_receipt_components(payment)

    # R13: validate every requested cent amount at the service boundary before any
    # write, so fractional/non-finite/binary-float inputs never partially apply.
    validated = []
    total_requested = 0
    credit_draw_total = 0
    pool_draws: dict[str, int] = {}
    for item in items:
        item = dict(item)
        amount = whole_cents(item.get("amount_cents"), label="application amount")
        if amount <= 0:
            raise PaymentServiceError("Each application amount must be positive.")
        if item.get("effective_date") is None:
            raise PaymentServiceError("Each application needs an effective date.")
        item["amount_cents"] = amount

        source_credit = item.get("source_credit")
        from_credit = bool(item.pop("source_receipt_credit", False))
        from_advance = bool(item.pop("source_receipt_advance", False))
        if from_credit and from_advance:
            raise PaymentServiceError("One application cannot draw from two reviewed pools.")
        if source_credit is not None and (from_credit or from_advance):
            raise PaymentServiceError("One application cannot name two funding sources.")
        if source_credit is not None:
            # C4: a distinct-source draw must name a real credit on this receipt.
            if source_credit.payment_id != payment.pk:
                raise PaymentServiceError("That correction credit belongs to a different receipt.")
            item.setdefault("funding_kind", FUNDING_KIND_CREDIT)
            credit_draw_total += amount
        elif from_advance:
            # C2a: the receipt's own reviewed advance component is a real source
            # identity established by the accepted component review.
            if not (accepted_review or {}).get("advance_cents"):
                raise PaymentServiceError(
                    "This receipt has no reviewed service-advance component to draw from."
                )
            item.setdefault("funding_kind", FUNDING_KIND_ADVANCE)
        elif from_credit:
            if not (accepted_review or {}).get("credit_cents"):
                raise PaymentServiceError(
                    "This receipt has no reviewed client-credit component to draw from."
                )
            item.setdefault("funding_kind", FUNDING_KIND_CREDIT)

        # C2a remediation F2: once a receipt's components are reviewed, its pools
        # are real money with real limits, so every pool-funded row must state
        # its source identity — a stated funding kind is never enough to identify
        # which money moves (AGENTS.md rule 4), and a named source may not carry
        # a contradictory kind. Before review, funding_kind stays the accepted
        # M3 operational label (funding_kind_for), which posts no ledger movement.
        stated_kind = item.get("funding_kind")
        if accepted_review is not None:
            if stated_kind == FUNDING_KIND_CREDIT and source_credit is None and not from_credit:
                raise PaymentServiceError(
                    "A credit-funded application on a reviewed receipt must name its "
                    "source: a correction credit or the receipt's reviewed "
                    "client-credit component. The funding kind alone does not "
                    "identify real money."
                )
            if stated_kind == FUNDING_KIND_ADVANCE and not from_advance:
                raise PaymentServiceError(
                    "An advance-funded application on a reviewed receipt must name "
                    "the receipt's reviewed service-advance component."
                )
            if (source_credit is not None or from_credit) and stated_kind != FUNDING_KIND_CREDIT:
                raise PaymentServiceError(
                    "This application names a credit source but states a different "
                    "funding kind; the source and the kind must agree."
                )
            if from_advance and stated_kind != FUNDING_KIND_ADVANCE:
                raise PaymentServiceError(
                    "This application names the reviewed advance but states a "
                    "different funding kind; the source and the kind must agree."
                )

        # Exact reviewed components, or none at all: a partial or inferred split is
        # refused (OPEN M4-PAY-001 forbids automatic allocation).
        if any(item.get(k) is not None for k in ("service_cents", "reimbursement_cents", "mileage_cents")):
            mileage = _reviewed_component_cents(item.get("mileage_cents", 0), label="client mileage")
            item["mileage_cents"] = mileage
            service = _reviewed_component_cents(
                item.get("service_cents"), label="reviewed service amount"
            )
            reimbursement = _reviewed_component_cents(
                item.get("reimbursement_cents"), label="reviewed reimbursement amount"
            )
            if service + reimbursement + mileage != amount:
                raise PaymentServiceError(
                    f"Reviewed components total {service + reimbursement + mileage} but this "
                    f"application is {amount}; nothing is inferred to fill the gap."
                )
            item["component_review_status"] = COMPONENT_REVIEWED
            item["service_cents"] = service
            item["reimbursement_cents"] = reimbursement
        else:
            item["component_review_status"] = COMPONENT_UNREVIEWED
            item["service_cents"] = None
            item["reimbursement_cents"] = None
            item["mileage_cents"] = None

        if item["component_review_status"] == COMPONENT_REVIEWED and accepted_review is None:
            # The cash and reviewed income of this receipt are not in the ledger
            # yet. Posting an application alone would recognize income with no
            # cash, so the receipt must be reviewed and posted first (C2a:
            # existing history enters through explicit review).
            raise PaymentServiceError(
                "Review and post this receipt before its applications can carry "
                "reviewed components."
            )
        if (
            item["component_review_status"] == COMPONENT_REVIEWED
            and isinstance(item.get("invoice"), LegacyInvoice)
        ):
            # Pre-cutover money stays gated by the accepted C3 gate: a reviewed
            # legacy application must not recognize income with no cash anchor.
            raise PaymentServiceError(
                "A reviewed legacy application posts no ledger movement until the "
                "pre-anchor (C3) gate is available."
            )

        total_requested += amount
        if source_credit is None:
            kind = item.get("funding_kind") or FUNDING_KIND_DIRECT
            pool_draws[kind] = pool_draws.get(kind, 0) + amount
        validated.append(item)
    items = validated

    if total_requested <= 0:
        raise PaymentServiceError("Choose at least one invoice to apply this payment to.")

    # R4: durable operation identity. A replayed apply POST with the same
    # request_id returns the original applications; reusing that identity with
    # different facts is rejected — including a changed reviewed split, because
    # the stored component status/amounts are part of the compared facts (C2a
    # remediation F1). New separate operations use new ids.
    request_id = (request_id or "").strip() or None
    if request_id is not None:
        existing = list(PaymentApplication.objects.filter(request_id=request_id))
        if existing:
            requested_sig: dict[tuple, dict] = {}
            for item in items:
                source_id = item["source_credit"].pk if item.get("source_credit") is not None else None
                key = (target_key(item["invoice"]), source_id)
                entry = requested_sig.setdefault(
                    key, {"amount": 0, "dates": set(), "kinds": set(), "components": []}
                )
                entry["amount"] += int(item["amount_cents"])
                entry["dates"].add(_iso_date(item.get("effective_date")))
                if item.get("funding_kind"):
                    entry["kinds"].add(item["funding_kind"])
                entry["components"].append(
                    _component_fact(
                        item["component_review_status"],
                        item["service_cents"],
                        item["reimbursement_cents"], item["mileage_cents"],
                    )
                )
            existing_sig: dict[tuple, dict] = {}
            for app in existing:
                if app.payment_id != payment.pk:
                    raise PaymentServiceError(
                        "This operation identity was already used for a different payment."
                    )
                target = ("legacy", app.legacy_invoice_id) if app.legacy_invoice_id else ("invoice", app.invoice_id)
                key = (target, app.correction_credit_id)
                entry = existing_sig.setdefault(
                    key, {"amount": 0, "dates": set(), "kinds": set(), "components": []}
                )
                entry["amount"] += int(app.amount_cents)
                entry["dates"].add(_iso_date(app.effective_date))
                entry["kinds"].add(app.funding_kind)
                entry["components"].append(
                    _component_fact(
                        app.component_review_status, app.service_cents, app.reimbursement_cents, app.mileage_cents
                    )
                )
            if set(requested_sig) != set(existing_sig):
                raise PaymentServiceError(
                    "This operation identity was already used with different facts."
                )
            for key, req in requested_sig.items():
                ex = existing_sig[key]
                if req["amount"] != ex["amount"] or req["dates"] != ex["dates"]:
                    raise PaymentServiceError(
                        "This operation identity was already used with different facts."
                    )
                # Only compare funding kind when the replay stated one explicitly;
                # an omitted kind is derived from the receipt and already matched.
                if req["kinds"] and req["kinds"] != ex["kinds"]:
                    raise PaymentServiceError(
                        "This operation identity was already used with different facts."
                    )
                # A replay must restate the exact reviewed split: the same money
                # reviewed a different way is a different economic fact, and the
                # posting follows the components, not just the amount.
                if sorted(req["components"]) != sorted(ex["components"]):
                    raise PaymentServiceError(
                        "This operation identity was already used with a different "
                        "reviewed split."
                    )
            return existing  # durable result lookup: the original applications

    # B1/C4/D2: every money guard is evaluated against ONE common immutable
    # BEFORE-operation state (a fresh read taken before any write), so a mixed
    # batch can never overdraw an ordinary pool by counting a credit draw twice.
    # Independent limits:
    #   - total requested <= total available funds;
    #   - ordinary requested <= available minus the sum of spendable credits;
    #   - each distinct source draw <= that credit's own spendable remaining.
    # The credit draw is derived from the rows that actually name a source credit
    # (never a caller-supplied numeric allowance). Source rows/links stay separate.
    current_payment = ClientPayment.objects.filter(pk=payment.pk).first()
    if current_payment is None:
        raise PaymentServiceError("This payment no longer exists.")
    if current_payment.status != CLIENT_PAYMENT_RECEIVED:
        raise PaymentServiceError(
            "Only a confirmed received payment can fund an application."
        )
    available = available_funds_cents(current_payment)
    spendable_credit = correction_credit_spendable_cents(current_payment)
    ordinary_draw = total_requested - credit_draw_total
    if total_requested > available:
        raise PaymentServiceError(
            "This payment does not have enough unapplied funds for those amounts."
        )
    if ordinary_draw > max(available - spendable_credit, 0):
        raise PaymentServiceError(
            "This payment does not have enough unapplied funds outside its correction credits."
        )

    # Each distinct-source draw is capped by that source credit's own remaining,
    # enforced with real source identity against the same BEFORE-operation state.
    drawn_by_credit: dict[int, int] = {}
    for item in items:
        if item.get("source_credit") is not None:
            pk = item["source_credit"].pk
            drawn_by_credit[pk] = drawn_by_credit.get(pk, 0) + int(item["amount_cents"])
    for pk, drawn in drawn_by_credit.items():
        credit = CorrectionCredit.objects.filter(pk=pk).first()
        if credit is None:
            raise PaymentServiceError("That correction credit no longer exists.")
        if credit.payment_id != payment.pk:
            raise PaymentServiceError("That correction credit belongs to a different receipt.")
        remaining = correction_credit_remaining(credit)
        if drawn > remaining:
            raise PaymentServiceError(
                f"Correction credit #{pk} has only ${remaining / 100:.2f} available; "
                f"you applied ${drawn / 100:.2f} from it."
            )

    # C2a: the receipt's own reviewed component pools are real limits, derived
    # from the accepted review and from the rows already drawn against them. A
    # direct draw may not silently consume credit or advance money (AGENTS.md
    # rule 4: business purpose is independent of payment source), and a pool draw
    # may not exceed what the owner actually reviewed.
    for kind, drawn in pool_draws.items():
        headroom = reviewed_pool_headroom_cents(current_payment, kind)
        if headroom is None:
            continue  # no accepted component review yet: nothing is a pool yet
        if drawn > headroom:
            raise PaymentServiceError(
                f"This receipt has only ${headroom / 100:.2f} left of its "
                f"{POOL_LABELS.get(kind, kind)} funds; you applied "
                f"${drawn / 100:.2f} that way."
            )

    # Reserve funding atomically FIRST as the first write in the transaction so
    # the per-invoice cap read below reflects any application a concurrent writer
    # has already committed (R2). Reserved funds held by a pending refund count
    # against the same headroom so an application and a refund cannot together
    # exceed the receipt (M3_003_TICKET C5).
    #
    # M4-005 C3 F4: the conditional UPDATE is capped by the CURRENT reviewed
    # economic amount (`core.source_facts`), not by the preserved original
    # ``amount_cents`` column. A downward correction of a backfilled source
    # therefore caps this guard too, and the guard is still one database
    # statement: two concurrent applications cannot together cross the cap.
    source_cap = source_facts.current_source_amount_cents(current_payment)
    reserved = ClientPayment.objects.filter(
        pk=payment.pk,
        status=CLIENT_PAYMENT_RECEIVED,
        consumed_cents__lte=source_cap - F("reserved_cents") - total_requested,
    ).update(consumed_cents=F("consumed_cents") + total_requested)
    if reserved == 0:
        current_payment = ClientPayment.objects.filter(pk=payment.pk).first()
        if current_payment is None:
            raise PaymentServiceError("This payment no longer exists.")
        if current_payment.status != CLIENT_PAYMENT_RECEIVED:
            raise PaymentServiceError(
                "Only a confirmed received payment can fund an application."
            )
        raise PaymentServiceError(
            "This payment does not have enough unapplied funds for those amounts."
        )

    payment = ClientPayment.objects.get(pk=payment.pk)
    verify_source_cap(payment, label="this application")

    # Aggregate per (target, source) so a single call cannot exceed caps and an
    # ordinary draw and a distinct-source draw on the same target stay separate
    # rows with their own source identity (B3/C3).
    per_target: dict[tuple, dict] = {}
    for item in items:
        target = _current_target(item["invoice"])
        _validate_target(payment, target)
        source_credit = item.get("source_credit")
        key = (
            target_key(target),
            source_credit.pk if source_credit is not None else None,
        )
        entry = per_target.setdefault(
            key,
            {
                "target": target,
                "source_credit": source_credit,
                "amount": 0,
                "effective_date": item.get("effective_date"),
                "funding_kind": item.get("funding_kind", FUNDING_KIND_DIRECT),
                "component_review_status": item["component_review_status"],
                "service_cents": 0 if item["component_review_status"] == COMPONENT_REVIEWED else None,
                "mileage_cents": 0 if item["component_review_status"] == COMPONENT_REVIEWED else None,
                "reimbursement_cents": 0 if item["component_review_status"] == COMPONENT_REVIEWED else None,
                "note": (item.get("note") or "").strip(),
            },
        )
        if entry["funding_kind"] != item.get("funding_kind", FUNDING_KIND_DIRECT):
            raise PaymentServiceError(
                "One application row cannot mix two funding sources; split the amounts."
            )
        if entry["component_review_status"] != item["component_review_status"]:
            raise PaymentServiceError(
                "One application row cannot mix reviewed and unreviewed components."
            )
        if entry["component_review_status"] == COMPONENT_REVIEWED:
            # Each item's components already equal its own amount, so the merged
            # components still equal the merged amount exactly.
            entry["mileage_cents"] += item["mileage_cents"]
            entry["service_cents"] = (entry["service_cents"] or 0) + (item["service_cents"] or 0)
            entry["reimbursement_cents"] = (
                entry["reimbursement_cents"] or 0
            ) + (item["reimbursement_cents"] or 0)
        entry["amount"] += int(item["amount_cents"])

    _validate_mileage_draws(payment, accepted_review, list(per_target.values()))

    # Per-target cap against the current confirmed coverage, read after the
    # reservation so it reflects any application a concurrent writer has already
    # committed. A cap violation rolls the reservation back (no funds stranded).
    # D1: the cap is the SUM of every source drawn on that target (ordinary plus
    # each distinct credit), not each source checked separately, so combined
    # rows can never exceed the target's total. Source rows/links stay separate.
    target_totals: dict[tuple, dict] = {}
    for entry in per_target.values():
        tkey = target_key(entry["target"])
        agg = target_totals.setdefault(tkey, {"target": entry["target"], "amount": 0})
        agg["amount"] += entry["amount"]
    for agg in target_totals.values():
        target = agg["target"]
        applied = target_applied_cents(target)
        total = target_total_cents(target)
        if total is None:
            raise PaymentServiceError("This target has an unknown balance and cannot receive an application.")
        if applied + agg["amount"] > total:
            remaining = max(total - applied, 0)
            label = target.number if getattr(target, "number", None) else (getattr(target, "original_id", None) or target.pk)
            raise PaymentServiceError(
                f"{label} has ${remaining / 100:.2f} remaining; "
                f"cannot apply ${agg['amount'] / 100:.2f}."
            )

    created = []
    touched_credits: dict[int, object] = {}
    for entry in per_target.values():
        target = entry["target"]
        source_credit = entry["source_credit"]
        is_legacy = isinstance(target, LegacyInvoice)
        if is_legacy:
            review_signature, review_baseline = legacy_review_baseline(target)
        else:
            review_signature, review_baseline = "", None
        application = PaymentApplication.objects.create(
            payment=payment,
            invoice=None if is_legacy else target,
            legacy_invoice=target if is_legacy else None,
            invoice_pdf_version=current_pdf_version(target),
            legacy_review_signature=review_signature,
            legacy_baseline=review_baseline,
            amount_cents=entry["amount"],
            effective_date=entry["effective_date"],
            status=APPLICATION_APPLIED,
            actor=actor,
            funding_kind=entry.get("funding_kind", FUNDING_KIND_DIRECT),
            correction_credit=source_credit,
            component_review_status=entry["component_review_status"],
            service_cents=entry["service_cents"],
            reimbursement_cents=entry["reimbursement_cents"],
            mileage_cents=entry["mileage_cents"],
            component_note=entry["note"],
            request_id=request_id,
        )
        if source_credit is not None:
            touched_credits[source_credit.pk] = source_credit
        created.append(application)

    # Recompute each touched source credit from durable sources exactly once.
    for credit in touched_credits.values():
        recompute_correction_credit(credit)

    # C2a: every row this command created is posted through the single ledger
    # boundary inside this same transaction. A posting failure rolls the whole
    # operational application back, so a half-applied, half-posted state cannot
    # exist (M4_EXECUTION_PLAN C2a: "both sides commit or roll back").
    posting_reason = (reason or "").strip() or "applied confirmed client funds"
    for application in created:
        post_application(application, actor=actor, reason=posting_reason)
    return created


def post_application(application: PaymentApplication, *, actor: str, reason: str):
    """Post one application through the single M4-002 posting boundary (C2a).

    What decides the posting is the application's real funding provenance, never
    a guess:

    - credit-funded by the receipt's own reviewed client-credit component: reduce
      Client Credits and recognize the reviewed income, with no cash (M3_M4_HANDOFF
      funding provenance; the row 34 inverse). Exact reviewed component amounts are
      required, because OPEN M4-PAY-001 forbids inferring which part is income.
    - credit-funded by a correction-origin credit: reduce Client Credits and
      recognize the reviewed income only when the funded correction that freed
      that credit posted its linked ledger counterpart (M4-003 C2b) and the
      application carries exact reviewed components. An unbacked credit (the
      correction's freed funds were never reviewed, or the review did not match)
      posts nothing and stays visible in Needs Review.
    - advance-funded (the receipt's own reviewed advance component): an explicit
      no-business-posting decision, because the advance was already recognized
      once (M0_ACCOUNTING_CONTRACT row 32).
    - receipt-funded (direct) on a receipt whose components are already reviewed
      and posted: an explicit no-business-posting decision, because the accepted
      receipt review already posted the cash and its reviewed income components
      (rows 28-31). Recording the decision is what keeps it auditable instead of
      merely absent.

    Anything else posts nothing and stays visible in Needs Review: an
    application on a receipt whose components are not reviewed yet (the accepted
    M3 operational flow), a credit draw with no reviewed components, and every
    pre-cutover legacy application (the C3 gate). Returns the PostingResult, or
    None when nothing is postable yet.
    """
    if application.legacy_invoice_id is not None:
        return None
    reviewed = reviewed_receipt_components(application.payment)
    kind = application.funding_kind
    reviewed_components = application.component_review_status == COMPONENT_REVIEWED
    if kind == FUNDING_KIND_CREDIT:
        if application.correction_credit_id is not None:
            # C2b: a correction-origin credit may only reduce Client Credits once
            # the funded correction that freed it posted that credit. An unbacked
            # credit stays operational and visible in Needs Review rather than
            # being falsely posted.
            if application.correction_credit.ledger_entry_id is None:
                return None
            if not reviewed_components:
                return None
            return lm.post_credit_application(
                event_key=lm.derived_application_event_key(application.pk),
                application=application,
                service_cents=int(application.service_cents or 0),
                reimbursement_cents=int(application.reimbursement_cents or 0),
                actor=actor,
                reason=reason,
            )
        if not bool((reviewed or {}).get("credit_cents")) or not reviewed_components:
            return None
        return lm.post_credit_application(
            event_key=lm.derived_application_event_key(application.pk),
            application=application,
            service_cents=int(application.service_cents or 0),
            reimbursement_cents=int(application.reimbursement_cents or 0),
            actor=actor,
            reason=reason,
        )
    if kind == FUNDING_KIND_ADVANCE:
        if not bool((reviewed or {}).get("advance_cents")):
            return None
        return lm.post_advance_application(
            event_key=lm.derived_application_event_key(application.pk),
            application=application,
            actor=actor,
            reason=reason,
        )
    if kind == FUNDING_KIND_DIRECT:
        if reviewed is None:
            return None
        return lm.post_direct_application(
            event_key=lm.derived_application_event_key(application.pk),
            application=application,
            actor=actor,
            reason=reason,
        )
    return None


# --- Reversals (audited; originals preserved) ---------------------------------


@transaction.atomic
def reverse_application(application: PaymentApplication, reason: str, *, actor: str = "owner") -> PaymentApplication:
    """Reverse one application without deleting it; release its reserved funds.

    R1: the reversal is a durable compare-and-set against the application's
    CURRENT database status, not the status of the passed-in instance. A stale
    or already-reversed instance cannot release funds a second time, so one
    application's reversal never consumes another application's coverage.
    """
    if not reason or not reason.strip():
        raise PaymentServiceError("A reversal reason is required.")

    claimed = PaymentApplication.objects.filter(
        pk=application.pk, status=APPLICATION_APPLIED
    ).update(status=APPLICATION_REVERSED, reversed_at=timezone.now())
    if claimed == 0:
        current = PaymentApplication.objects.filter(pk=application.pk).first()
        if current is not None and current.status == APPLICATION_REVERSED:
            return current  # idempotent: already reversed by this or another writer
        raise PaymentServiceError("This application is no longer in an applied state to reverse.")

    payment = application.payment
    released = ClientPayment.objects.filter(
        pk=payment.pk, consumed_cents__gte=application.amount_cents
    ).update(consumed_cents=F("consumed_cents") - application.amount_cents)
    if released == 0:
        raise PaymentServiceError("Cannot release more funds than this payment has reserved.")

    # B2: reversing a credit-funded application restores that source credit's
    # spendable balance exactly once (derived from the now-reversed application),
    # so the freed credit is not silently lost from its origin.
    if application.correction_credit_id is not None:
        recompute_correction_credit(application.correction_credit)

    # C2a: if this application reached the ledger, reversing it must post an
    # audited linked reversal through the same boundary, inside this same
    # transaction. Only an application that produced a real journal movement is
    # reversed; an advance/direct no-post decision had no movement to undo. A
    # posting failure rolls the operational reversal back too, so a half-reversed
    # state cannot exist. reverse_to_no_post is itself idempotent: an already
    # reversed application is never reversed a second time.
    _reverse_application_posting(application, actor=actor, reason=reason.strip())

    PaymentCorrection.objects.create(
        payment=payment,
        application=application,
        field="application.status",
        previous_value=APPLICATION_APPLIED,
        new_value=APPLICATION_REVERSED,
        reason=reason.strip(),
        actor=actor,
    )
    application.refresh_from_db()
    return application


def _reverse_application_posting(application: PaymentApplication, *, actor: str, reason: str):
    """Post the linked reversal for a previously posted application (C2a)."""
    event_key = lm.derived_application_event_key(application.pk)
    record = (
        PostingRecord.objects.filter(event_key=event_key, entry__isnull=False)
        .order_by("revision")
        .last()
    )
    if record is None:
        return  # never posted, or an explicit no-post decision: nothing to reverse
    lc.reverse_to_no_post(
        event_key,
        target_revision=record.revision,
        actor=actor,
        reason=reason,
        economic_date=timezone.localdate(),
        currency=record.entry.currency,
        source_refs=[
            lm._ref("m3_application", application.pk),
            lm._ref("m3_receipt", application.payment_id),
        ],
        decision_entry_type=JOURNAL_ENTRY_NORMAL,
    )


@transaction.atomic
def reverse_payment(payment: ClientPayment, reason: str, *, actor: str = "owner") -> ClientPayment:
    """Reverse a payment and all of its applied applications; keep originals.

    R2: the payment status transition is a durable compare-and-set against the
    CURRENT database row, so a stale instance cannot reverse an already-reversed
    payment twice. Each application reversal is itself CAS-guarded (R1).
    """
    if not reason or not reason.strip():
        raise PaymentServiceError("A reversal reason is required.")

    current = ClientPayment.objects.filter(pk=payment.pk).first()
    if current is None:
        raise PaymentServiceError("This payment no longer exists.")
    if current.status == CLIENT_PAYMENT_REVERSED:
        return current  # idempotent: already reversed
    previous_status = current.status

    # R3: a receipt with active refund dependencies cannot be reversed out from
    # under them. Cancel proposed intents or reverse confirmed refunds first; a
    # reversal must not imply cash moved on its own (M3-003 behaviors 2/4/5).
    open_intents = RefundIntent.objects.filter(
        payment=payment, status=REFUND_INTENT_PROPOSED
    ).count()
    open_refunds = Refund.objects.filter(payment=payment, status=REFUND_DISBURSED).count()
    if open_intents or open_refunds:
        raise PaymentServiceError(
            "This receipt has active refund dependencies. Cancel proposed refund "
            "intents or reverse confirmed refunds before reversing the receipt."
        )

    for application in payment.applications.filter(status=APPLICATION_APPLIED):
        reverse_application(application, f"Reversal of payment {payment.pk}: {reason.strip()}", actor=actor)

    from .models import ReceiptComponentReview
    mileage_review = ReceiptComponentReview.objects.filter(payment=current, mileage_cents__gt=0).first()
    if mileage_review:
        lc.reverse_to_no_post(
            mileage_review.event_key, target_revision=mileage_review.revision,
            actor=actor, reason=reason.strip(), economic_date=timezone.localdate(),
            currency=current.currency, source_refs=[lm._ref("m3_receipt", current.pk)],
            decision_entry_type=JOURNAL_ENTRY_NORMAL,
        )

    reversed_rows = ClientPayment.objects.filter(
        pk=payment.pk, status__in=(CLIENT_PAYMENT_PENDING, CLIENT_PAYMENT_RECEIVED)
    ).update(status=CLIENT_PAYMENT_REVERSED, reversed_at=timezone.now())
    if reversed_rows == 0:
        raise PaymentServiceError("This payment was reversed by another action; reload and retry.")

    PaymentCorrection.objects.create(
        payment=payment,
        field="payment.status",
        previous_value=previous_status,
        new_value=CLIENT_PAYMENT_REVERSED,
        reason=reason.strip(),
        actor=actor,
    )
    payment.refresh_from_db()
    return payment


# --- Audited correction of confirmed facts ------------------------------------


@transaction.atomic
def correct_payment_fact(payment: ClientPayment, field: str, new_value, reason: str, *, actor: str = "owner") -> ClientPayment:
    """Change a consequential confirmed payment fact with an audit trail.

    Silent overwrite is forbidden (AGENTS.md rule 5). Only non-consequential
    descriptive fields and the receipt/bank dates are editable here; amount,
    client and account changes that would alter funding are handled through a
    reversal plus a corrected record so the money history stays exact.
    """
    if not reason or not reason.strip():
        raise PaymentServiceError("A reasoned correction is required.")
    editable = {"reference", "evidence_note", "bank_posted_on", "received_on"}
    if field not in editable:
        raise PaymentServiceError(
            f"'{field}' cannot be edited directly. Reverse the payment and record a corrected one."
        )
    current = ClientPayment.objects.filter(pk=payment.pk).first()
    if current is None:
        raise PaymentServiceError("This payment no longer exists.")
    if current.status == CLIENT_PAYMENT_REVERSED:
        raise PaymentServiceError("A reversed payment cannot be corrected in place.")
    previous_value = getattr(current, field)
    setattr(current, field, new_value)
    current.save(update_fields=[field])
    PaymentCorrection.objects.create(
        payment=payment,
        field=field,
        previous_value=str(previous_value),
        new_value=str(new_value),
        reason=reason.strip(),
        actor=actor,
    )
    payment.refresh_from_db()
    return payment
