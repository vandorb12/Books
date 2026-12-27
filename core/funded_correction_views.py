"""M3-004 guided views for funded invoice corrections (auth-gated).

Visibility is a first-class requirement (M3_004_TICKET behavior 1): the owner
sees every funding source before proposing, previews the corrected totals, and
confirms or cancels an explicitly reviewable proposal. The heavy accounting
happens in `core.funded_corrections`; these views only orchestrate it.
"""

import datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import funded_corrections
from .corrections import CorrectionServiceError, record_retraction
from .finalize import FinalizeServiceError
from .ledger_corrections import LedgerCorrectionError
from .payments import new_request_id
from .funded_correction_forms import (
    CorrectionCreditReviewForm,
    FundedCorrectionProposeForm,
    RetractionForm,
    SameNumberHoursForm,
)
from .invoice_documents import build_snapshot
from .models import (
    FUNDED_CORRECTION_CONFIRMED,
    FUNDED_CORRECTION_MODE_REPLACEMENT,
    FUNDED_CORRECTION_MODE_SAME_NUMBER,
    FUNDED_CORRECTION_OPEN,
    FUNDING_KIND_CREDIT,
    Invoice,
    FundedCorrectionProposal,
)


def _form_errors(form):
    """One readable line for every field and non-field error a bound form found."""
    parts = []
    for field, errors in form.errors.items():
        prefix = "" if field == "__all__" else f"{form[field].label}: "
        parts.extend(f"{prefix}{e}" for e in errors)
    return " ".join(parts) or "The form was not valid."


def _render_review(request, invoice, propose_form=None, hours_form=None, snapshot=None,
                   segment_ids=None, retract_form=None):
    """Re-render the guided review screen with the owner's typed input retained."""
    try:
        preview = funded_corrections.preview_funded_correction(invoice)
    except funded_corrections.FundedCorrectionError as exc:
        messages.error(request, str(exc))
        return redirect("invoice_detail", pk=invoice.pk)
    if snapshot is None:
        snapshot = build_snapshot(invoice)
    if segment_ids is None:
        segment_ids = [s["id"] for line in snapshot["service_lines"] for s in line["segments"]]
    if hours_form is None:
        initial = {f"hours_{s['id']}": s["hours"] for line in snapshot["service_lines"] for s in line["segments"]}
        hours_form = SameNumberHoursForm(initial=initial, segment_ids=segment_ids)
    if propose_form is None:
        propose_form = FundedCorrectionProposeForm(initial={"request_id": new_request_id()})
    if retract_form is None:
        retract_form = RetractionForm(initial={"retracted_on": f"{timezone.localdate().isoformat()}T12:00"})
    return render(
        request,
        "core/funded_correction_review.html",
        {
            "invoice": invoice,
            "preview": preview,
            "snapshot": snapshot,
            "segment_ids": segment_ids,
            "propose_form": propose_form,
            "retract_form": retract_form,
            "hours_form": hours_form,
        },
    )


@login_required
@require_POST
def funded_correction_propose(request, pk):
    """Open a funded-correction proposal for one funded invoice."""
    invoice = get_object_or_404(Invoice, pk=pk)
    propose_form = FundedCorrectionProposeForm(request.POST)
    snapshot = build_snapshot(invoice)
    segment_ids = [s["id"] for line in snapshot["service_lines"] for s in line["segments"]]

    if not propose_form.is_valid():
        return _render_review(request, invoice, propose_form, None, snapshot, segment_ids)

    mode = propose_form.cleaned_data["mode"]
    hours_form = None
    try:
        proposed_snapshot = None
        if mode == FUNDED_CORRECTION_MODE_SAME_NUMBER:
            hours_form = SameNumberHoursForm(
                request.POST, segment_ids=[s["id"] for line in snapshot["service_lines"] for s in line["segments"]]
            )
            if not hours_form.is_valid():
                # Bounds/precision errors are shown on the guided screen with the
                # owner's typed hours retained, not raised as an unhandled error.
                return _render_review(request, invoice, propose_form, hours_form, snapshot, segment_ids)
            for line in snapshot["service_lines"]:
                for seg in line["segments"]:
                    value = hours_form.cleaned_data[f"hours_{seg['id']}"]
                    seg["hours"] = str(value)
            proposed_snapshot = snapshot

        proposal = funded_corrections.propose_funded_correction(
            invoice,
            mode=mode,
            reason=propose_form.cleaned_data["reason"],
            actor=request.user.username,
            due_date=propose_form.cleaned_data.get("due_date"),
            proposed_snapshot=proposed_snapshot,
            request_id=propose_form.cleaned_data.get("request_id"),
        )
        messages.success(request, "Funded correction proposed. Review it before confirming.")
        return redirect("funded_correction_detail", pk=proposal.pk)
    except (funded_corrections.FundedCorrectionError, funded_corrections.StaleCorrectionError, CorrectionServiceError) as exc:
        # Expected domain/revision/finalization failures are surfaced on the guided
        # screen with typed input retained; arbitrary programming errors are not
        # masked here (the service rolls back its own transaction).
        propose_form.add_error(None, str(exc))
        return _render_review(request, invoice, propose_form, hours_form, snapshot, segment_ids)


@login_required
@require_POST
def funded_correction_retract(request, pk):
    """Record the external retraction a funded replacement requires."""
    invoice = get_object_or_404(Invoice, pk=pk)
    form = RetractionForm(request.POST)
    if not form.is_valid():
        # O2: re-render the guided screen with the BOUND retraction form so the
        # owner's typed date/reference and the field error are preserved.
        return _render_review(request, invoice, retract_form=form)
    data = form.cleaned_data
    # The funded retraction now captures the same explicit Pacific date/time
    # evidence as the ordinary flow (owner remediation 2026-10-11); Django has
    # already produced an aware instant in the configured zone, so we no longer
    # invent midnight from a bare date.
    aware = data["retracted_on"]
    try:
        record_retraction(invoice, aware, data["reference"])
    except CorrectionServiceError as exc:
        # O2: when nothing is recorded yet, the guided screen still shows the
        # retraction form, so re-render it BOUND (typed input + the useful error).
        # When a retraction is already recorded, that form is hidden and there is
        # no typed input to preserve, so report the idempotent outcome as a plain
        # message on the guided screen (no HTTP 500).
        if invoice.retracted_at is None:
            form.add_error(None, str(exc))
            return _render_review(request, invoice, retract_form=form)
        messages.error(request, str(exc))
        return redirect("funded_correction_review", pk=invoice.pk)
    messages.success(request, "External retraction recorded. You can now propose a replacement.")
    return redirect("funded_correction_review", pk=invoice.pk)


@login_required
@require_POST
def funded_correction_confirm(request, pk):
    """Atomically move the real applications onto the corrected invoice."""
    proposal = get_object_or_404(FundedCorrectionProposal, pk=pk)
    try:
        from .week_identity import week_login_context
        result = funded_corrections.confirm_funded_correction(
            proposal,
            actor=request.user.username,
            preview_signature=(request.POST.get("preview_signature") or "").strip() or None,
            user=request.user, **week_login_context(request),
        )
        messages.success(
            request,
            "Funded correction confirmed. Applications were moved atomically"
            + (f"; ${result['excess_cents'] / 100:.2f} became a client credit."
               if result["excess_cents"] else "."),
        )
    except funded_corrections.StaleCorrectionError as exc:
        messages.error(request, str(exc))
    except funded_corrections.FundedCorrectionError as exc:
        messages.error(request, str(exc))
    except FinalizeServiceError as exc:
        # C5: an expected PDF render/storage failure rolls the whole confirmation
        # back (the service is atomic); show guided recovery instead of a raw 500.
        messages.error(
            request,
            "The corrected invoice could not be produced right now. No payments "
            "were moved and the proposal is still open. Fix the rendering/storage "
            "issue and confirm again — the same proposal can be retried.",
        )
    except LedgerCorrectionError as exc:
        # C2b: the ledger counterpart of the freed credit is posted inside this
        # same transaction, so a posting refusal (a formally locked period, a
        # posting chain that changed under this command) rolls the application
        # movement back too. Report it as guided recovery, never as a half-applied
        # correction.
        messages.error(
            request,
            f"The corrected invoice could not be posted to the ledger: {exc} No "
            "payments were moved and the proposal is still open, so nothing is "
            "half-applied. Resolve the ledger condition and confirm again.",
        )
    return redirect("funded_correction_detail", pk=proposal.pk)


@login_required
@require_POST
def funded_correction_cancel(request, pk):
    proposal = get_object_or_404(FundedCorrectionProposal, pk=pk)
    reason = (request.POST.get("reason") or "").strip()
    try:
        funded_corrections.cancel_funded_correction(proposal, reason, actor=request.user.username)
        messages.success(request, "Funded correction cancelled. Current payments are unchanged.")
    except funded_corrections.FundedCorrectionError as exc:
        messages.error(request, str(exc))
    return redirect("funded_correction_detail", pk=proposal.pk)


@login_required
@require_POST
def funded_correction_review_credit(request, pk):
    """State what the funds this correction frees on one receipt actually were.

    M4-003 C2b reviewed input: nothing posts from an unstated or mismatched split
    (AGENTS.md rules 4 and 6; OPEN M4-PAY-001). This records the owner's facts on
    the open proposal; the confirmation is what posts, and only from these facts.
    """
    from .models import ClientPayment

    proposal = get_object_or_404(FundedCorrectionProposal, pk=pk)
    form = CorrectionCreditReviewForm(request.POST)
    if not form.is_valid():
        messages.error(request, _form_errors(form))
        return redirect("funded_correction_detail", pk=proposal.pk)
    payment = get_object_or_404(ClientPayment, pk=form.cleaned_data["payment_id"])
    try:
        funded_corrections.review_correction_credit(
            proposal,
            payment,
            service_cents=form.cleaned_data["service_cents"],
            reimbursement_cents=form.cleaned_data["reimbursement_cents"],
            actor=request.user.username,
            reason=form.cleaned_data["reason"],
        )
    except (funded_corrections.FundedCorrectionError, funded_corrections.StaleCorrectionError) as exc:
        messages.error(request, str(exc))
        return redirect("funded_correction_detail", pk=proposal.pk)
    freed = funded_corrections.expected_freed_cents(proposal, payment)
    messages.success(
        request,
        f"Reviewed funds recorded for receipt #{payment.pk}. This correction frees "
        f"${freed / 100:.2f} on it; confirming posts that credit only when the "
        f"reviewed amounts match exactly.",
    )
    return redirect("funded_correction_detail", pk=proposal.pk)


@login_required
def funded_correction_list(request):
    proposals = funded_corrections.open_funded_corrections()
    return render(
        request,
        "core/funded_correction_list.html",
        {"proposals": proposals, "today": timezone.localdate()},
    )


@login_required
def funded_correction_review(request, pk):
    """Show every funding source and totals before any proposal is made."""
    invoice = get_object_or_404(Invoice, pk=pk)
    try:
        preview = funded_corrections.preview_funded_correction(invoice)
    except funded_corrections.FundedCorrectionError as exc:
        messages.error(request, str(exc))
        return redirect("invoice_detail", pk=invoice.pk)

    snapshot = build_snapshot(invoice)
    segment_ids = [s["id"] for line in snapshot["service_lines"] for s in line["segments"]]
    initial = {f"hours_{s['id']}": s["hours"] for line in snapshot["service_lines"] for s in line["segments"]}
    return render(
        request,
        "core/funded_correction_review.html",
        {
            "invoice": invoice,
            "preview": preview,
            "snapshot": snapshot,
            "segment_ids": segment_ids,
            "propose_form": FundedCorrectionProposeForm(initial={"request_id": new_request_id()}),
            "retract_form": RetractionForm(initial={"retracted_on": f"{timezone.localdate().isoformat()}T12:00"}),
            "hours_form": SameNumberHoursForm(initial=initial, segment_ids=segment_ids),
        },
    )


@login_required
def funded_correction_detail(request, pk):
    proposal = get_object_or_404(
        FundedCorrectionProposal.objects.select_related("original", "original__client", "replacement"),
        pk=pk,
    )
    preview = None
    try:
        preview = funded_corrections.preview_funded_correction(proposal.original)
    except funded_corrections.FundedCorrectionError:
        preview = None
    target = proposal.replacement if proposal.mode == FUNDED_CORRECTION_MODE_REPLACEMENT else proposal.original
    target_ready = target is not None and target.status in ("finalized", "submitted")
    # R7b: the GET is read-only. The page embeds the current preview identity so
    # the confirm POST is bound to exactly what this page rendered, including the
    # reviewed freed-credit composition (C2b); viewing never writes the proposal
    # or any economic record.
    preview_signature = funded_corrections.correction_preview_signature(proposal)
    plan = funded_corrections.correction_plan(proposal)
    # C2b: the owner states what each receipt's freed funds were *before*
    # confirming, because nothing posts without those explicit facts. After
    # confirming, the same rows show whether each freed credit got its ledger
    # counterpart or is still an operational Needs Review row.
    credit_rows = []
    if proposal.status == FUNDED_CORRECTION_OPEN and plan["proposed_total_cents"] is not None:
        for row in plan["planned_applications"]:
            if row["funding_kind"] == FUNDING_KIND_CREDIT or int(row["excess_cents"]) <= 0:
                continue
            payment = row["payment"]
            if any(r["payment"].pk == payment.pk for r in credit_rows):
                continue
            freed = funded_corrections.expected_freed_cents(proposal, payment)
            review = funded_corrections.correction_credit_review(proposal, payment)
            credit_rows.append({
                "payment": payment,
                "freed_cents": freed,
                "review": review,
                "matches": review is not None
                and int(review.service_cents) + int(review.reimbursement_cents) == freed,
                "form": CorrectionCreditReviewForm(
                    initial={"payment_id": payment.pk}
                ),
            })
    elif proposal.status == FUNDED_CORRECTION_CONFIRMED:
        for credit in proposal.correction_credits.select_related("payment", "ledger_entry"):
            review = funded_corrections.correction_credit_review(proposal, credit.payment)
            credit_rows.append({
                "payment": credit.payment,
                "freed_cents": credit.amount_cents,
                "review": review,
                "matches": review is not None
                and int(review.service_cents) + int(review.reimbursement_cents)
                == int(credit.amount_cents),
                "credit": credit,
            })
    return render(
        request,
        "core/funded_correction_detail.html",
        {
            "proposal": proposal,
            "preview": preview,
            "target": target,
            "target_ready": target_ready,
            "plan": plan,
            "preview_signature": preview_signature or "",
            "credit_rows": credit_rows,
        },
    )
