"""M3-003 available client funds, credits/advances and refunds service.

Controlling documents: M3_003_TICKET.md (behavior 1–5, acceptance C1–C6),
M3_ROADMAP.md (DEC-M3-RECEIPT-001), M3_M4_HANDOFF.md (funding provenance,
refund-vs-intent, correction atomicity), M0_ACCOUNTING_CONTRACT.md (overpayment
credit vs intentional advance vs refund), V1_PORTABILITY.md (stable IDs/links).

Boundary: cash-basis revenue is never invented here, no tax treatment, no bank
import, no invented cash. Money is integer USD cents. A refund *intent* reserves
funds but moves none, and posts nothing: only a confirmed `Refund` discharges the
reservation, and it consumes the originating receipt exactly once. Credits/advances
are purposes on the originating receipt, never a second fabricated payment.

M4-003 C2a added the one posting boundary this service owns: confirming a refund of
a receipt's owner-reviewed client-credit component posts Dr Client Credits / Cr the
actual funding account (M0_ACCOUNTING_CONTRACT rows 34/36), and reversing that
refund posts the audited linked reversal. Both go through the single posting
boundary inside the same transaction as the operational transition; a posting
failure rolls the whole action back. Refunds funded by a correction-origin credit
still post nothing here — that credit's ledger counterpart belongs to the funded
correction package (C2b).
"""

import datetime
import time
import uuid

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.db.utils import OperationalError
from django.utils import timezone

from . import db_conflicts
from .models import (
    CLIENT_PAYMENT_RECEIVED,
    CURRENCY_USD,
    FUNDING_KIND_ADVANCE,
    FUNDING_KIND_CREDIT,
    FUNDING_KIND_DIRECT,
    FUNDING_KIND_OTHER,
    FUND_PURPOSE_ACCIDENTAL_CREDIT,
    FUND_PURPOSE_CHOICES,
    FUND_PURPOSE_NEEDS_REVIEW,
    FUND_PURPOSE_OTHER_REVIEWED,
    FUND_PURPOSE_SERVICE_ADVANCE,
    JOURNAL_ENTRY_NORMAL,
    PostingRecord,
    REFUND_DISBURSED,
    REFUND_INTENT_CANCELLED,
    REFUND_INTENT_CONFIRMED,
    REFUND_INTENT_PROPOSED,
    REFUND_REVERSED,
    ClientFundClassification,
    ClientPayment,
    CorrectionCredit,
    LegacyInvoice,
    PaymentApplication,
    PaymentCorrection,
    Refund,
    RefundIntent,
)
from .payments import (
    PaymentServiceError,
    apply_payment,
    available_funds_cents,
    correction_credit_remaining,
    correction_credit_spendable_cents,
    new_request_id,
    recompute_correction_credit,
    reviewed_pool_headroom_cents,
    reviewed_receipt_components,
    verify_source_cap,
    whole_cents,
)
from . import ledger_corrections as lc
from . import ledger_mapping as lm
from . import source_facts


class FundsServiceError(ValidationError):
    """Domain-level error for funds classification and refund operations."""


PURPOSE_TO_FUNDING_KIND = {
    FUND_PURPOSE_NEEDS_REVIEW: FUNDING_KIND_DIRECT,
    FUND_PURPOSE_ACCIDENTAL_CREDIT: FUNDING_KIND_CREDIT,
    FUND_PURPOSE_SERVICE_ADVANCE: FUNDING_KIND_ADVANCE,
    FUND_PURPOSE_OTHER_REVIEWED: FUNDING_KIND_OTHER,
}

VALID_PURPOSES = {choice for choice, _ in FUND_PURPOSE_CHOICES}


# --- Classifying the remainder of a receipt -----------------------------------


@transaction.atomic
def classify_funds(
    payment: ClientPayment,
    purpose: str,
    *,
    reviewed_on: datetime.date | None = None,
    note: str = "",
    actor: str = "owner",
) -> ClientFundClassification:
    """Give a received payment's remainder an explicit business purpose.

    The purpose is preserved on the originating receipt (behavior 1). Changing
    an already-confirmed purpose is an audited correction, never a silent
    overwrite (AGENTS.md rule 5). Classification itself never moves money.
    """
    if payment.status != CLIENT_PAYMENT_RECEIVED:
        raise FundsServiceError("Only a confirmed received payment can be classified.")
    if purpose not in VALID_PURPOSES:
        raise FundsServiceError("Choose a valid business purpose for these funds.")

    classification, created = ClientFundClassification.objects.get_or_create(payment=payment)
    if not created and classification.purpose != purpose:
        PaymentCorrection.objects.create(
            payment=payment,
            field="classification.purpose",
            previous_value=classification.purpose,
            new_value=purpose,
            reason=(note or "").strip() or "Purpose reclassified.",
            actor=actor,
        )

    classification.purpose = purpose
    classification.reviewed_by = actor
    classification.reviewed_on = reviewed_on or timezone.localdate()
    if note:
        classification.note = note.strip()
    classification.save()
    return classification


def funding_kind_for(payment: ClientPayment) -> str:
    classification = getattr(payment, "classification", None)
    if classification is None:
        return FUNDING_KIND_DIRECT
    return PURPOSE_TO_FUNDING_KIND.get(classification.purpose, FUNDING_KIND_DIRECT)


@transaction.atomic
def apply_available_funds(
    payment: ClientPayment, applications, *, actor: str = "owner", request_id: str | None = None
):
    """Apply a receipt's funds, tagging the application with its funding kind.

    Consuming a recognized credit/advance uses the same application service and
    the same originating receipt, so it is never represented as a second new
    receipt (M3_M4_HANDOFF.md; behavior 3). R6: the common guided path must use
    this wrapper so a reviewed advance/credit keeps its provenance instead of
    collapsing to `direct`. R4: the stable apply identity is carried through.
    """
    kind = funding_kind_for(payment)
    items = []
    for item in applications:
        entry = dict(item)
        entry.setdefault("funding_kind", kind)
        items.append(entry)
    return apply_payment(payment, items, actor=actor, request_id=request_id)


# --- Correction-origin credit (R10) -------------------------------------------


def correction_credit_remaining_cents(payment: ClientPayment) -> int:
    """Exact correction-origin credit still available on a receipt (R10/B1).

    Derived from each credit's durable sources (its applications, pending refund
    reservations and confirmed refunds) so retries and reversals can never
    double-count or lose a source identity.
    """
    return correction_credit_spendable_cents(payment)


def _assert_correction_replay_matches(prior, target, amount, effective_date, source_credit):
    """D3: compare a replayed credit operation's immutable input facts against the
    preserved original facts before returning the durable result. Mismatched
    target/amount/date/selected-source under the same identity is a conflicting new
    operation, not a replay."""
    def key_of(app):
        return ("legacy", app.legacy_invoice_id) if app.legacy_invoice_id else ("invoice", app.invoice_id)

    requested_key = ("legacy", target.pk) if isinstance(target, LegacyInvoice) else ("invoice", target.pk)
    prior_targets = {key_of(a) for a in prior}
    prior_total = sum(int(a.amount_cents) for a in prior)
    prior_dates = {a.effective_date.isoformat() for a in prior}
    prior_sources = {a.correction_credit_id for a in prior}

    mismatch = (
        prior_targets != {requested_key}
        or prior_total != int(amount)
        or prior_dates != {effective_date.isoformat()}
    )
    if source_credit is not None:
        mismatch = mismatch or prior_sources != {source_credit.pk}
    if mismatch:
        raise FundsServiceError(
            "This operation identity was already used with different facts. "
            "Replay returns the original applications; a changed target, amount, "
            "date or source must use a new operation identity."
        )


@transaction.atomic
def apply_correction_credit(
    payment: ClientPayment,
    target,
    amount_cents: int,
    effective_date,
    *,
    actor: str = "owner",
    request_id: str | None = None,
    source_credit: CorrectionCredit | None = None,
) -> list:
    """Apply funds drawn specifically from correction-origin credit (R10/B1/B3).

    Distinct from ``apply_available_funds``: the draw is split into one durable
    application row per source ``CorrectionCredit`` (preserving each origin),
    each row linked to the exact credit it consumes. The credit balances are
    recomputed from sources (never incremented twice), and the whole operation is
    idempotent on ``request_id`` (replay returns the original rows). Shared
    consumption caps still apply through ``apply_payment`` (no over-consumption,
    no fabricated receipt).
    """
    try:
        amount = whole_cents(amount_cents, label="correction credit application")
    except PaymentServiceError as exc:
        raise FundsServiceError(str(exc))
    if amount <= 0:
        raise FundsServiceError("A correction credit application must be positive.")

    base = (request_id or "").strip() or None

    # D3: durable whole-operation result first, but only when the requested
    # immutable facts match the preserved original facts. A replay after full
    # consumption/reversal/correction returns the original history; a changed
    # target/amount/date/selected-source under the same identity is a conflicting
    # new operation and is rejected — never re-planned against current balances.
    if base is not None:
        prior = list(PaymentApplication.objects.filter(payment=payment, request_id=base))
        if prior:
            _assert_correction_replay_matches(
                prior, target, amount, effective_date, source_credit
            )
            return prior

    if source_credit is not None:
        if source_credit.payment_id != payment.pk:
            raise FundsServiceError("That correction credit belongs to a different receipt.")
        credit_set = [source_credit]
    else:
        credit_set = list(CorrectionCredit.objects.filter(payment=payment).order_by("created_at"))

    # Split the draw into one durable row per source credit (preserving each
    # origin, B3). A replay of the whole operation is handled by apply_payment's
    # durable request_id lookup — not by a mutable re-plan (C3).
    plan: list[tuple[CorrectionCredit, int]] = []
    remaining = amount
    for credit in credit_set:
        available = correction_credit_remaining(credit)
        if available <= 0:
            continue
        take = min(available, remaining)
        plan.append((credit, take))
        remaining -= take
        if remaining <= 0:
            break
    if remaining > 0:
        raise FundsServiceError(
            "Not enough correction credit remains on this receipt for that application."
        )

    items = [
        {
            "invoice": target,
            "amount_cents": take,
            "effective_date": effective_date,
            "funding_kind": FUNDING_KIND_CREDIT,
            "source_credit": credit,
        }
        for credit, take in plan
    ]
    try:
        return apply_payment(payment, items, actor=actor, request_id=base)
    except PaymentServiceError as exc:
        raise FundsServiceError(str(exc))


# --- Refund intent (proposed; reserves funds, moves none) --------------------


MAX_WRITE_ATTEMPTS = 6


def _retry_serialized(command, *args, **kwargs):
    """Re-run a refund command when SQLite refused its write because a competing
    committed write made this transaction's read snapshot stale.

    M4-003 C2a makes the reviewed client-credit pool a *shared* limit: an
    application and a refund both draw from it, and the pool guard is a read taken
    inside the command's own transaction. On SQLite `select_for_update()` is
    ineffective (M0_TECHNICAL_PLAN.md), so the durable guard is the conditional
    UPDATE on the payment's consumed/reserved columns: the losing writer is
    refused by the database, then re-decides against the committed pool and
    refuses with a plain domain error instead of consuming the same credit twice.
    Only the genuine serialization conflict is retried; every other failure is
    raised unchanged so a real defect is never dressed up as a race (db_conflicts).
    The operation identity is generated by the caller *outside* the retry, so a
    retry replays the same operation instead of inventing a second one.
    """
    attempts = 0
    while True:
        try:
            return command(*args, **kwargs)
        except OperationalError as exc:
            if not db_conflicts.is_serialization_conflict(exc):
                raise
            attempts += 1
            if attempts >= MAX_WRITE_ATTEMPTS:
                raise FundsServiceError(
                    "This record was being changed by another action; try again."
                ) from exc
            time.sleep(0.05 * attempts)


def create_refund_intent(
    client,
    payment: ClientPayment,
    amount_cents: int,
    *,
    request_id: str | None = None,
    intended_source_account=None,
    correction_credit=None,
    source_receipt_credit: bool = False,
    note: str = "",
    actor: str = "owner",
) -> RefundIntent:
    """Propose a refund and reserve the funds it expects to return.

    Reservation competes with applications for the same receipt headroom, so a
    concurrent application cannot overspend the receipt (behavior 4, C5). No
    money moves and no ledger posting happens here. Idempotent on `request_id`.

    M4-003 C2a provenance (mutually exclusive, never inferred from the amount):
    - `correction_credit` returns a specific correction-origin credit (its own
      remaining balance caps the refund);
    - `source_receipt_credit` returns this receipt's own owner-reviewed
      client-credit component (row 34/36); the reviewed credit pool, shared with
      applications, caps the refund.
    A blank-source refund is an ordinary-pool refund and posts nothing yet.
    """
    request_id = (request_id or "").strip() or new_request_id()
    return _retry_serialized(
        _create_refund_intent_atomic,
        client,
        payment,
        amount_cents,
        request_id=request_id,
        intended_source_account=intended_source_account,
        correction_credit=correction_credit,
        source_receipt_credit=source_receipt_credit,
        note=note,
        actor=actor,
    )


@transaction.atomic
def _create_refund_intent_atomic(
    client,
    payment: ClientPayment,
    amount_cents: int,
    *,
    request_id: str,
    intended_source_account=None,
    correction_credit=None,
    source_receipt_credit: bool = False,
    note: str = "",
    actor: str = "owner",
) -> RefundIntent:
    if payment.status != CLIENT_PAYMENT_RECEIVED:
        raise FundsServiceError("Only confirmed received funds can be refunded.")
    if payment.client_id != client.id:
        raise FundsServiceError("This payment belongs to a different client.")
    if payment.currency != CURRENCY_USD:
        raise FundsServiceError("Only USD refunds are supported in v1.")
    if correction_credit is not None and source_receipt_credit:
        raise FundsServiceError(
            "A refund returns one funding source; choose either a correction "
            "credit or this receipt's reviewed client-credit component, not both."
        )
    try:
        amount = whole_cents(amount_cents, label="refund amount")
    except PaymentServiceError as exc:
        raise FundsServiceError(str(exc))

    existing = RefundIntent.objects.filter(request_id=request_id).first()
    if existing is not None:
        if (
            existing.payment_id != payment.pk
            or int(existing.amount_cents) != amount
            or existing.intended_source_account_id != (intended_source_account.pk if intended_source_account is not None else None)
            or existing.correction_credit_id != (correction_credit.pk if correction_credit is not None else None)
            or bool(existing.source_receipt_credit) != bool(source_receipt_credit)
            or existing.note != (note or "").strip()
        ):
            raise FundsServiceError("This operation identity was already used with different facts.")
        return existing

    if correction_credit is not None:
        if correction_credit.payment_id != payment.pk:
            raise FundsServiceError("That correction credit belongs to a different receipt.")
        if correction_credit_remaining(correction_credit) < amount:
            raise FundsServiceError(
                "That correction credit has less remaining than the proposed refund."
            )
    elif source_receipt_credit:
        # C2a: returning the receipt's own reviewed client-credit component. The
        # reviewed credit pool is shared with applications, so the same headroom
        # guard prevents an application and a refund consuming it twice.
        reviewed = reviewed_receipt_components(payment)
        if not (reviewed or {}).get("credit_cents"):
            raise FundsServiceError(
                "Review and post this receipt before its reviewed client-credit "
                "component can be refunded."
            )
        headroom = reviewed_pool_headroom_cents(payment, FUNDING_KIND_CREDIT)
        if headroom is None or amount > headroom:
            raise FundsServiceError(
                f"This receipt has only ${max(headroom or 0, 0) / 100:.2f} left of its "
                f"reviewed client-credit funds (applications and refunds share the "
                f"pool); that refund needs ${amount / 100:.2f}."
            )
    else:
        # C4: a blank-source refund is an ordinary-pool refund and must be capped
        # by the receipt's own (advance/other) headroom, never by a distinct
        # correction-credit pool. Read current balances from the database so a
        # stale caller-held instance cannot overstate the headroom.
        current = ClientPayment.objects.get(pk=payment.pk)
        spendable_credit = correction_credit_spendable_cents(current)
        ordinary_headroom = max(available_funds_cents(current) - spendable_credit, 0)
        if amount > ordinary_headroom:
            raise FundsServiceError(
                f"Advance/other funds have only ${ordinary_headroom / 100:.2f} unapplied "
                f"(correction credits are kept separate); that refund needs "
                f"${amount / 100:.2f}. Choose the correction credit as the source instead."
            )

    # M4-005 C3 F4: the reservation is capped by the CURRENT reviewed source
    # amount, so a receipt the owner corrected downward cannot fund a refund
    # beyond what it now is. The original evidence row is untouched.
    cap_source = ClientPayment.objects.get(pk=payment.pk)
    source_cap = source_facts.current_source_amount_cents(cap_source)
    reserved = ClientPayment.objects.filter(
        pk=payment.pk,
        status=CLIENT_PAYMENT_RECEIVED,
        consumed_cents__lte=source_cap - F("reserved_cents") - amount,
    ).update(reserved_cents=F("reserved_cents") + amount)
    if reserved == 0:
        raise FundsServiceError(
            "There are not enough available funds on this payment to propose that refund."
        )
    verify_source_cap(
        ClientPayment.objects.get(pk=payment.pk),
        label="that refund proposal",
        error=FundsServiceError,
    )

    intent = RefundIntent.objects.create(
        client=client,
        payment=payment,
        request_id=request_id,
        amount_cents=amount,
        currency=payment.currency,
        intended_source_account=intended_source_account,
        correction_credit=correction_credit,
        source_receipt_credit=bool(source_receipt_credit),
        note=(note or "").strip(),
        status=REFUND_INTENT_PROPOSED,
        created_by=actor,
    )
    # B3: reserving a credit refund reduces that credit's spendable headroom so a
    # concurrent ordinary application cannot overspend the reserved pool.
    if correction_credit is not None:
        recompute_correction_credit(correction_credit)
    return intent


def confirm_refund(
    intent: RefundIntent,
    source_account,
    disbursed_on: datetime.date,
    *,
    request_id: str | None = None,
    evidence_reference: str = "",
    evidence_note: str = "",
    actor: str = "owner",
) -> Refund:
    """Record the actual evidenced disbursement and discharge the reservation.

    Confirmation requires the real source account and disbursement date
    (behavior 4). R1/R3: the intent transition is a durable compare-and-set
    against its CURRENT database status, and the reservation move requires the
    originating payment to still be a live received receipt with reserved
    headroom. A stale or already-confirmed intent cannot move funds a second
    time or confirm against a reversed receipt. Idempotent: a confirmed intent
    returns its existing refund.
    """
    if source_account is None:
        raise FundsServiceError("Select the actual account the refund was paid from.")
    if disbursed_on is None:
        raise FundsServiceError("An actual disbursement date is required to confirm a refund.")
    request_id = (request_id or "").strip() or new_request_id()
    return _retry_serialized(
        _confirm_refund_atomic,
        intent,
        source_account,
        disbursed_on,
        request_id=request_id,
        evidence_reference=evidence_reference,
        evidence_note=evidence_note,
        actor=actor,
    )


@transaction.atomic
def _confirm_refund_atomic(
    intent: RefundIntent,
    source_account,
    disbursed_on: datetime.date,
    *,
    request_id: str,
    evidence_reference: str = "",
    evidence_note: str = "",
    actor: str = "owner",
) -> Refund:
    existing = Refund.objects.filter(request_id=request_id).first()
    if existing is not None:
        if (
            existing.intent_id != intent.pk
            or int(existing.amount_cents) != int(intent.amount_cents)
            or existing.source_account_id != source_account.pk
            or existing.disbursed_on != disbursed_on
            or existing.evidence_reference != (evidence_reference or "").strip()
            or existing.evidence_note != (evidence_note or "").strip()
        ):
            raise FundsServiceError("This operation identity was already used with different facts.")
        return existing

    claimed = RefundIntent.objects.filter(
        pk=intent.pk, status=REFUND_INTENT_PROPOSED
    ).update(status=REFUND_INTENT_CONFIRMED, resolved_at=timezone.now())
    if claimed == 0:
        current = RefundIntent.objects.filter(pk=intent.pk).first()
        if current is not None and current.status == REFUND_INTENT_CONFIRMED:
            existing_refund = current.refunds.first()
            if existing_refund is not None:
                return existing_refund
            raise FundsServiceError("This refund intent is already confirmed.")
        raise FundsServiceError("Only a proposed refund intent can be confirmed.")

    amount = intent.amount_cents
    # M4-005 C3 F4: the disbursement guard is capped by the CURRENT reviewed
    # source amount as well, so a correction that landed after this refund was
    # proposed cannot be out-executed by the older, larger reservation.
    cap_source = ClientPayment.objects.get(pk=intent.payment_id)
    source_cap = source_facts.current_source_amount_cents(cap_source)
    moved = ClientPayment.objects.filter(
        pk=intent.payment_id,
        status=CLIENT_PAYMENT_RECEIVED,
        reserved_cents__gte=amount,
        consumed_cents__lte=source_cap - amount,
    ).update(
        reserved_cents=F("reserved_cents") - amount,
        consumed_cents=F("consumed_cents") + amount,
    )
    if moved == 0:
        raise FundsServiceError("The reserved funds for this refund are no longer available.")
    verify_source_cap(
        ClientPayment.objects.get(pk=intent.payment_id),
        label="that refund",
        error=FundsServiceError,
    )

    refund = Refund.objects.create(
        intent=intent,
        client=intent.client,
        payment=intent.payment,
        request_id=request_id,
        amount_cents=amount,
        currency=intent.currency,
        source_account=source_account,
        disbursed_on=disbursed_on,
        evidence_reference=(evidence_reference or "").strip(),
        evidence_note=(evidence_note or "").strip(),
        confirmed_by=actor,
        status=REFUND_DISBURSED,
    )
    # R10/B2: a confirmed refund consumes its correction-origin credit exactly
    # once; the credit balance is recomputed from sources (disbursed refund), so
    # a replayed confirmation cannot decrement it twice.
    if intent.correction_credit_id is not None:
        recompute_correction_credit(intent.correction_credit)

    # C2a: an actual refund of this receipt's owner-reviewed client-credit
    # component posts Dr Client Credits / Cr the real funding account (row 34/36),
    # inside this same transaction. C2b adds the same posting for a refund of a
    # correction-origin credit whose funded correction posted its ledger credit:
    # the debit then reduces a credit the ledger really recognizes. A correction
    # credit whose freed funds were never reviewed stays unposted (Needs Review),
    # as does a blank-source (ordinary/advance) refund: posting either would move
    # Client Credits with no balance behind it. A posting failure rolls the whole
    # confirmation back, so a half-consumed, half-posted refund cannot exist.
    if intent.source_receipt_credit or (
        intent.correction_credit_id is not None
        and intent.correction_credit.ledger_entry_id is not None
    ):
        lm.post_credit_refund(
            event_key=lm.derived_refund_event_key(refund.pk),
            refund=refund,
            actor=actor,
            reason=(evidence_note or "").strip() or "refund reviewed client credit",
        )
    return refund


def cancel_refund_intent(intent: RefundIntent, reason: str, *, actor: str = "owner") -> RefundIntent:
    """Release a proposed refund's reservation without moving money.

    R1: the transition is a durable compare-and-set against the intent's
    CURRENT database status, so a stale or already-resolved intent cannot
    release reserved funds a second time.
    """
    if not reason or not reason.strip():
        raise FundsServiceError("A cancellation reason is required.")
    return _retry_serialized(_cancel_refund_intent_atomic, intent, reason.strip(), actor=actor)


@transaction.atomic
def _cancel_refund_intent_atomic(
    intent: RefundIntent, reason: str, *, actor: str = "owner"
) -> RefundIntent:
    claimed = RefundIntent.objects.filter(
        pk=intent.pk, status=REFUND_INTENT_PROPOSED
    ).update(status=REFUND_INTENT_CANCELLED, resolved_at=timezone.now())
    if claimed == 0:
        current = RefundIntent.objects.filter(pk=intent.pk).first()
        if current is not None and current.status == REFUND_INTENT_CANCELLED:
            return current  # idempotent: already cancelled
        if current is not None and current.status == REFUND_INTENT_CONFIRMED:
            raise FundsServiceError("A confirmed refund is reversed, not cancelled.")
        raise FundsServiceError("Only a proposed refund intent can be cancelled.")

    released = ClientPayment.objects.filter(
        pk=intent.payment_id, reserved_cents__gte=intent.amount_cents
    ).update(reserved_cents=F("reserved_cents") - intent.amount_cents)
    if released == 0:
        raise FundsServiceError("Cannot release more reserved funds than this intent holds.")

    # B3: cancelling a credit refund releases the reserved headroom back to the
    # source credit exactly once (derived), so the freed credit is not lost.
    if intent.correction_credit_id is not None:
        recompute_correction_credit(intent.correction_credit)

    PaymentCorrection.objects.create(
        payment=intent.payment,
        field="refund_intent.status",
        previous_value=REFUND_INTENT_PROPOSED,
        new_value=REFUND_INTENT_CANCELLED,
        reason=reason.strip(),
        actor=actor,
    )
    intent.refresh_from_db()
    return intent


def reverse_refund(refund: Refund, reason: str, *, actor: str = "owner") -> Refund:
    """Reverse a confirmed refund and release its consumed funds; keep history.

    A reversal never implies a bookkeeping correction moved cash on its own
    (behavior 5): it is an explicit, audited action with a reason. R1: the
    transition is a durable compare-and-set against the refund's CURRENT
    database status, so a stale or already-reversed refund cannot release
    consumed funds a second time or touch another refund's consumption.
    """
    if not reason or not reason.strip():
        raise FundsServiceError("A reversal reason is required.")
    return _retry_serialized(_reverse_refund_atomic, refund, reason.strip(), actor=actor)


@transaction.atomic
def _reverse_refund_atomic(refund: Refund, reason: str, *, actor: str = "owner") -> Refund:
    claimed = Refund.objects.filter(
        pk=refund.pk, status=REFUND_DISBURSED
    ).update(status=REFUND_REVERSED, reversed_at=timezone.now())
    if claimed == 0:
        current = Refund.objects.filter(pk=refund.pk).first()
        if current is not None and current.status == REFUND_REVERSED:
            return current  # idempotent: already reversed
        raise FundsServiceError("Only a disbursed refund can be reversed.")

    released = ClientPayment.objects.filter(
        pk=refund.payment_id, consumed_cents__gte=refund.amount_cents
    ).update(consumed_cents=F("consumed_cents") - refund.amount_cents)
    if released == 0:
        raise FundsServiceError("Cannot release more funds than this refund consumed.")

    # B2: reversing a confirmed credit refund restores its source credit's
    # spendable balance exactly once (derived from the now-reversed refund).
    if refund.intent_id is not None and refund.intent.correction_credit_id is not None:
        recompute_correction_credit(refund.intent.correction_credit)

    # C2a: a refund that reached the ledger must have its journal movement undone
    # by an audited linked reversal through the same posting boundary, inside this
    # same transaction — reversing the operational row alone would leave the
    # ledger asserting money left the business that no longer did. A posting
    # failure rolls the operational reversal back with it. A refund that never
    # posted (a correction-origin or ordinary refund, or a receipt whose review
    # predates C2a) has no movement to reverse.
    _reverse_refund_posting(refund, actor=actor, reason=reason.strip())

    PaymentCorrection.objects.create(
        payment=refund.payment,
        field="refund.status",
        previous_value=REFUND_DISBURSED,
        new_value=REFUND_REVERSED,
        reason=reason.strip(),
        actor=actor,
    )
    refund.refresh_from_db()
    return refund


def _reverse_refund_posting(refund: Refund, *, actor: str, reason: str):
    """Post the linked reversal for a previously posted refund (C2a)."""
    event_key = lm.derived_refund_event_key(refund.pk)
    record = (
        PostingRecord.objects.filter(event_key=event_key, entry__isnull=False)
        .order_by("revision")
        .last()
    )
    if record is None:
        return  # never posted: nothing to reverse
    lc.reverse_to_no_post(
        event_key,
        target_revision=record.revision,
        actor=actor,
        reason=reason,
        economic_date=timezone.localdate(),
        currency=refund.currency,
        source_refs=[lm._ref("m3_refund", refund.pk), lm._ref("m3_receipt", refund.payment_id)],
        decision_entry_type=JOURNAL_ENTRY_NORMAL,
    )


# --- Available-funds projection ---------------------------------------------


def payment_funds_summary(payment: ClientPayment) -> dict:
    """Per-receipt funding state: applied, reserved, available and purpose.

    R10: the correction-origin credit remaining is reported separately from the
    receipt's own (advance/other) available remainder, so the two are never
    merged into one indistinguishable pool in projections.

    Each credit's spendable remaining is computed exactly once from the prefetched
    reverse `correction_credits` manager (available_client_funds prefetches it) via
    the existing `correction_credit_remaining()`; the receipt total and the
    per-credit refund options are derived from that same pass, so callers never
    recompute a credit or re-query the credit set.
    """
    available = available_funds_cents(payment)
    # `correction_credits` is a reverse RelatedManager, not a list: read it
    # through `.all()` (populated by the prefetch in `available_client_funds`).
    # Iterating the manager directly raised a 500 once any receipt carried a
    # correction credit (F2). Each credit's remaining is computed once here and
    # reused for both the receipt total and the per-credit options.
    credit_remaining = [
        (credit, correction_credit_remaining(credit))
        for credit in payment.correction_credits.all()
    ]
    correction_credit_cents = sum(remaining for _, remaining in credit_remaining)
    credit_options = [
        {"credit": credit, "remaining_cents": remaining}
        for credit, remaining in credit_remaining
        if remaining > 0
    ]
    # C2a: an accepted component review gives this receipt its own named pools —
    # client credit, service advance, service money — each with its own reviewed
    # amount and its own remaining headroom. Applications and refunds draw the
    # credit pool together, so the screen has to show that headroom, not just the
    # receipt total, or the owner cannot tell why a draw was refused.
    reviewed = reviewed_receipt_components(payment)
    reviewed_pools = []
    if reviewed is not None:
        for funding_kind, label, pool_cents in (
            (FUNDING_KIND_CREDIT, "reviewed client credit", reviewed["credit_cents"]),
            (FUNDING_KIND_ADVANCE, "reviewed service advance", reviewed["advance_cents"]),
            (
                FUNDING_KIND_DIRECT,
                "reviewed service money",
                reviewed["service_cents"] + reviewed["reimbursement_cents"] + reviewed.get("mileage_cents", 0),
            ),
        ):
            if pool_cents <= 0:
                continue
            reviewed_pools.append(
                {
                    "label": label,
                    "reviewed_cents": pool_cents,
                    "remaining_cents": reviewed_pool_headroom_cents(payment, funding_kind) or 0,
                }
            )
    return {
        "payment": payment,
        "amount_cents": int(payment.amount_cents),
        "consumed_cents": int(payment.consumed_cents),
        "reserved_cents": int(payment.reserved_cents),
        "available_cents": available,
        "correction_credit_cents": correction_credit_cents,
        "other_available_cents": max(available - correction_credit_cents, 0),
        "credits": credit_options,
        "reviewed_pools": reviewed_pools,
        "reviewed_credit_cents": reviewed["credit_cents"] if reviewed else 0,
        "reviewed_credit_remaining_cents": next(
            (p["remaining_cents"] for p in reviewed_pools if p["label"] == "reviewed client credit"),
            None,
        ),
        "purpose": funding_kind_for(payment),
        "classification": getattr(payment, "classification", None),
    }
