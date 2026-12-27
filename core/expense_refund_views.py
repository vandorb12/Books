"""M5-004: the guided vendor refund page (auth-gated: preview, then explicit confirm).

Controlling documents: ``M5_004_TICKET.md`` (a vendor refund is a separate dated
event against one reviewed expense, with the destination and the exact
business/personal cents confirmed before posting; already-refunded cents reduce
the remaining capacity; an affected recoverable stays an explicit review item),
``M0_POSTING_RULES.md`` (purchase refund rows and invariants) and
``M0_ACCOUNTING_CONTRACT.md`` (vendor cash movements are separate from
corrections).

This module adds no posting logic of its own: it is the guided front end for the
accepted M5-004 service in ``core.expense_refunds``, at the same preview/confirm
boundary the accepted M5-002 review page uses.

* GET reads only: the capture, its accepted review, the refunds already recorded
  against it, the cents still unrefunded in total and in each part, and the empty
  form. It never writes anything.
* The preview submit (``action=preview``) validates the typed facts, calls the
  read-only domain plan and shows the exact reversed journal lines, the account
  the money actually landed in, the reconciliations it touches and whether client
  billing needs a separate review. It writes nothing, and it issues the stable
  ``request_id`` the confirmation replays on — generated here, server-side.
* Only the confirm submit (``action=confirm``) reaches the domain command, with
  the same reviewed facts, the signed-in actor, the request id and the digest of
  the preview the owner was shown. The command re-reads every fact fresh inside
  its own write transaction, refuses a stale or changed preview, and posts the
  previewed lines once under the refund's own stable event key.

No browser-supplied value selects an event key, a revision, a journal line or a
ledger account: the accounts come from the accepted mapping, and the refund's
identity comes from its own request id. Money is typed as dollars with at most
two decimals and converted to exact integer cents before it reaches the service.
"""

from datetime import date
from decimal import Decimal
from uuid import uuid4

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from . import expense_refunds as er
from .expense_review_views import _dollars, _exact_cents
from .models import ExpenseCapture, ExpenseReview, FinancialAccount

PREVIEW_ACTION = "preview"
CONFIRM_ACTION = "confirm"

NO_REVIEW_GATE = (
    "This capture has no accepted expense review yet, so there is nothing to "
    "refund against. Review the purchase first; a vendor refund always stands on "
    "the reviewed classification it offsets."
)


class ExpenseRefundForm(forms.Form):
    """The refund facts the owner supplies for one reviewed expense.

    A refund is always against the reviewed purchase as it currently stands, so
    the total it offsets is the recorded amount, never a typed value. A capture
    with no personal part can only be refunded as business money and a capture
    with no business part only as personal money: that split is derived, and a
    typed value that contradicts it is refused instead of quietly ignored. A
    mixed purchase requires both exact parts, and they must add up to the refund
    exactly. The domain re-checks the same totals and the remaining capacity, so
    a one-cent or over-capacity refund cannot reach a preview or a posting.
    """

    destination_account = forms.ModelChoiceField(
        label="Where did the vendor money actually land?",
        queryset=FinancialAccount.objects.none(),
        required=True,
        empty_label="Choose the account that received the refund",
        help_text="The real account the vendor credited: a card charge usually lands "
        "back on the same card, which reduces the card liability. A refund that "
        "crosses between business and personal funds is an owner contribution or "
        "draw decision and is refused here.",
    )
    received_on = forms.DateField(
        label="Date the refund was received",
        widget=forms.DateInput(attrs={"type": "date"}),
        help_text="The economic date the vendor money arrived. A refund never predates "
        "the purchase it offsets.",
    )
    refund_amount = forms.DecimalField(
        label="Refund amount (dollars)",
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.01"),
        required=True,
        help_text="Exactly what the vendor credited, in the purchase's currency.",
    )
    business_amount = forms.DecimalField(
        label="Business part of the refund (dollars)",
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.00"),
        required=False,
        help_text="Leave blank when the purchase has no personal part: the whole "
        "refund is then business money.",
    )
    personal_amount = forms.DecimalField(
        label="Personal part of the refund (dollars)",
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.00"),
        required=False,
        help_text="Leave blank when the purchase has no business part. Personal money "
        "the vendor returns is an owner draw offset, not business income.",
    )
    reason = forms.CharField(
        label="Why is this refund being recorded?",
        widget=forms.Textarea(attrs={"rows": 3}),
        max_length=500,
        help_text="For example: the vendor credited a returned item after a faulty part.",
    )
    evidence = forms.CharField(
        label="Where the refund evidence lives (optional)",
        max_length=500,
        required=False,
        help_text="A vendor credit note number or the statement line that shows it. "
        "The original purchase and its evidence stay untouched.",
    )

    def __init__(self, capture, review, capacity, *args, **kwargs):
        self.capture = capture
        self.review = review
        self.capacity = capacity
        super().__init__(*args, **kwargs)
        self.fields["destination_account"].queryset = FinancialAccount.objects.filter(
            is_active=True, currency=review.currency
        ).order_by("ownership", "name")
        self.fields["received_on"].widget.attrs["max"] = timezone.localdate().isoformat()

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("destination_account") is None or cleaned.get("refund_amount") is None:
            return cleaned

        total_cents = _exact_cents(cleaned["refund_amount"])
        typed_business = cleaned.get("business_amount")
        typed_personal = cleaned.get("personal_amount")
        review = self.review

        if review.personal_cents == 0:
            business_cents, personal_cents = total_cents, 0
            if typed_personal is not None and _exact_cents(typed_personal) != 0:
                self.add_error(
                    "personal_amount",
                    "This purchase has no personal part, so no part of the refund is "
                    "personal money. Leave this blank.",
                )
                return cleaned
        elif review.business_cents == 0:
            business_cents, personal_cents = 0, total_cents
            if typed_business is not None and _exact_cents(typed_business) != 0:
                self.add_error(
                    "business_amount",
                    "This purchase has no business part, so no part of the refund is "
                    "business money. Leave this blank.",
                )
                return cleaned
        else:
            if typed_business is None or typed_personal is None:
                for field, label in (
                    ("business_amount", "business"),
                    ("personal_amount", "personal"),
                ):
                    if cleaned.get(field) is None:
                        self.add_error(
                            field,
                            f"This purchase is mixed use, so the refund needs its "
                            f"{label} amount as well.",
                        )
                return cleaned
            business_cents = _exact_cents(typed_business)
            personal_cents = _exact_cents(typed_personal)
            if business_cents + personal_cents != total_cents:
                self.add_error(
                    None,
                    f"The two parts must add up to the refund exactly: "
                    f"${_dollars(business_cents)} + ${_dollars(personal_cents)} is not "
                    f"${_dollars(total_cents)} {self.review.currency}.",
                )
                return cleaned

        remaining = self.capacity["remaining"]
        if total_cents > remaining[0]:
            self.add_error(
                "refund_amount",
                f"Only ${_dollars(remaining[0])} of this purchase is still unrefunded. "
                f"${_dollars(total_cents)} would refund more than the vendor credited "
                "against it.",
            )
            return cleaned
        if business_cents > remaining[1] or personal_cents > remaining[2]:
            self.add_error(
                None,
                f"Still unrefunded: ${_dollars(remaining[1])} business and "
                f"${_dollars(remaining[2])} personal. This refund asks for "
                f"${_dollars(business_cents)} business and ${_dollars(personal_cents)} "
                "personal, which is more than that part allows.",
            )
            return cleaned

        cleaned["amount_cents"] = total_cents
        cleaned["business_cents"] = business_cents
        cleaned["personal_cents"] = personal_cents
        return cleaned

    def service_kwargs(self):
        """The one set of refund facts every prepare and confirm call uses."""
        return {
            "destination_account_id": self.cleaned_data["destination_account"].pk,
            "received_on": self.cleaned_data["received_on"],
            "amount_cents": self.cleaned_data["amount_cents"],
            "business_cents": self.cleaned_data["business_cents"],
            "personal_cents": self.cleaned_data["personal_cents"],
            "reason": self.cleaned_data["reason"],
            "evidence": self.cleaned_data.get("evidence") or "",
        }


def _preview_context(plan, request_id):
    """Everything the preview cards display, taken from the plan's own recorded
    facts rather than from what the browser posted back."""
    labels = {account.pk: f"{account.code} · {account.label}" for account in plan.accounts}
    return {
        "preview_lines": [
            {
                "label": labels.get(line.account_id, f"ledger account {line.account_id}"),
                "direction": line.direction,
                "amount_cents": line.amount_cents,
                "currency": line.currency,
                "memo": line.memo,
            }
            for line in plan.lines
        ],
        "preview_no_post": not plan.lines,
        "preview_digest": plan.digest,
        "preview_request_id": str(request_id),
        "preview_destination": plan.destination_account,
        "preview_received_on": plan.received_on,
        "preview_amount_cents": plan.amount_cents,
        "preview_business_cents": plan.business_cents,
        "preview_personal_cents": plan.personal_cents,
        "preview_remaining_cents": plan.remaining_cents,
        "preview_billing_review_required": plan.billing_review_required,
        "preview_basis_correction": plan.basis is not plan.review,
        "reconciliation_rows": [
            {
                "account": row.account.name,
                "period_start": row.period_start,
                "period_end": row.period_end,
                "status": row.get_status_display(),
            }
            for row in plan.reconciliations
        ],
    }


def _render(request, capture, review, capacity, form, extra=None):
    context = {
        "capture": capture,
        "review": review,
        "capacity": capacity,
        "refunds": capacity["refunds"] if capacity else [],
        "offer_refund": capacity is not None,
        "form": form,
    }
    if extra:
        context.update(extra)
    return render(request, "core/expense_refund.html", context)


@login_required
def expense_refund(request, pk):
    """One reviewed expense's guided vendor refund: typed facts -> exact read-only
    preview -> explicit confirm. GET reads only and never writes anything."""
    capture = get_object_or_404(
        ExpenseCapture.objects.select_related("linked_purchase"), pk=pk
    )
    capacity = er.refund_capacity(capture.pk)
    if capacity is None:
        messages.error(request, NO_REVIEW_GATE)
        return redirect("expense_capture_detail", pk=capture.pk)
    review = capacity["review"]

    if request.method == "POST":
        return _handle_refund_post(request, capture, review, capacity)

    initial = {"received_on": timezone.localdate()}
    return _render(request, capture, review, capacity, ExpenseRefundForm(
        capture, review, capacity, initial=initial))


def _handle_refund_post(request, capture, review, capacity):
    """Preview or confirm one refund. Only the confirm branch can reach the ledger."""
    action = (request.POST.get("action") or PREVIEW_ACTION).strip().lower()
    form = ExpenseRefundForm(capture, review, capacity, request.POST)

    if action == CONFIRM_ACTION:
        digest = (request.POST.get("preview_digest") or "").strip()
        request_id = (request.POST.get("request_id") or "").strip()
        if not form.is_valid():
            messages.error(
                request,
                "The confirmation was refused before anything was recorded. Fix the "
                "details, preview the exact effect again, and confirm that preview.",
            )
            return _render(request, capture, review, capacity, form)
        if not digest or not request_id:
            messages.error(
                request,
                "No preview was attached to this confirmation, so nothing was "
                "recorded. Preview the exact effect first, then confirm it.",
            )
            return _render(request, capture, review, capacity, form)
        try:
            recorded = er.confirm_expense_refund(
                capture.pk,
                request_id=request_id,
                actor=request.user.get_username(),
                expected_digest=digest,
                **form.service_kwargs(),
            )
        except er.ExpenseRefundError as exc:
            # The command refused inside its own write transaction: no posting and no
            # refund row exist. The typed values stay on the page, so a fresh preview
            # is one submit away.
            messages.error(
                request,
                f"{exc} Nothing was recorded — your entries are still here, so preview "
                "again and confirm the new preview.",
            )
            return _render(request, capture, review, capacity, form)

        entry_id = recorded.posting_record.entry_id
        amount = f"${_dollars(recorded.amount_cents)} {recorded.currency}"
        if recorded.posting_record.status == "no_post":
            messages.success(
                request,
                f"Vendor refund recorded once: {amount} on {recorded.received_on}. This "
                "personal purchase creates no business journal lines, so it stands as "
                "the explicit no-post decision.",
            )
        else:
            messages.success(
                request,
                f"Vendor refund recorded once: {amount} on {recorded.received_on}, "
                f"credited to {recorded.destination_account.name}. Journal entry "
                f"{entry_id}, event {recorded.posting_record.event_key}.",
            )
        if recorded.billing_review_required:
            messages.warning(
                request,
                "This refund touches client billing that already exists. The refund is "
                "recorded; the affected recoverable stays an explicit review item and "
                "issued invoices, their PDFs and receivables history were not changed.",
            )
        return redirect("expense_refund", pk=capture.pk)

    # Preview (the default, and any unrecognised action): read-only, writes nothing.
    if not form.is_valid():
        return _render(request, capture, review, capacity, form)
    request_id = uuid4()
    try:
        plan = er.prepare_expense_refund(
            capture.pk, request_id=request_id, **form.service_kwargs()
        )
    except er.ExpenseRefundError as exc:
        form.add_error(None, f"{exc} Nothing was recorded.")
        return _render(request, capture, review, capacity, form)
    return _render(
        request, capture, review, capacity, form, extra=_preview_context(plan, request_id)
    )
