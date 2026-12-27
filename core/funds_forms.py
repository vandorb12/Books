"""M3-003 guided forms for classifying client funds and refunding them.

Flow (M3_003_TICKET behavior 1–5): classify a receipt's remainder purpose →
propose a refund (reserves funds, moves none) → confirm the actual evidenced
disbursement → reverse if mistaken. Amounts are dollars converted to exact cents
by the service; nothing is inferred and no ledger posting happens here.
"""

from decimal import Decimal

from django import forms

from .models import (
    FUND_PURPOSE_CHOICES,
    FUND_PURPOSE_NEEDS_REVIEW,
    FinancialAccount,
)


class FundClassificationForm(forms.Form):
    """Give a received payment's remainder an explicit business purpose."""

    purpose = forms.ChoiceField(
        choices=FUND_PURPOSE_CHOICES,
        initial=FUND_PURPOSE_NEEDS_REVIEW,
        label="Business purpose of these funds",
    )
    reviewed_on = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
        label="Date you reviewed the purpose",
    )
    note = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
        label="Notes (why this purpose; evidence you relied on)",
    )


class RefundIntentForm(forms.Form):
    """Propose a refund. This reserves funds but moves none.

    B1: when the receipt carries distinct correction-origin credits, the owner can
    choose which credit the refund returns so the reserved headroom is taken from
    the exact source pool (and validated against it).

    M4-003 C2a: the same source selector also offers the receipt's own
    owner-reviewed client-credit component, which is one pool shared with
    applications. Choosing it records the provenance explicitly on the intent
    (never inferred from the amount) and reserves against that pool's own headroom.
    """

    RECEIPT_CREDIT = "receipt_credit"

    request_id = forms.CharField(widget=forms.HiddenInput(), required=False)
    amount = forms.DecimalField(
        max_digits=12, decimal_places=2, min_value=Decimal("0.01"), label="Refund amount (USD)"
    )
    intended_source_account = forms.ModelChoiceField(
        queryset=FinancialAccount.objects.filter(is_active=True).order_by("name"),
        required=False,
        empty_label="(Decide later)",
        label="Account the refund is expected to come from",
    )
    note = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
        label="Notes on why this refund is proposed",
    )

    def __init__(self, payment=None, *args, **kwargs):
        from .models import FUNDING_KIND_CREDIT, CorrectionCredit
        from .payments import (
            correction_credit_remaining,
            reviewed_pool_headroom_cents,
            reviewed_receipt_components,
        )

        super().__init__(*args, **kwargs)
        self.payment = payment
        self.credit_by_id = {}
        self.receipt_credit_headroom = None
        choices = [("", "(Not tied to a specific source pool)")]
        if payment is not None:
            credits = [c for c in CorrectionCredit.objects.filter(payment=payment).order_by("created_at") if correction_credit_remaining(c) > 0]
            for credit in credits:
                remaining = correction_credit_remaining(credit)
                choices.append((str(credit.pk), f"Correction credit #{credit.pk} (available ${remaining / 100:.2f})"))
                self.credit_by_id[str(credit.pk)] = credit
            # C2a: the receipt's own reviewed client credit, shown with the same
            # headroom the service enforces against the pool shared with applications.
            reviewed = reviewed_receipt_components(payment)
            if reviewed is not None and reviewed["credit_cents"] > 0:
                self.receipt_credit_headroom = reviewed_pool_headroom_cents(
                    payment, FUNDING_KIND_CREDIT
                )
                headroom = self.receipt_credit_headroom or 0
                choices.append(
                    (
                        self.RECEIPT_CREDIT,
                        f"Reviewed client credit on this receipt (available ${headroom / 100:.2f})",
                    )
                )
        if len(choices) > 1:
            self.fields["correction_credit"] = forms.ChoiceField(
                choices=choices, required=False, label="Source funds being returned (if any)"
            )

    def clean(self):
        data = super().clean()
        from .payments import PaymentServiceError, correction_credit_remaining, dollars_to_cents

        credit = None
        self.receipt_credit = False
        raw = data.get("correction_credit")
        cents = None
        try:
            cents = dollars_to_cents(data.get("amount"))
        except PaymentServiceError:
            cents = None
        if raw == self.RECEIPT_CREDIT:
            self.receipt_credit = True
            if self.receipt_credit_headroom is None:
                raise forms.ValidationError(
                    "Review and post this receipt before refunding its reviewed client credit."
                )
            if cents is not None and cents > self.receipt_credit_headroom:
                remaining = self.receipt_credit_headroom
                raise forms.ValidationError(
                    f"This receipt's reviewed client credit has only ${remaining / 100:.2f} left "
                    f"to refund (applications and refunds share that one pool)."
                )
        elif raw:
            credit = self.credit_by_id.get(str(raw))
            if credit is None:
                raise forms.ValidationError("Choose a valid correction credit to refund.")
            if cents is not None and cents > correction_credit_remaining(credit):
                remaining = correction_credit_remaining(credit)
                raise forms.ValidationError(
                    f"Correction credit #{credit.pk} has only ${remaining / 100:.2f} available to refund."
                )
        self.correction_credit = credit
        return data



class RefundConfirmForm(forms.Form):
    """Confirm the actual evidenced disbursement of a proposed refund."""

    request_id = forms.CharField(widget=forms.HiddenInput(), required=False)
    source_account = forms.ModelChoiceField(
        queryset=FinancialAccount.objects.filter(is_active=True).order_by("name"),
        label="Which account actually paid the refund",
    )
    disbursed_on = forms.DateField(
        widget=forms.DateInput(attrs={"type": "date"}),
        label="Date the money actually left the account",
    )
    evidence_reference = forms.CharField(
        required=False, max_length=500, label="Evidence reference (bank/reference number)"
    )
    evidence_note = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
        label="Evidence notes",
    )
