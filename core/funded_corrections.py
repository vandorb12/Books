"""M3-004 funded invoice correction service.

Controlling documents: M3_004_TICKET.md (behavior 1–6, acceptance F1–F6),
M0_INVOICE_CONTRACT.md (payment-bearing correction), M0_ACCOUNTING_CONTRACT.md
($400→$300 example), M2_006_TICKET.md (replacement/retraction/abandon-resume),
M3_IMPLEMENTATION_HANDOFF.md and M3_M4_HANDOFF.md (funding provenance,
correction atomicity), V1_PORTABILITY.md (stable IDs/links).

Boundary: no ledger posting, no cash-basis revenue, no bank import, no Bill.com
API, no fabricated refund. Money is integer USD cents. A funded correction keeps
the real receipts, moves applications to a linked replacement (or a same-number
re-finalization) atomically up to the corrected total, and turns any excess into
an explicit correction-origin client credit. Payment history is never deleted
and an unposted operational event is never marked posted.

M4-003 C2b added the ledger counterpart of that freed credit: when the owner has
explicitly reviewed the composition of each receipt's freed funds, confirmation
posts a linked adjustment on the receipt's own posting chain (Dr the reviewed
income / Cr Client Credits) and links the credit to that entry. Without reviewed
facts, or when they do not match what was freed, nothing posts and the credit
stays an operational Needs Review row. The receipt's real cash posting is never
reversed or re-posted.

The ordinary unpaid correction guard (`corrections.require_unpaid`) is NOT
disabled: this module reaches the replacement builder through a narrowly scoped
funded review path that requires reason/actor and a stale-data signature.
"""

import datetime
import hashlib
import json
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .payments import (
    PaymentServiceError,
    active_exposure_cents,
    apply_payment,
    available_funds_cents,
    invoice_total_cents,
    new_request_id,
    reverse_application,
)


class FundedCorrectionError(ValidationError):
    """Domain-level error for funded correction operations."""


class StaleCorrectionError(FundedCorrectionError):
    """Raised when funding or invoice content changed after the review."""


# --- Signatures ---------------------------------------------------------------


def funding_signature(original):
    """Canonical hash of the funding facts a funded correction depends on.

    Includes every applied+received application on the original AND every
    confirmed received payment for that client with its consumed/reserved
    balances, so a new receipt recorded while a proposal is open makes the
    proposal stale (M3_004_TICKET F4). Pending (unconfirmed) receipts never fund
    anything and are excluded (DEC-M3-EVIDENCE-001).
    """
    from .models import APPLICATION_APPLIED, CLIENT_PAYMENT_RECEIVED, ClientPayment, PaymentApplication

    apps = list(
        PaymentApplication.objects.filter(
            invoice=original, status=APPLICATION_APPLIED,
            payment__status=CLIENT_PAYMENT_RECEIVED,
        ).order_by("pk")
    )
    app_rows = [[a.pk, a.payment_id, int(a.amount_cents), a.funding_kind] for a in apps]
    payments = ClientPayment.objects.filter(
        client_id=original.client_id, status=CLIENT_PAYMENT_RECEIVED
    ).order_by("pk")
    pay_rows = [[p.pk, int(p.amount_cents), int(p.consumed_cents), int(p.reserved_cents)] for p in payments]
    payload = {
        "invoice": original.pk,
        "total": invoice_total_cents(original),
        "applications": app_rows,
        "payments": pay_rows,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def content_signature(invoice):
    from .invoice_revisions import invoice_signature
    return invoice_signature(invoice)


def replacement_review_signature(invoice):
    """Reviewed identity of a replacement (R7/B4).

    Includes the invoice's content AND its currently issued PDF version, so the
    same content re-issued as a different PDF/version is a different reviewed
    identity and must be reviewed again before it can be approved.
    """
    from .invoice_documents import build_snapshot

    version = invoice.pdf_versions.filter(is_current=True).values_list("pk", flat=True).first()
    payload = {"content": build_snapshot(invoice), "version": version}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _credit_review_rows(proposal):
    """This proposal's reviewed credit facts as canonical signature input.

    Each row is ``[payment id, stated service cents, stated reimbursement
    cents]`` in stable order: exactly the facts a C2b confirmation is allowed
    to post from. Binding them into a preview identity means a confirmation is
    tied to the reviewed composition the owner actually saw; re-reviewing after
    a preview makes that preview stale instead of silently posting the new
    split (Codex C2b independent review).
    """
    from . import models as m

    return [
        [r.payment_id, int(r.service_cents), int(r.reimbursement_cents)]
        for r in m.CorrectionCreditReview.objects.filter(proposal=proposal).order_by("payment_id")
    ]


def replacement_preview_signature(proposal):
    """Read-only preview identity of the current finalized replacement (R7b/B4).

    The detail page embeds this value in its confirm form so a confirmation is
    bound to the exact replacement the page rendered: the proposal, the target
    invoice, that target's current issued content+PDF-version identity, the
    reviewed funding/content facts captured when the proposal was opened, and
    the current reviewed composition of the funds this correction frees. It
    performs no database write: viewing a page must not mutate the proposal or
    any economic record. Returns ``None`` for a non-replacement, non-open or
    not-yet-finalized target.
    """
    from . import models as m

    if proposal.mode != m.FUNDED_CORRECTION_MODE_REPLACEMENT or proposal.status != m.FUNDED_CORRECTION_OPEN:
        return None
    target = proposal.replacement
    if target is None or target.status not in (m.INVOICE_STATUS_FINALIZED, m.INVOICE_STATUS_SUBMITTED):
        return None
    payload = {
        "proposal": proposal.pk,
        "target": target.pk,
        "target_signature": replacement_review_signature(target),
        "funding": proposal.funding_signature,
        "content": proposal.content_signature,
        "credit_reviews": _credit_review_rows(proposal),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def same_number_preview_signature(proposal):
    """Read-only preview identity of an open same-number correction (C2b gate).

    A same-number confirmation re-finalizes the original in place and posts its
    ledger counterpart from the reviewed credit facts, so the confirmation must
    be bound to the exact reviewed composition the page rendered: the proposal,
    the reviewed funding/content facts, the proposed corrected snapshot, and
    the current reviewed credit rows. Returns ``None`` for a non-same-number or
    non-open proposal.
    """
    from . import models as m

    if proposal.mode != m.FUNDED_CORRECTION_MODE_SAME_NUMBER or proposal.status != m.FUNDED_CORRECTION_OPEN:
        return None
    payload = {
        "proposal": proposal.pk,
        "original": proposal.original_id,
        "funding": proposal.funding_signature,
        "content": proposal.content_signature,
        "snapshot": proposal.proposed_snapshot,
        "credit_reviews": _credit_review_rows(proposal),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def correction_preview_signature(proposal):
    """The current preview identity for either accepted funded-correction mode."""
    from . import models as m

    if proposal.mode == m.FUNDED_CORRECTION_MODE_SAME_NUMBER:
        return same_number_preview_signature(proposal)
    return replacement_preview_signature(proposal)



def target_preexisting_applied_cents(target, relocated_apps):
    """Applied, received funds already on the target that are NOT the ones being
    relocated (B4). For a same-number correction the target is the original, so
    every applied payment is one being relocated and this is 0; for a replacement
    it is the replacement's own already-applied funding, which must be counted
    against the target's total capacity rather than assumed to be zero.
    """
    from . import models as m

    if target is None:
        return 0
    relocated_pks = {a.pk for a in relocated_apps}
    total = 0
    for app in m.PaymentApplication.objects.filter(
        invoice=target, status=m.APPLICATION_APPLIED, payment__status=m.CLIENT_PAYMENT_RECEIVED
    ):
        if app.pk not in relocated_pks:
            total += int(app.amount_cents)
    return total


def correction_plan(proposal):
    """Read-only plan of what confirmation would do, shown before the button (R7).

    Mirrors `_relocate_applications`: each receipt's contribution is preserved in
    stable order, capped at the corrected total; anything that no longer fits
    becomes an excess client credit and the unbilled remainder is the remaining
    balance. Never mutates anything.
    """
    from . import models as m

    original = proposal.original
    apps = list(
        m.PaymentApplication.objects.filter(
            invoice=original, status=m.APPLICATION_APPLIED,
            payment__status=m.CLIENT_PAYMENT_RECEIVED,
        ).order_by("pk")
    )
    applied_cents = sum(int(a.amount_cents) for a in apps)

    if proposal.mode == m.FUNDED_CORRECTION_MODE_SAME_NUMBER:
        proposed_total = int(proposal.proposed_snapshot.get("total_cents", 0))
        target_obj = original
    else:
        target_obj = proposal.replacement
        if target_obj is not None and target_obj.status in (m.INVOICE_STATUS_FINALIZED, m.INVOICE_STATUS_SUBMITTED):
            proposed_total = invoice_total_cents(target_obj)
        else:
            proposed_total = None

    plan = {
        "original_total_cents": invoice_total_cents(original),
        "applied_cents": applied_cents,
        "proposed_total_cents": proposed_total,
        "target_applied_cents": 0,
        "retained_cents": 0,
        "remaining_balance_cents": 0,
        "excess_cents": 0,
        "planned_applications": [],
    }
    if proposed_total is None:
        return plan

    target_applied = target_preexisting_applied_cents(target_obj, apps)
    plan["target_applied_cents"] = target_applied
    capacity = max(proposed_total - target_applied, 0)
    for app in apps:
        take = min(int(app.amount_cents), capacity)
        excess = int(app.amount_cents) - take
        capacity -= take
        plan["retained_cents"] += take
        plan["excess_cents"] += excess
        plan["planned_applications"].append({
            "payment": app.payment,
            "amount_cents": take,
            "excess_cents": excess,
            "funding_kind": app.funding_kind,
        })
    plan["remaining_balance_cents"] = max(proposed_total - target_applied - plan["retained_cents"], 0)
    return plan


# --- Read-only preview (behavior 1/3: show all funding sources first) ---------


def preview_funded_correction(original):
    """Inspect an invoice's funding sources and totals without changing anything."""
    from .models import APPLICATION_APPLIED, CLIENT_PAYMENT_RECEIVED, PaymentApplication

    if active_exposure_cents(original) <= 0:
        raise FundedCorrectionError(
            "This invoice has no confirmed applied payments. Use the ordinary "
            "correction flow instead of a funded correction."
        )
    apps = list(
        PaymentApplication.objects.filter(
            invoice=original, status=APPLICATION_APPLIED,
            payment__status=CLIENT_PAYMENT_RECEIVED,
        ).select_related("payment").order_by("pk")
    )
    sources = []
    for app in apps:
        sources.append({
            "application": app,
            "payment": app.payment,
            "amount_cents": int(app.amount_cents),
            "funding_kind": app.funding_kind,
        })
    return {
        "original": original,
        "original_total_cents": invoice_total_cents(original),
        "applied_cents": sum(int(a.amount_cents) for a in apps),
        "sources": sources,
    }


# --- Propose ------------------------------------------------------------------


@transaction.atomic
def propose_funded_correction(
    original,
    *,
    mode,
    reason,
    actor,
    due_date=None,
    proposed_snapshot=None,
    request_id=None,
):
    """Create an open, reviewable funded-correction proposal.

    Replacement mode requires an already-retracted submitted invoice and reuses
    (or builds) the single linked replacement draft — a retry never creates a
    second successor. Same-number mode requires an unsent finalized invoice and
    stores a reviewed corrected snapshot; it never forces a fictitious submission
    (M3_004_TICKET behavior 6). Building the replacement transfers source
    reservations to the draft (kept reserved, never released to unbilled) but
    leaves every application untouched until confirmation.
    """
    from . import models as m
    from .corrections import CorrectionServiceError, _build_replacement
    from .invoice_revisions import recalculate

    if (original.document_snapshot or {}).get("mileage_cents"):
        raise FundedCorrectionError(
            "Reverse the payment applications before correcting a funded mileage invoice. "
            "Review the receipt split before reapplying it."
        )
    if not reason or not str(reason).strip():
        raise FundedCorrectionError("A correction reason is required.")
    if not actor:
        raise FundedCorrectionError("An actor is required.")
    if active_exposure_cents(original) <= 0:
        raise FundedCorrectionError(
            "This invoice has no confirmed applied payments; use the ordinary correction flow."
        )

    request_id = (request_id or "").strip() or new_request_id()
    existing = m.FundedCorrectionProposal.objects.filter(request_id=request_id).first()
    # One open proposal per original; a retry reuses it (no duplicate successor).
    open_proposal = m.FundedCorrectionProposal.objects.filter(
        original=original, status=m.FUNDED_CORRECTION_OPEN
    ).first()

    if existing is not None or open_proposal is not None:
        # B6: a reused identity or an already-open original may only be returned when
        # the durable facts match. A changed submission (different invoice, mode,
        # reason, due date or corrected snapshot) is a conflicting edit, not a retry,
        # and must go through cancel/review with a new identity.
        normalized_snapshot = None
        if mode == m.FUNDED_CORRECTION_MODE_SAME_NUMBER and proposed_snapshot:
            normalized_snapshot = json.loads(json.dumps(proposed_snapshot))
            recalculate(normalized_snapshot)
        target_due = due_date or original.due_date

        def matches(proposal) -> bool:
            if proposal.original_id != original.pk:
                return False
            if proposal.mode != mode:
                return False
            if proposal.reason != str(reason).strip():
                return False
            if mode == m.FUNDED_CORRECTION_MODE_REPLACEMENT:
                if proposal.replacement_id is None or proposal.replacement.due_date != target_due:
                    return False
            else:
                if (proposal.proposed_snapshot or {}) != (normalized_snapshot or {}):
                    return False
            return True

        if existing is not None:
            if not matches(existing):
                raise FundedCorrectionError(
                    "This operation identity was already used for a different funded "
                    "correction. Review or cancel the existing proposal and start a new one."
                )
            return existing
        if not matches(open_proposal):
            raise FundedCorrectionError(
                "This invoice already has an open funded correction with different "
                "facts. Review or cancel it before opening another."
            )
        return open_proposal

    replacement = None
    if mode == m.FUNDED_CORRECTION_MODE_REPLACEMENT:
        if original.status != m.INVOICE_STATUS_SUBMITTED:
            raise FundedCorrectionError("A funded replacement requires a submitted invoice.")
        if not original.retracted_at:
            raise FundedCorrectionError("Record the external retraction before proposing a funded replacement.")
        # Reuse an existing successor if one already exists (e.g. after a cancel).
        original.refresh_from_db()
        if original.superseded_by_id:
            replacement = original.superseded_by
        else:
            replacement = _build_replacement(original, due_date or original.due_date)
    elif mode == m.FUNDED_CORRECTION_MODE_SAME_NUMBER:
        if original.status != m.INVOICE_STATUS_FINALIZED or original.submission_date is not None:
            raise FundedCorrectionError(
                "A same-number funded correction requires an unsent finalized invoice."
            )
        if original.retracted_at or original.superseded_by_id:
            raise FundedCorrectionError("This invoice is already retracted or replaced.")
        if not proposed_snapshot:
            raise FundedCorrectionError("A corrected invoice snapshot is required for a same-number correction.")
        proposed_snapshot = json.loads(json.dumps(proposed_snapshot))
        recalculate(proposed_snapshot)
        if proposed_snapshot["total_cents"] < 0:
            raise FundedCorrectionError("The corrected total is invalid.")
    else:
        raise FundedCorrectionError("Choose a valid correction mode.")

    return m.FundedCorrectionProposal.objects.create(
        original=original,
        replacement=replacement,
        mode=mode,
        status=m.FUNDED_CORRECTION_OPEN,
        request_id=request_id,
        reason=str(reason).strip(),
        actor=actor,
        funding_signature=funding_signature(original),
        content_signature=content_signature(original),
        proposed_snapshot=proposed_snapshot or {},
    )


@transaction.atomic
def cancel_funded_correction(proposal, reason, *, actor):
    """Cancel an open proposal; current applications stay exactly as they are.

    Cancelling does not erase the durable external retraction or delete the
    replacement draft (it can be abandoned/resumed through the ordinary M2-006
    flow). It only closes the proposal (M3_004_TICKET F4).
    """
    from . import models as m

    if not reason or not str(reason).strip():
        raise FundedCorrectionError("A cancellation reason is required.")
    proposal.refresh_from_db()
    if proposal.status == m.FUNDED_CORRECTION_CANCELLED:
        return proposal
    if proposal.status != m.FUNDED_CORRECTION_OPEN:
        raise FundedCorrectionError("Only an open proposal can be cancelled.")
    proposal.status = m.FUNDED_CORRECTION_CANCELLED
    proposal.cancelled_at = timezone.now()
    proposal.save(update_fields=["status", "cancelled_at", "updated_at"])
    return proposal


# --- Reviewed composition of the freed funds (M4-003 C2b) --------------------
#
# A funded correction frees an exact amount on a specific receipt, but the ledger
# counterpart of that freed amount needs to know what the money *was*: reviewed
# service income, reviewed client reimbursement income, or an unresolved mix. The
# accepted receipt review cannot answer this for a trimmed application (its
# component attribution is only carried when the amount is unchanged) and OPEN
# M4-PAY-001 forbids inferring a split, so the owner states the composition
# explicitly here, per proposal and receipt, before confirmation. These rows are
# proposal-level reviewed inputs, never postings: they are what the confirmation
# posts *from*, and nothing posts without them.


def _reviewed_component(value, *, label):
    """Exact whole cents, zero allowed, negatives/fractional/float rejected."""
    from .payments import whole_cents

    if value is None:
        return 0
    try:
        cents = whole_cents(value, label=label)
    except PaymentServiceError:
        # whole_cents rejects zero and negatives; a reviewed component may be
        # zero, so only the zero case is re-admitted here.
        if isinstance(value, int) and value == 0:
            return 0
        raise FundedCorrectionError(
            f"The {label} must be a whole number of cents."
        ) from None
    return cents


def correction_credit_review(proposal, payment):
    """The owner's stated composition of this receipt's freed funds, if any."""
    from . import models as m

    return m.CorrectionCreditReview.objects.filter(
        proposal=proposal, payment=payment
    ).first()


def expected_freed_cents(proposal, payment):
    """What this correction currently frees on this receipt (read-only preview).

    Derived from the same stable allocation `correction_plan`/`_relocate_applications`
    use, so the review screen states the exact amount a confirmation would free.
    Credit-funded rows return their unplaced portion to their own source credit
    instead of creating a new correction credit, so they free nothing here.
    """
    from . import models as m

    original = proposal.original
    apps = list(
        m.PaymentApplication.objects.filter(
            invoice=original, status=m.APPLICATION_APPLIED,
            payment=payment, payment__status=m.CLIENT_PAYMENT_RECEIVED,
        ).order_by("pk")
    )
    if not apps:
        return 0
    plan = correction_plan(proposal)
    freed = 0
    for row in plan["planned_applications"]:
        if row["payment"].pk == payment.pk and row["funding_kind"] != m.FUNDING_KIND_CREDIT:
            freed += int(row["excess_cents"])
    return freed


@transaction.atomic
def review_correction_credit(
    proposal, payment, *, service_cents, reimbursement_cents=0, actor, reason
):
    """Record the explicit reviewed composition of the funds this correction frees.

    The owner states exactly what the freed money was. These facts are the only
    source the confirmation is allowed to post from: a credit whose stated
    components do not match the amount actually freed stays Needs Review with no
    posting (AGENTS.md rules 4 and 6; OPEN M4-PAY-001). Re-reviewing an open
    proposal replaces the owner's own unconfirmed input; a confirmed proposal's
    reviewed facts are fixed evidence backing an existing posting and cannot be
    edited.
    """
    from . import models as m

    service = _reviewed_component(service_cents, label="reviewed service amount")
    reimbursement = _reviewed_component(reimbursement_cents, label="reviewed reimbursement amount")
    if service + reimbursement <= 0:
        raise FundedCorrectionError(
            "State at least one reviewed component amount for the funds this "
            "correction frees; nothing can be posted from an unstated split."
        )
    if not actor:
        raise FundedCorrectionError("An actor is required.")
    if not reason or not str(reason).strip():
        raise FundedCorrectionError("A review reason is required.")

    proposal.refresh_from_db()
    if proposal.status == m.FUNDED_CORRECTION_CONFIRMED:
        raise FundedCorrectionError(
            "This funded correction is already confirmed, so its credit review is "
            "fixed evidence. Cancel nothing: open a new correction to change the "
            "posting."
        )
    if proposal.status != m.FUNDED_CORRECTION_OPEN:
        raise FundedCorrectionError("Only an open funded correction can be reviewed.")
    if payment.client_id != proposal.original.client_id:
        raise FundedCorrectionError(
            "That receipt belongs to a different client than the invoice being "
            "corrected; its funds cannot be reviewed for this correction."
        )
    if payment.currency != m.CURRENCY_USD:
        raise FundedCorrectionError(
            f"This receipt is in {payment.currency}. v1 posts only USD through the "
            "ledger, so these freed funds stay an operational review item."
        )
    funds = m.PaymentApplication.objects.filter(
        invoice=proposal.original, status=m.APPLICATION_APPLIED,
        payment=payment, payment__status=m.CLIENT_PAYMENT_RECEIVED,
    ).exists()
    if not funds:
        raise FundedCorrectionError(
            "That receipt does not currently fund the invoice being corrected, so "
            "this correction frees nothing on it."
        )

    row, _created = m.CorrectionCreditReview.objects.update_or_create(
        proposal=proposal,
        payment=payment,
        defaults={
            "service_cents": service,
            "reimbursement_cents": reimbursement,
            "actor": actor,
            "reason": str(reason).strip(),
        },
    )
    return row


# --- Application relocation (shared by both modes) ----------------------------


def _relocate_applications(proposal, original, target, corrected_total, *, actor):
    """Reverse old applications and re-apply them to the target up to its total.

    Each payment's contribution is preserved in stable order and its funding
    kind is carried across, so a previously funded credit/advance never becomes
    new cash (F3). Any amount that no longer fits becomes an explicit, audited
    correction-origin credit available on the originating receipt (F2). Reviewed
    component attribution is carried over only where the amount is unchanged.
    """
    from . import models as m

    apps = list(
        m.PaymentApplication.objects.filter(
            invoice=original, status=m.APPLICATION_APPLIED,
            payment__status=m.CLIENT_PAYMENT_RECEIVED,
        ).order_by("pk")
    )
    reason = proposal.reason

    # B4: the target's own already-applied payments consume its capacity. Compute
    # the real capacity before any money moves and refuse to start if the target is
    # already funded beyond its corrected total, so a preview is never approved that
    # would fail partway through the application movement.
    target_applied = target_preexisting_applied_cents(target, apps)
    capacity = int(corrected_total) - target_applied
    if capacity < 0:
        raise FundedCorrectionError(
            f"The corrected invoice (invoice {original_id(target)}) already has "
            f"${target_applied / 100:.2f} applied but only totals "
            f"${int(corrected_total) / 100:.2f}. Cancel this proposal and correct the "
            "replacement's funding before confirming."
        )

    for app in apps:
        reverse_application(app, f"Funded correction of invoice {original_id(original)}: {reason}", actor=actor)

    created = []
    excess_by_payment = {}
    reviewed_candidates = []  # (new_app, source_app) whose amount was carried unchanged
    for app in apps:
        take = min(int(app.amount_cents), capacity)
        if take > 0:
            # B3: a credit-funded application keeps its source-credit identity on
            # the relocated row by naming the exact source credit, so the shared
            # headroom check lets it through while ordinary funds still cannot
            # consume a distinct credit pool.
            item = {
                "invoice": target,
                "amount_cents": take,
                "effective_date": app.effective_date,
                "funding_kind": app.funding_kind,
            }
            if app.correction_credit_id is not None:
                item["source_credit"] = app.correction_credit
            new_apps = apply_payment(
                app.payment,
                [item],
                actor=actor,
            )
            new_app = new_apps[0]
            if (
                app.component_review_status == m.COMPONENT_REVIEWED
                and take == int(app.amount_cents)
            ):
                reviewed_candidates.append((new_app, app))
            created.append(new_app)
            capacity -= take
        excess = int(app.amount_cents) - take
        # Only non-credit funds become a NEW correction-origin credit. A
        # credit-funded application's unplaced portion already returns to its own
        # source credit (reverse_application restored it), so it is not counted a
        # second time as a new credit (B3).
        if excess > 0 and app.correction_credit_id is None:
            excess_by_payment[app.payment_id] = excess_by_payment.get(app.payment_id, 0) + excess

    # R8: reviewed component attribution is only valid when the corrected
    # invoice's component caps still cover the reviewed split across every
    # retained application (M3-004 design3; M3-002 behavior5). The exact original
    # component evidence is always preserved, but a split that no longer fits is
    # marked unresolved for re-review rather than silently kept as reviewed. No
    # guessed splits are introduced.
    service_cap = int(target.service_cents)
    reimburse_cap = int(target.reimbursements_cents)
    total_service = sum(int(a.service_cents or 0) for _, a in reviewed_candidates)
    total_reimburse = sum(int(a.reimbursement_cents or 0) for _, a in reviewed_candidates)
    attribution_valid = total_service <= service_cap and total_reimburse <= reimburse_cap
    for new_app, app in reviewed_candidates:
        new_app.service_cents = app.service_cents
        new_app.reimbursement_cents = app.reimbursement_cents
        new_app.component_note = app.component_note
        if attribution_valid:
            new_app.component_review_status = m.COMPONENT_REVIEWED
        else:
            new_app.component_review_status = m.COMPONENT_UNREVIEWED
            prefix = f"{app.component_note} | " if app.component_note else ""
            new_app.component_note = (
                prefix
                + "Component attribution preserved as evidence but unresolved: the "
                f"corrected invoice caps (service {service_cap}, reimbursement {reimburse_cap}) "
                "no longer cover the reviewed split."
            )
        new_app.save(update_fields=[
            "component_review_status", "service_cents",
            "reimbursement_cents", "component_note",
        ])

    created_credits = []
    for payment_id, amount in excess_by_payment.items():
        payment = m.ClientPayment.objects.get(pk=payment_id)
        m.PaymentCorrection.objects.create(
            payment=payment,
            application=None,
            field="correction.credit",
            previous_value="0",
            new_value=str(amount),
            reason=f"Correction-origin client credit from funded correction of invoice {original_id(original)}.",
            actor=actor,
        )
        # R10: record the freed amount as a distinct correction-origin credit with
        # its own identity and remaining balance, regardless of the receipt's
        # existing classification, so a pre-existing advance remainder and this
        # freed credit stay distinguishable (M3_M4_HANDOFF.md line 20/23).
        credit = m.CorrectionCredit.objects.create(
            payment=payment,
            proposal=proposal,
            amount_cents=amount,
            remaining_cents=amount,
        )
        created_credits.append(credit)
        # Give the receipt an explicit credit purpose only when it has no prior
        # classification, so previously existing available funds of a different
        # reviewed purpose stay separate (F3). The CorrectionCredit above still
        # preserves the correction origin even when a classification already exists.
        if getattr(payment, "classification", None) is None:
            from .funds import classify_funds
            classify_funds(
                payment, m.FUND_PURPOSE_ACCIDENTAL_CREDIT,
                note="Correction-origin client credit.", actor=actor,
            )

    return {
        "created": created,
        "excess_cents": sum(excess_by_payment.values()),
        "credits": created_credits,
    }


def original_id(invoice):
    return invoice.number or invoice.pk


# --- Ledger counterpart of the freed credit (M4-003 C2b) ----------------------


def _mark_credit_needs_review(credit, note, *, actor):
    """Durable operational evidence that a freed credit is not backed yet.

    The credit itself is the record; this correction row states *why* no posting
    was made, so the Needs Review state is auditable rather than inferred from an
    absence (AGENTS.md rule 6).
    """
    from . import models as m

    m.PaymentCorrection.objects.create(
        payment=credit.payment,
        application=None,
        field="correction.credit.ledger",
        previous_value="none",
        new_value="needs_review",
        reason=(
            f"Correction-origin credit not posted: {note}. The credit stays an "
            "operational Needs Review row until its reviewed facts exist "
            "(M4-003 C2b)."
        ),
        actor=actor,
    )


def _chain_reviewed_income(event_key, account_ids, *, using="default"):
    """Net credit each account holds on this event's already-posted chain.

    A correction reduction may only debit income the chain actually credited: the
    backing journal fact, not a guess. Later adjustments already on the chain are
    included, so re-correcting an already-corrected receipt cannot over-debit.
    """
    from . import models as m

    entry_ids = list(
        m.PostingRecord.objects.using(using)
        .filter(event_key=event_key, entry__isnull=False)
        .values_list("entry_id", flat=True)
    )
    headroom = {account_id: 0 for account_id in account_ids}
    if not entry_ids:
        return headroom
    for line in m.JournalLine.objects.using(using).filter(
        entry_id__in=entry_ids, account_id__in=account_ids
    ):
        if line.direction == m.JOURNAL_DIRECTION_CREDIT:
            headroom[line.account_id] += int(line.amount_cents)
        else:
            headroom[line.account_id] -= int(line.amount_cents)
    return headroom


def _post_correction_credits(proposal, credits, *, actor, reason):
    """Post each freed credit's linked adjustment, when reviewed facts back it.

    The posting is a linked adjustment on the receipt's own event chain (a
    correction that replaces the current revision as a link), never a reversal of
    the real receipt and never a new standalone cash event: the money really
    arrived exactly once (M0_POSTING_RULES invariant 1; M0_ACCOUNTING_CONTRACT
    row 35). Posting happens only when all of these hold, inside the same
    transaction as the application movement:

    - the owner stated the exact composition of this receipt's freed funds, and
      those stated cents equal the amount actually freed (no inference, no
      partial split: OPEN M4-PAY-001);
    - the receipt has a posted journal chain to link against;
    - that chain still holds enough reviewed income for each requested debit.

    Anything else leaves the credit an operational Needs Review row with no
    posting. A genuine posting refusal (a formally locked period, a chain that
    changed under this command) is raised unchanged so the whole confirmation
    rolls back: an invoice revision, an application move and an unposted credit
    are never left half-applied.
    """
    from . import ledger_corrections as lc
    from . import ledger_mapping as lm
    from . import models as m

    posted = []
    for credit in credits:
        review = correction_credit_review(proposal, credit.payment)
        if review is None:
            _mark_credit_needs_review(
                credit, "the composition of the freed funds was never reviewed",
                actor=actor,
            )
            continue
        stated = int(review.service_cents) + int(review.reimbursement_cents)
        if stated != int(credit.amount_cents):
            _mark_credit_needs_review(
                credit,
                f"the reviewed components total {stated} but the correction freed "
                f"{int(credit.amount_cents)} on this receipt",
                actor=actor,
            )
            continue
        event_key = lm.derived_receipt_event_key(credit.payment_id)
        target = (
            m.PostingRecord.objects.filter(event_key=event_key, entry__isnull=False)
            .order_by("revision")
            .last()
        )
        if target is None:
            _mark_credit_needs_review(
                credit, "this receipt has no posted journal chain to link the "
                "reduction against (its cash was never posted through the ledger)",
                actor=actor,
            )
            continue
        currency = credit.payment.currency
        lines = lm.correction_reduction_lines(
            service_cents=int(review.service_cents),
            reimbursement_cents=int(review.reimbursement_cents),
            currency=currency,
        )
        debit_ids = [l.account_id for l in lines if l.direction == m.JOURNAL_DIRECTION_DEBIT]
        headroom = _chain_reviewed_income(event_key, debit_ids)
        if any(
            int(l.amount_cents) > headroom.get(l.account_id, 0)
            for l in lines if l.direction == m.JOURNAL_DIRECTION_DEBIT
        ):
            _mark_credit_needs_review(
                credit, "the posted receipt chain does not hold enough reviewed "
                "income to back the stated reduction",
                actor=actor,
            )
            continue
        result = lc.linked_adjustment(
            event_key,
            target_revision=target.revision,
            adjustment_lines=lines,
            actor=actor,
            reason=reason,
            economic_date=timezone.localdate(),
            currency=currency,
            source_refs=[
                lm._ref("m3_receipt", credit.payment_id),
                lm._ref("m4_funded_correction", proposal.pk),
                lm._ref("m4_correction_credit", credit.pk),
            ],
        )
        credit.ledger_entry_id = result.replacement_entry_id
        credit.save(update_fields=["ledger_entry", "updated_at"])
        posted.append(result)
    return posted


# --- Confirm ------------------------------------------------------------------


@transaction.atomic
def confirm_funded_correction(proposal, *, actor, preview_signature=None,
                              user=None, login_reference=None,
                              browser_label=None):
    """Atomically move applications onto the corrected invoice.

    Guarded by a stale-data signature over receipts/applications/fund balances
    and invoice content. A confirmed proposal is idempotent (no duplicate
    applications or excess credit), and a mid-way failure rolls back the whole
    application movement so no funds are half-moved (F4).

    M10-003 B: `actor` is the text this review seam records on the funded
    proposal and on the invoice correction it stages. `user` is the signed-in
    account applying the confirmation, where the caller has one; it is recorded
    on the affected work week's audit receipt *separately* from `actor`, never
    replacing it and never matched to a guessed account. `login_reference` and
    `browser_label` are that sign-in's optional audit context.

    R7b: for a replacement, the confirmation must carry the exact preview
    identity the page rendered (`preview_signature`). It is validated against the
    replacement's current content and the current reviewed credit composition,
    so a stale preview (the target changed or the freed funds were re-reviewed
    after that page was rendered) or a missing identity is rejected with a
    re-review message. This binds a confirmation to the preview the owner
    actually saw; a changed target or a changed reviewed split is never approved
    merely because some other page viewed it. The same-number mode applies the
    same binding once any reviewed credit composition exists.
    """
    from . import models as m

    proposal.refresh_from_db()
    if proposal.status == m.FUNDED_CORRECTION_CONFIRMED:
        target = proposal.replacement if proposal.mode == m.FUNDED_CORRECTION_MODE_REPLACEMENT else proposal.original
        return {
            "proposal": proposal,
            "target": target,
            "corrected_total_cents": invoice_total_cents(target),
            "applied_cents": sum(
                int(a.amount_cents) for a in m.PaymentApplication.objects.filter(
                    invoice=target, status=m.APPLICATION_APPLIED,
                    payment__status=m.CLIENT_PAYMENT_RECEIVED,
                )
            ),
            "excess_cents": int(proposal.excess_cents),
        }
    if proposal.status != m.FUNDED_CORRECTION_OPEN:
        raise FundedCorrectionError("This funded correction is not open.")

    original = proposal.original
    # Revalidate the stored retraction chronology at the confirm seam too
    # (owner remediation 2026-10-11): old evidence that precedes issue/submission
    # must not move funding or reservations, even if a proposal was opened before
    # the guard existed. The original's state is left untouched.
    if proposal.mode == m.FUNDED_CORRECTION_MODE_REPLACEMENT and original.retracted_at is not None:
        from .corrections import _validate_retraction_chronology, CorrectionServiceError
        try:
            _validate_retraction_chronology(original, original.retracted_at)
        except CorrectionServiceError as exc:
            raise FundedCorrectionError(str(exc)) from exc
    if funding_signature(original) != proposal.funding_signature:
        raise StaleCorrectionError(
            "The payments or balances changed since this proposal was opened. "
            "Cancel it and open a new funded correction."
        )
    if content_signature(original) != proposal.content_signature:
        raise StaleCorrectionError(
            "The invoice content changed since this proposal was opened. "
            "Cancel it and open a new funded correction."
        )

    if proposal.mode == m.FUNDED_CORRECTION_MODE_REPLACEMENT:
        target = proposal.replacement
        if target is None:
            raise FundedCorrectionError("This proposal has no linked replacement.")
        target.refresh_from_db()
        if target.status not in (m.INVOICE_STATUS_FINALIZED, m.INVOICE_STATUS_SUBMITTED):
            raise FundedCorrectionError(
                "Finalize the replacement invoice before confirming the funded correction."
            )
        # R7b/B4: the confirmation must match the exact replacement preview the
        # page rendered, bound to this proposal, this target, the target's current
        # issued content+PDF-version identity, and the reviewed funding/content
        # facts. A missing or stale preview identity is rejected so a changed
        # target or re-issued version cannot be approved merely because some other
        # page viewed it.
        current_preview = replacement_preview_signature(proposal)
        if not preview_signature:
            raise StaleCorrectionError(
                "Review the current replacement invoice before confirming this funded correction."
            )
        if preview_signature != current_preview:
            raise StaleCorrectionError(
                "The replacement invoice changed after the preview you submitted. "
                "Review the current version and confirm it again."
            )
        proposal.replacement_signature = current_preview  # record the approved identity for audit/export
        corrected_total = invoice_total_cents(target)
    else:
        # C2b stale-review gate: a same-number confirmation posts its ledger
        # counterpart from the reviewed credit facts, so once any reviewed
        # composition exists the confirmation must carry the exact preview
        # identity that included it. A review recorded or changed after the
        # page rendered is rejected until the owner previews again; a proposal
        # with no reviewed composition keeps the accepted M3 flow (operational
        # Needs Review, no posting).
        if _credit_review_rows(proposal):
            current_preview = same_number_preview_signature(proposal)
            if not preview_signature:
                raise StaleCorrectionError(
                    "Review the current freed-credit composition on the correction "
                    "page before confirming; a confirmation that can post must "
                    "match the reviewed facts the page showed."
                )
            if preview_signature != current_preview:
                raise StaleCorrectionError(
                    "The reviewed credit composition changed after the preview you "
                    "submitted. Review the current facts and confirm them again."
                )
        target = _finalize_same_number(
            proposal, actor=actor, user=user, login_reference=login_reference,
            browser_label=browser_label)
        corrected_total = invoice_total_cents(target)

    result = _relocate_applications(proposal, original, target, corrected_total, actor=actor)

    # C2b: the same confirmation gives each freed credit its ledger counterpart
    # from the owner's reviewed facts, inside this same transaction. A posting
    # failure rolls the application movement back with it, so no invoice
    # revision, application or credit is ever left half-applied. Credits whose
    # freed funds were not reviewed (or whose review does not match what was
    # freed) complete operationally and stay Needs Review with no posting.
    _post_correction_credits(
        proposal, result["credits"], actor=actor,
        reason=f"Funded correction of invoice {original_id(original)}: {proposal.reason}",
    )

    proposal.status = m.FUNDED_CORRECTION_CONFIRMED
    proposal.excess_cents = result["excess_cents"]
    proposal.confirmed_at = timezone.now()
    proposal.save(update_fields=["status", "excess_cents", "confirmed_at", "replacement_signature", "updated_at"])

    applied_cents = sum(int(a.amount_cents) for a in result["created"])
    return {
        "proposal": proposal,
        "target": target,
        "corrected_total_cents": corrected_total,
        "applied_cents": applied_cents,
        "excess_cents": result["excess_cents"],
    }


def _finalize_same_number(proposal, *, actor, user=None, login_reference=None,
                          browser_label=None):
    """Apply the reviewed corrected content through the authorized revision seam.

    R5: instead of mutating `InvoiceRateSegment` rows directly (which left the
    linked current work week and its baseline inconsistent with the invoice), this
    reuses `invoice_revisions` so the change is recorded as a signed
    WorkAdjustment + week reconfirmation + InvoiceSourceChange and re-finalized
    with a new PDF version. It is reached only through the funded review path, so
    the unpaid guard is bypassed for this one authorized seam rather than globally
    (M3_004_TICKET F6; M3_IMPLEMENTATION_HANDOFF source-work integration). The
    number is unchanged and prior PDF versions and the source baseline history are
    preserved.

    M10-003 B: the hour change this makes to a billed week carries the week's own
    revision claim and audit receipt, with `actor` (who staged this funded
    correction) kept separate from `user` (the account applying it).
    """
    from . import models as m
    from .invoice_documents import build_snapshot
    from .invoice_revisions import confirm_funded_revision, invoice_signature, recalculate

    invoice = proposal.original
    proposed = json.loads(json.dumps(proposal.proposed_snapshot))
    recalculate(proposed)
    revision = m.InvoiceRevision.objects.create(
        invoice=invoice,
        base_signature=invoice_signature(invoice),
        before_snapshot=build_snapshot(invoice),
        proposed_snapshot=proposed,
        reason=f"Funded correction: {proposal.reason}",
        actor=actor,
        unsent_confirmed=True,
    )
    return confirm_funded_revision(
        revision, user=user, login_reference=login_reference,
        browser_label=browser_label)


# --- Visibility ---------------------------------------------------------------


def open_funded_corrections():
    from . import models as m
    return (
        m.FundedCorrectionProposal.objects.filter(status=m.FUNDED_CORRECTION_OPEN)
        .select_related("original", "original__client", "replacement")
        .order_by("-created_at")
    )
