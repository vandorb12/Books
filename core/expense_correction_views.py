"""M5-004: the guided expense correction page (auth-gated: preview, then explicit confirm).

Controlling documents: ``M5_004_TICKET.md`` (a wrong split or category is corrected
through an auditable linked reversal and replacement that keeps the original, and
the total never changes), ``M0_POSTING_RULES.md`` ("Corrections" and the immutable
source rule) and ``M0_INVOICE_CONTRACT.md`` plus ``M2_003_TICKET.md`` (already-issued
client billing is authoritative and is never silently adjusted).

This module adds no posting logic of its own: it is the guided front end for the
accepted M5-004 service in ``core.expense_corrections``, at the same preview/confirm
boundary the accepted M5-002 review page uses.

* GET reads only: the capture, the decision it currently stands on (the review
  itself or its latest auditable correction), the refunds already recorded against
  it, and the empty form. It never writes anything.
* The preview submit (``action=preview``) validates the typed facts, calls the
  read-only domain plan and shows the exact linked reversal and replacement journal
  lines, the strategy the correction boundary will take, the periods it touches and
  whether the purchase is already billed to a client. It writes nothing, and it
  issues the stable ``request_id`` the confirmation replays on — generated here,
  server-side.
* Only the confirm submit (``action=confirm``) reaches the domain command, with the
  same reviewed facts, the signed-in actor, the request id and the digest of the
  preview the owner was shown. The command re-reads every fact fresh inside its own
  write transaction, refuses a stale or changed preview, and runs the correction
  once.

No browser-supplied value selects an event key, a revision, a journal line or a
ledger account: the original event identity and the target revision come from the
recorded books, and the correction's own identity comes from its request id. Money
is typed as dollars with at most two decimals and converted to exact integer cents.
"""

from decimal import Decimal
from uuid import uuid4

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from . import expense_corrections as ec
from . import expense_refunds as er
from .expense_review_views import _dollars, _exact_cents
from .models import (
    LEDGER_CATEGORY_EXPENSE,
    LEDGER_ROLE_EXPENSE,
    ExpenseCapture,
    FinancialAccount,
    LedgerAccount,
)

PREVIEW_ACTION = "preview"
CONFIRM_ACTION = "confirm"

NO_REVIEW_GATE = (
    "This capture has no accepted expense review yet, so there is no decision to "
    "correct. Review the purchase first; a correction changes a decision the books "
    "already made."
)


class ExpenseCorrectionForm(forms.Form):
    """The corrected facts the owner proposes for one reviewed expense.

    The total is never typed: a correction changes the split, the category or the
    funding account, and the recorded total of the expense it corrects is what the
    two parts must add up to exactly. A capture with no personal part can only be
    corrected to wholly business use, and a capture with no business part only to
    wholly personal use: that boundary is derived from the recorded classification,
    and a typed value that contradicts it is refused instead of quietly ignored.
    """

    classification = forms.ChoiceField(
        label="What is this purchase, correctly?",
        choices=[("", "Choose the correct use"), ("business", "Business"),
                 ("personal", "Personal"), ("mixed", "Mixed business and personal")],
    )
    funding_account = forms.ModelChoiceField(
        label="Which account actually paid for it?",
        queryset=None,
        required=True,
        empty_label="Choose the account that paid",
        help_text="The account that actually paid, not the one that was assumed. A "
        "business purchase paid from a personal account settles against Owner "
        "Contribution; personal use of business funds posts as an Owner Draw.",
    )
    expense_ledger = forms.ModelChoiceField(
        label="Expense category",
        queryset=LedgerAccount.objects.none(),
        required=False,
        empty_label="No category — no business part",
        help_text="Required when the corrected business part is more than zero.",
    )
    business_amount = forms.DecimalField(
        label="Corrected business part (dollars)",
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.00"),
        required=True,
    )
    personal_amount = forms.DecimalField(
        label="Corrected personal part (dollars)",
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.00"),
        required=True,
    )
    effective_date = forms.DateField(
        label="Date the corrected decision takes effect",
        widget=forms.DateInput(attrs={"type": "date"}),
        help_text="The linked reversal and the replacement are dated this day. It "
        "cannot be earlier than the entry it reverses.",
    )
    reason = forms.CharField(
        label="What was wrong, and what is correct?",
        widget=forms.Textarea(attrs={"rows": 3}),
        max_length=500,
        help_text="For example: the split was 100/0 but the vendor invoice shows 60 "
        "business and 40 personal.",
    )

    def __init__(self, capture, basis, *args, **kwargs):
        self.capture = capture
        self.basis = basis
        super().__init__(*args, **kwargs)
        # Same offering rule the accepted review page uses: only accounts that could
        # actually fund this capture, in the capture's currency. The domain re-validates.
        self.fields["funding_account"].queryset = FinancialAccount.objects.filter(
            is_active=True, currency=capture.currency
        ).order_by("ownership", "name")
        self.fields["expense_ledger"].queryset = LedgerAccount.objects.filter(
            category=LEDGER_CATEGORY_EXPENSE,
            role=LEDGER_ROLE_EXPENSE,
            is_active=True,
            posting_allowed=True,
            currency=capture.currency,
        ).order_by("code")
        self.fields["effective_date"].widget.attrs["max"] = timezone.localdate().isoformat()

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("classification") is None or cleaned.get("business_amount") is None:
            return cleaned

        business_cents = _exact_cents(cleaned["business_amount"])
        personal_cents = _exact_cents(cleaned["personal_amount"])
        total_cents = self.capture.amount_cents

        if business_cents + personal_cents != total_cents:
            self.add_error(
                None,
                f"A correction never changes the total: this expense is recorded as "
                f"${_dollars(total_cents)} {self.capture.currency}, and "
                f"${_dollars(business_cents)} + ${_dollars(personal_cents)} is not that "
                "amount.",
            )
            return cleaned

        classification = cleaned["classification"]
        if classification == "business" and personal_cents != 0:
            self.add_error("personal_amount", "A wholly business correction has no personal part.")
            return cleaned
        if classification == "personal" and business_cents != 0:
            self.add_error("business_amount", "A wholly personal correction has no business part.")
            return cleaned
        if classification == "mixed" and (business_cents == 0 or personal_cents == 0):
            self.add_error(
                None,
                "A mixed correction needs both parts above zero. Choose business or "
                "personal instead when one part is zero.",
            )
            return cleaned

        if business_cents > 0 and cleaned.get("expense_ledger") is None:
            self.add_error(
                "expense_ledger",
                "A corrected business part needs an expense category: choose which "
                "expense account it belongs in.",
            )
            return cleaned

        cleaned["business_cents"] = business_cents
        cleaned["personal_cents"] = personal_cents
        return cleaned

    def service_kwargs(self):
        """The one set of corrected facts every prepare and confirm call uses."""
        ledger = self.cleaned_data.get("expense_ledger")
        return {
            "classification": self.cleaned_data["classification"],
            "funding_account_id": self.cleaned_data["funding_account"].pk,
            "expense_ledger_id": ledger.pk if ledger is not None else None,
            "business_cents": self.cleaned_data["business_cents"],
            "personal_cents": self.cleaned_data["personal_cents"],
            "effective_date": self.cleaned_data["effective_date"],
            "reason": self.cleaned_data["reason"],
        }


STRATEGY_HELP = {
    "reverse_and_replace": (
        "The current posting is mirrored by a linked reversal and replaced by the "
        "corrected lines. The original entry, its capture and its evidence stay "
        "exactly as they are."
    ),
    "reverse_to_no_post": (
        "The current posting is mirrored by a linked reversal, and the corrected "
        "decision carries no business movement at all: it is recorded as the "
        "explicit no-post decision rather than as an empty journal."
    ),
    "replace_no_post": (
        "This expense was recorded as a no-post personal decision, so there is no "
        "journal to reverse. The corrected decision posts the movement it withheld, "
        "under its own stable event key."
    ),
}


def _preview_context(plan, request_id):
    """Everything the preview cards display, taken from the plan's own recorded
    facts rather than from what the browser posted back."""
    labels = {account.pk: f"{account.code} · {account.label}" for account in plan.accounts}
    return {
        "preview_strategy": plan.strategy,
        "preview_strategy_help": STRATEGY_HELP[plan.strategy],
        "preview_classification": plan.classification,
        "preview_funding_account": plan.funding_account,
        "preview_expense_ledger": plan.expense_ledger,
        "preview_amount_cents": plan.amount_cents,
        "preview_business_cents": plan.business_cents,
        "preview_personal_cents": plan.personal_cents,
        "preview_effective_date": plan.effective_date,
        "preview_target": plan.target_posting,
        "preview_event_key": plan.target_posting.event_key,
        "preview_refunded_cents": plan.refunded_cents,
        "preview_reversal_lines": [
            {
                "label": labels.get(line["account_id"], f"ledger account {line['account_id']}"),
                "direction": line["direction"],
                "amount_cents": line["amount_cents"],
                "currency": line["currency"],
                "memo": line["memo"],
            }
            for line in plan.reversal_lines
        ],
        "preview_replacement_lines": [
            {
                "label": labels.get(line.account_id, f"ledger account {line.account_id}"),
                "direction": line.direction,
                "amount_cents": line.amount_cents,
                "currency": line.currency,
                "memo": line.memo,
            }
            for line in plan.replacement_lines
        ],
        "preview_digest": plan.digest,
        "preview_request_id": str(request_id),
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


def _render(request, capture, capacity, form, extra=None):
    context = {
        "capture": capture,
        "review": capacity["review"],
        "basis": capacity["basis"],
        "capacity": capacity,
        "refunds": capacity["refunds"],
        # The basis is either the reviewed decision or the newest correction, and
        # those name their total differently; the capacity loader already resolved
        # it, so the table shows one consistent figure.
        "basis_total_cents": capacity["amount_cents"],
        "offer_correction": True,
        "form": form,
    }
    if extra:
        context.update(extra)
    return render(request, "core/expense_correction.html", context)


@login_required
def expense_correction(request, pk):
    """One reviewed expense's guided correction: typed facts -> exact read-only
    preview -> explicit confirm. GET reads only and never writes anything."""
    capture = get_object_or_404(
        ExpenseCapture.objects.select_related("linked_purchase"), pk=pk
    )
    capacity = er.refund_capacity(capture.pk)
    if capacity is None:
        messages.error(request, NO_REVIEW_GATE)
        return redirect("expense_capture_detail", pk=capture.pk)

    if request.method == "POST":
        return _handle_correction_post(request, capture, capacity)

    basis = capacity["basis"]
    initial = {
        "classification": basis.classification,
        "funding_account": capacity["funding_account"].pk,
        "expense_ledger": capacity["expense_ledger"].pk if capacity["expense_ledger"] else None,
        "business_amount": _dollars(capacity["business_cents"]),
        "personal_amount": _dollars(capacity["personal_cents"]),
        "effective_date": timezone.localdate(),
    }
    return _render(request, capture, capacity, ExpenseCorrectionForm(
        capture, basis, initial=initial))


def _handle_correction_post(request, capture, capacity):
    """Preview or confirm one correction. Only the confirm branch can reach the ledger."""
    action = (request.POST.get("action") or PREVIEW_ACTION).strip().lower()
    form = ExpenseCorrectionForm(capture, capacity["basis"], request.POST)

    if action == CONFIRM_ACTION:
        digest = (request.POST.get("preview_digest") or "").strip()
        request_id = (request.POST.get("request_id") or "").strip()
        if not form.is_valid():
            messages.error(
                request,
                "The confirmation was refused before anything was recorded. Fix the "
                "details, preview the exact effect again, and confirm that preview.",
            )
            return _render(request, capture, capacity, form)
        if not digest or not request_id:
            messages.error(
                request,
                "No preview was attached to this confirmation, so nothing was "
                "recorded. Preview the exact effect first, then confirm it.",
            )
            return _render(request, capture, capacity, form)
        try:
            recorded = ec.confirm_expense_correction(
                capture.pk,
                request_id=request_id,
                actor=request.user.get_username(),
                expected_digest=digest,
                **form.service_kwargs(),
            )
        except ec.ExpenseCorrectionError as exc:
            # The command refused inside its own write transaction: no reversal, no
            # replacement and no correction row exist. The typed values stay on the
            # page, so a fresh preview is one submit away.
            messages.error(
                request,
                f"{exc} Nothing was recorded — your entries are still here, so preview "
                "again and confirm the new preview.",
            )
            return _render(request, capture, capacity, form)

        record = recorded.posting_record
        if record.entry_id:
            messages.success(
                request,
                f"Expense corrected once: ${_dollars(recorded.business_cents)} business "
                f"and ${_dollars(recorded.personal_cents)} personal, effective "
                f"{recorded.effective_date}. The original entry "
                f"{recorded.target_posting.entry_id} stands unchanged; revision "
                f"{record.revision} of {record.event_key} carries the linked reversal "
                f"and replacement, journal entry {record.entry_id}.",
            )
        else:
            messages.success(
                request,
                f"Expense corrected once: the decision effective {recorded.effective_date} "
                f"carries no business journal movement, so revision {record.revision} of "
                f"{record.event_key} records it as the explicit no-post decision. The "
                f"original entry {recorded.target_posting.entry_id} stands unchanged.",
            )
        return redirect("expense_correction", pk=capture.pk)

    # Preview (the default, and any unrecognised action): read-only, writes nothing.
    if not form.is_valid():
        return _render(request, capture, capacity, form)
    request_id = uuid4()
    try:
        plan = ec.prepare_expense_correction(
            capture.pk, request_id=request_id, **form.service_kwargs()
        )
    except ec.ExpenseCorrectionError as exc:
        form.add_error(None, f"{exc} Nothing was recorded.")
        return _render(request, capture, capacity, form)
    return _render(
        request, capture, capacity, form, extra=_preview_context(plan, request_id)
    )
