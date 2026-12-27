"""M4-005 guided opening-checkpoint forms.

Controlling documents: M4_005_TICKET.md (a guided reviewed opening-position
command built on explicit source evidence; no guessed launch balances),
M0_CUTOVER_CONTRACT.md (Registers/checkpoints: each tracked account's latest
completed statement closing date and balance, with reviewer and source
recorded), M0_TECHNICAL_PLAN.md (exact integer cents, never binary floating
point).

Customer flow, top-down: which tracked account → the statement's closing date →
the closing balance the statement actually shows → the evidence you verified it
against → (for a reanchor) why the old checkpoint is being replaced. Nothing is
inferred: the balance is what the owner read off a statement, and a verified
zero balance is an explicit reviewed fact rather than a blank field.
"""

import re
from decimal import Decimal, InvalidOperation

from django import forms

from .models import FinancialAccount
from .payments import PaymentServiceError, dollars_to_cents

# What a statement actually prints: digits with an optional decimal point and
# optional sign. Currency symbols, thousands separators, exponent notation and
# other spellings are refused as *input* before any amount is parsed, so a
# checkpoint never rests on a balance the owner did not read off the statement.
PLAIN_AMOUNT_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")


def statement_balance_cents(value) -> int:
    """Exact integer cents for a statement closing balance.

    The exact-money rules are delegated to ``core.payments.dollars_to_cents`` so
    this uses the same single rule as the rest of the app: Decimal parsing, no
    binary float, no sub-cent precision, no negatives. A refusal there is turned
    into ordinary form feedback rather than an unhandled error, so the owner sees
    the reason on the page and nothing is written. The only addition is the
    documented cutover case that helper refuses: a verified zero balance is a
    legitimate reviewed checkpoint (M0_CUTOVER_CONTRACT.md), stored as an
    explicit no-post decision rather than as zero-amount journal lines.
    """
    if value is None or str(value).strip() == "":
        raise forms.ValidationError("The statement closing balance is required.")
    text = str(value).strip()
    if not PLAIN_AMOUNT_RE.match(text):
        raise forms.ValidationError(
            "Enter the closing balance as a plain amount, for example 1234.56."
        )
    try:
        exact = Decimal(text)
    except (InvalidOperation, ValueError):
        raise forms.ValidationError(
            "Enter the closing balance as a plain amount, for example 1234.56."
        )
    if not exact.is_finite():
        raise forms.ValidationError("Enter the closing balance as a plain amount, for example 1234.56.")
    if exact == 0:
        # The one reviewed case dollars_to_cents refuses: an exact zero balance.
        return 0
    try:
        return dollars_to_cents(text)
    except PaymentServiceError as exc:
        # Same exact-money rule, shown as form feedback: the page re-renders with
        # the typed facts and nothing is recorded.
        raise forms.ValidationError(str(exc))


class CheckpointReviewForm(forms.Form):
    """The facts the owner read off one completed statement.

    ``require_reason`` is decided by the view from the account's actual
    checkpoint state, never from a client-supplied flag: replacing an existing
    verified business checkpoint is the explicit reanchor command, and that
    command requires a recorded reason.
    """

    account = forms.ModelChoiceField(
        queryset=FinancialAccount.objects.order_by("name"),
        label="Which tracked account?",
        help_text="The account the statement belongs to. Each real card is its own account.",
    )

    closing_date = forms.DateField(
        widget=forms.DateInput(attrs={"type": "date"}),
        label="Statement closing date",
        help_text="The last day of the completed statement you verified.",
    )
    closing_balance = forms.CharField(
        max_length=32,
        label="Statement closing balance (USD)",
        help_text=(
            "Exactly what the statement shows, for example 1000.00. Enter 0.00 when you "
            "verified that the balance is zero. A balance you owe (a card) is entered as a "
            "positive amount."
        ),
    )
    source_ref = forms.CharField(
        max_length=200,
        label="Evidence reference",
        help_text=(
            "How you can find that statement again, for example 'stmt-aug-2026' or the "
            "statement file name. A checkpoint with no source is not reviewable."
        ),
    )
    reason = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
        max_length=500,
        label="Why is this checkpoint being replaced?",
        help_text="Recorded with the correction so the superseded checkpoint stays understandable.",
    )

    def __init__(self, *args, require_reason=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.require_reason = require_reason
        self.fields["reason"].required = require_reason
        # Ownership and kind are shown with the account because they decide the
        # effect: a business balance becomes a business position, a personal one
        # never does. The owner must be able to see that before previewing.
        self.fields["account"].label_from_instance = lambda fa: (
            f"{fa.name} — {fa.get_ownership_display()} "
            f"{fa.get_account_type_display().lower()}"
            + ("" if fa.is_active else " (inactive)")
        )

    def clean_closing_balance(self):
        return statement_balance_cents(self.cleaned_data.get("closing_balance"))

    def clean_source_ref(self):
        ref = (self.cleaned_data.get("source_ref") or "").strip()
        if not ref:
            raise forms.ValidationError(
                "An evidence reference is required: a checkpoint with no source is not reviewable."
            )
        return ref

    def ordered_fields(self, include_reason):
        """Field instances in the order the owner is asked for them."""
        names = ["account", "closing_date", "closing_balance", "source_ref"]
        if include_reason:
            names.append("reason")
        return [self[name] for name in names]
