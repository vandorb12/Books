"""M3-003 guided views for available client funds and refunds (auth-gated)."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import ledger_corrections as corrections
from . import posting
from .funds import (
    FundsServiceError,
    cancel_refund_intent,
    classify_funds,
    confirm_refund,
    create_refund_intent,
    reverse_refund,
)
from .funds_forms import FundClassificationForm, RefundConfirmForm, RefundIntentForm
from .models import (
    REFUND_INTENT_PROPOSED,
    ClientPayment,
    Refund,
    RefundIntent,
)
from .payment_views import refusal_message
from .payments import dollars_to_cents, new_request_id
from .receivables import available_client_funds

# C2a: confirming a refund posts through the ledger boundary and reversing one posts
# the linked reversal, so either can be refused there. The operational transition
# rolls back with it, and the guided route states the refusal rather than letting a
# posting/correction error reach the caller as an unhandled error page. MappingError
# and MappingConflict are PostingError subclasses.
REFUND_REFUSAL = (FundsServiceError, posting.PostingError, corrections.LedgerCorrectionError)


@login_required
def funds_list(request):
    clients = available_client_funds()
    # R4: give each receipt's refund form a stable operation identity so a
    # replayed POST is idempotent while a fresh page load starts a new operation.
    for group in clients:
        for row in group["payments"]:
            row["refund_request_id"] = new_request_id()
            # Consume the per-credit values already computed once in
            # payment_funds_summary (from the prefetched correction_credits): the
            # view no longer recomputes the receipt total or each credit. The
            # per-credit remaining stays exact and separate from the receipt's own
            # remainder. `credits` and `other_available_cents` are already prepared.
            row["credit_cents"] = row["correction_credit_cents"]
    pending_intents = (
        RefundIntent.objects.select_related("client", "payment")
        .filter(status=REFUND_INTENT_PROPOSED)
        .order_by("-created_at")
    )
    return render(
        request,
        "core/funds_list.html",
        {"clients": clients, "pending_intents": pending_intents},
    )


@login_required
@require_POST
def funds_classify(request, pk):
    payment = get_object_or_404(ClientPayment, pk=pk)
    form = FundClassificationForm(request.POST)
    if form.is_valid():
        data = form.cleaned_data
        try:
            classify_funds(
                payment,
                data["purpose"],
                reviewed_on=data["reviewed_on"],
                note=data["note"],
                actor=request.user.username,
            )
            messages.success(request, "Fund purpose recorded. Provenance is preserved on the receipt.")
        except FundsServiceError as exc:
            messages.error(request, str(exc))
    else:
        messages.error(request, "Choose a valid business purpose.")
    return redirect("funds_list")


@login_required
@require_POST
def refund_create(request, pk):
    payment = get_object_or_404(ClientPayment, pk=pk)
    form = RefundIntentForm(payment, request.POST)
    if form.is_valid():
        data = form.cleaned_data
        try:
            cents = dollars_to_cents(data["amount"])
            intent = create_refund_intent(
                payment.client,
                payment,
                cents,
                request_id=data.get("request_id"),
                intended_source_account=data["intended_source_account"],
                correction_credit=form.correction_credit,
                # C2a: the reviewed-credit provenance is only ever what the owner
                # chose on this form — never inferred from the amount.
                source_receipt_credit=form.receipt_credit,
                note=data["note"],
                actor=request.user.username,
            )
            messages.success(
                request,
                f"Refund of ${cents / 100:.2f} proposed. Funds are reserved but no money has moved yet.",
            )
            return redirect("refund_detail", pk=intent.pk)
        except FundsServiceError as exc:
            messages.error(request, str(exc))
    else:
        # C2a: a refused refund has a specific reason (the source pool's own
        # limit), so the screen states it instead of a generic amount complaint.
        reasons = form.errors.get("__all__") or []
        if reasons:
            for error in reasons:
                messages.error(request, str(error))
        else:
            messages.error(request, "Enter a valid refund amount.")
    return redirect("funds_list")


@login_required
def refund_detail(request, pk):
    intent = get_object_or_404(
        RefundIntent.objects.select_related("client", "payment", "intended_source_account"),
        pk=pk,
    )
    refund = intent.refunds.select_related("source_account").first()
    return render(
        request,
        "core/refund_detail.html",
        {
            "intent": intent,
            "refund": refund,
            "confirm_form": RefundConfirmForm(initial={"request_id": new_request_id()}),
            "today": timezone.localdate(),
        },
    )


@login_required
@require_POST
def refund_confirm(request, pk):
    intent = get_object_or_404(RefundIntent, pk=pk)
    form = RefundConfirmForm(request.POST)
    if form.is_valid():
        data = form.cleaned_data
        try:
            confirm_refund(
                intent,
                data["source_account"],
                data["disbursed_on"],
                request_id=data.get("request_id"),
                evidence_reference=data["evidence_reference"],
                evidence_note=data["evidence_note"],
                actor=request.user.username,
            )
            messages.success(request, "Refund confirmed. The reserved funds were consumed exactly once.")
        except REFUND_REFUSAL as exc:
            messages.error(request, refusal_message(exc))
    else:
        messages.error(request, "Provide the actual paying account and disbursement date.")
    return redirect("refund_detail", pk=intent.pk)


@login_required
@require_POST
def refund_cancel(request, pk):
    intent = get_object_or_404(RefundIntent, pk=pk)
    reason = (request.POST.get("reason") or "").strip()
    try:
        cancel_refund_intent(intent, reason, actor=request.user.username)
        messages.success(request, "Refund proposal cancelled. Reserved funds are available again.")
    except FundsServiceError as exc:
        messages.error(request, str(exc))
    return redirect("refund_detail", pk=intent.pk)


@login_required
@require_POST
def refund_reverse(request, pk):
    refund = get_object_or_404(Refund, pk=pk)
    reason = (request.POST.get("reason") or "").strip()
    try:
        reverse_refund(refund, reason, actor=request.user.username)
        messages.success(request, "Refund reversed. History is preserved and funds are released.")
    except REFUND_REFUSAL as exc:
        messages.error(request, refusal_message(exc))
    return redirect("refund_detail", pk=refund.intent_id or refund.pk)
