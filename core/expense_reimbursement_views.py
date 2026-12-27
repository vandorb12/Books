"""M5-003 guided wiring: add a confirmed business expense to client billing."""

from django import forms
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render

from .expense_reimbursements import (
    ExpenseReimbursementError,
    link_expense_to_purchase,
)
from .models import Client, Engagement, ExpenseCapture, ExpenseReview
from .purchases import review_billing_blocker, review_billing_blocker_reason


class ExpenseReimbursementForm(forms.Form):
    """Choose the client (and optional engagement) to bill a confirmed expense to."""

    client = forms.ModelChoiceField(
        queryset=Client.objects.filter(is_active=True),
        label="Client",
        empty_label="Choose a client",
    )
    engagement = forms.ModelChoiceField(
        queryset=Engagement.objects.filter(is_active=True),
        label="Engagement (optional)",
        required=False,
        empty_label="No engagement",
    )


def _get_review(capture):
    return ExpenseReview.objects.filter(capture=capture).first()


def _review_block(capture, review):
    """The reimbursement refusal this capture currently earns, or ``None``.

    ``{"kind": "no_review"}`` when nothing has been confirmed yet; otherwise the
    blocker the service and the billing guard both read from the recorded rows:
    the expense's current recorded basis (the confirmed review, or its latest
    auditable correction) must stand as one wholly business charge for the whole
    capture amount, with no recorded vendor refund and an unambiguous posting
    chain. Mirroring the original reviewed row here instead would offer the form
    for an expense the service then refuses, or hide it for one a correction has
    since made reimbursable. Read-only: deciding whether to show the form changes
    nothing.
    """
    if review is None:
        return {"kind": "no_review"}
    return review_billing_blocker(capture, review, capture.amount_cents)


def _needs_review_reason(blocked) -> str:
    """Plain language for why the form is not offered, naming the recorded facts.

    Same kinds and same figures the service raises with, so the owner reads the
    reason before submitting rather than after. The expense capture page words the
    three recorded-fact kinds through the same
    ``core.purchases.review_billing_blocker_reason``, so the two pages cannot
    describe one decision differently.
    """
    if blocked["kind"] == "no_review":
        return (
            "This expense has no confirmed review yet, so nothing recorded here says what "
            "part of it was a business cost. Confirm the review first."
        )
    return review_billing_blocker_reason(blocked)


def _render(request, capture, review, form=None, linked=None, blocked=None):
    return render(
        request,
        "core/expense_reimbursement.html",
        {
            "capture": capture,
            "review": review,
            "form": form,
            "linked_purchase": linked,
            "needs_review": blocked is not None,
            "needs_review_reason": _needs_review_reason(blocked) if blocked else "",
        },
    )


@login_required
def expense_reimbursement(request, pk):
    capture = get_object_or_404(ExpenseCapture, pk=pk)
    review = _get_review(capture)
    linked = capture.linked_purchase
    blocked = _review_block(capture, review)

    if request.method == "POST":
        if not request.POST.get("link_expense"):
            if linked is not None:
                return redirect("purchase_detail", pk=linked.pk)
            if blocked is not None:
                return _render(request, capture, review, blocked=blocked)
            return _render(request, capture, review, form=ExpenseReimbursementForm())
        form = ExpenseReimbursementForm(request.POST)
        if form.is_valid():
            engagement = form.cleaned_data["engagement"]
            try:
                purchase = link_expense_to_purchase(
                    capture.pk,
                    client_id=form.cleaned_data["client"].pk,
                    engagement_id=engagement.pk if engagement else None,
                )
            except ExpenseReimbursementError as exc:
                # Service enforces replay/conflict rules; show the plain-language reason.
                form.add_error(None, str(exc))
            else:
                return redirect("purchase_detail", pk=purchase.pk)
        return _render(request, capture, review, form=form, linked=linked)

    if linked is not None:
        return redirect("purchase_detail", pk=linked.pk)

    if blocked is not None:
        return _render(request, capture, review, blocked=blocked)

    return _render(request, capture, review, form=ExpenseReimbursementForm())
