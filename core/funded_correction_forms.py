"""M3-004 guided forms for correcting an invoice that already has payments.

Flow (M3_004_TICKET behavior 1–6): inspect every funding source first, then
propose a reviewed funded correction — either a linked new-number replacement
for a submitted invoice or a same-number re-finalization for an unsent invoice.
Confirmation moves the real applications atomically and turns any excess into an
explicit correction credit; nothing here fabricates cash or posts to a ledger.
"""

from decimal import Decimal

from django import forms

from .models import (
    FUNDED_CORRECTION_MODE_REPLACEMENT,
    FUNDED_CORRECTION_MODE_SAME_NUMBER,
)


class FundedCorrectionProposeForm(forms.Form):
    """Open a funded-correction proposal after the owner has seen the sources."""

    request_id = forms.CharField(widget=forms.HiddenInput(), required=False)
    mode = forms.ChoiceField(
        choices=[
            (FUNDED_CORRECTION_MODE_REPLACEMENT, "Linked new-number replacement (submitted invoice)"),
            (FUNDED_CORRECTION_MODE_SAME_NUMBER, "Same-number re-finalization (unsent invoice)"),
        ],
        label="Correction method",
    )
    reason = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 3}),
        label="Why is this invoice being corrected?",
    )
    due_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
        label="Replacement due date (replacement method only)",
    )


class RetractionForm(forms.Form):
    """Record the external retraction a funded replacement depends on.

    Uses the same explicit Pacific date/time evidence as the ordinary retraction
    (owner remediation 2026-10-11): the guided funded path must not capture a
    bare date and invent midnight as known evidence.
    """

    retracted_on = forms.DateTimeField(
        label="External retraction date and time (Pacific)",
        input_formats=["%Y-%m-%dT%H:%M"],
        widget=forms.DateTimeInput(format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"}),
        help_text="Enter the local time shown by your retraction evidence. Times during daylight-saving changes must be unambiguous.",
    )
    reference = forms.CharField(
        required=False, max_length=200,
        label="Reference (who/where the retraction was made)",
    )


class CorrectionCreditReviewForm(forms.Form):
    """State what the funds this correction frees on one receipt actually were.

    M4-003 C2b: the ledger counterpart of a correction-origin client credit is
    only posted from explicit reviewed facts (AGENTS.md rules 4 and 6; OPEN
    M4-PAY-001 forbids inferring a service/reimbursement split). The owner types
    the composition here; the confirmation posts it only when the stated total
    equals the amount this correction really frees.
    """

    payment_id = forms.IntegerField(widget=forms.HiddenInput())
    service = forms.CharField(
        max_length=20,
        label="Service income freed (USD)",
        help_text="Exact dollars, e.g. 100.00. Enter 0.00 when none of it was service income.",
    )
    reimbursement = forms.CharField(
        max_length=20,
        label="Client reimbursement freed (USD)",
        help_text="Exact dollars, e.g. 0.00. Enter 0.00 when none of it was a client reimbursement.",
    )
    reason = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 2}),
        label="Why is this the right split?",
    )

    def clean(self):
        from .payments import PaymentServiceError, component_dollars_to_cents

        cleaned = super().clean()
        if self.has_error("service") or self.has_error("reimbursement"):
            return cleaned
        for field, label in (("service", "service"), ("reimbursement", "reimbursement")):
            try:
                cleaned[f"{field}_cents"] = component_dollars_to_cents(
                    cleaned[field], label=f"{label} amount"
                )
            except PaymentServiceError as exc:
                self.add_error(field, str(exc))
        if not self.errors:
            if cleaned["service_cents"] + cleaned["reimbursement_cents"] <= 0:
                raise forms.ValidationError(
                    "State at least one amount: nothing can be posted from an "
                    "unstated split."
                )
        return cleaned


class SameNumberHoursForm(forms.Form):
    """Edit the current service-line hours for a same-number correction.

    The form is built dynamically from the invoice snapshot; each field name is
    `hours_<segment_id>` and values are decimal hours. The service recalculates
    exact cents from these hours.
    """

    def __init__(self, *args, segment_ids=None, **kwargs):
        super().__init__(*args, **kwargs)
        for seg_id in segment_ids or []:
            self.fields[f"hours_{seg_id}"] = forms.DecimalField(
                max_digits=7,
                decimal_places=2,
                min_value=Decimal("0"),
                max_value=Decimal("9999.99"),
                label=f"Hours for line {seg_id}",
                help_text="Non-negative, at most two decimal places, up to 9999.99.",
            )
