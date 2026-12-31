"""M4-003 C1b: the guided receipt-component form (auth-gated front end).

Controlling documents: ``M4_EXECUTION_PLAN.md`` C1b, ``M4_003_TICKET.md`` (an
explicit preview/confirmation for existing unposted M3 history; list missing facts
and omit unresolved events), ``M3_M4_HANDOFF.md`` (funding provenance: service and
an intentional advance are both service income but stay separate facts), and
``M0_TECHNICAL_PLAN.md`` (exact integer cents, never binary floating point).

The form asks for the owner-reviewed components of one receipt and
nothing else. Every field starts blank: a blank field is an unresolved fact, never
a default or a proportional allocation (OPEN M4-PAY-001), and a typed ``0`` is an
explicit "none of this kind". The receipt's own facts — client, amount, currency,
dates, receiving account, reference and evidence note — are never form fields, so
this page cannot retarget a review at a different source or a different amount.

Amount parsing is delegated to the same exact-money rule the rest of the app uses:
plain decimal text, at most two decimal places, never negative, never a binary
float. A typed amount is refused as ordinary form feedback and nothing is written.
"""

import re
from decimal import Decimal, InvalidOperation

from django import forms

# What the owner can legitimately type for one component: an optional sign, digits,
# and an optional fractional part. Currency symbols, thousands separators, exponent
# notation and other spellings are refused as input before any amount is parsed.
PLAIN_AMOUNT_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")

# (form field name, durable component field, plain label, plain explanation).
COMPONENTS = [
    ("service", "service_cents", "Service income",
     "the part that pays for work you actually did for this client."),
    ("reimbursement", "reimbursement_cents", "Purchase reimbursement",
     "money that repays a purchase you made for this client. It is its own income "
     "line, separate from service income."),
    ("mileage", "mileage_cents", "Client Mileage Income",
     "the agreed mileage charge paid by this client."),
    ("credit", "credit_cents", "Client credit",
     "an accidental overpayment you are holding for this client. It is money owed "
     "back, not income."),
    ("advance", "advance_cents", "Intentional advance",
     "money this client agreed to pay ahead of the work. It is recognized as "
     "service income now, and stays recorded separately from ordinary service income."),
]

CENTS_FIELDS = tuple(cent for _, cent, _, _ in COMPONENTS)


def component_cents(value, *, label: str):
    """Exact integer cents for one typed component amount, or ``None`` when the
    field was left blank (an unresolved fact). Refuses anything that is not an
    exact, non-negative cent amount."""
    text = str(value).strip() if value is not None else ""
    if text == "":
        return None
    if not PLAIN_AMOUNT_RE.match(text):
        raise forms.ValidationError(
            f"Enter the {label.lower()} amount as a plain dollar amount, for "
            f"example 100.00 or 0."
        )
    try:
        exact = Decimal(text)
    except (InvalidOperation, ValueError):
        raise forms.ValidationError(
            f"Enter the {label.lower()} amount as a plain dollar amount, for "
            f"example 100.00 or 0."
        )
    if not exact.is_finite():
        raise forms.ValidationError(f"The {label.lower()} amount is not a valid number.")
    if exact < 0:
        raise forms.ValidationError(
            f"The {label.lower()} amount cannot be negative. A receipt component is "
            f"an amount of this receipt, and a refund is recorded separately."
        )
    if exact.as_tuple().exponent < -2:
        raise forms.ValidationError(
            f"{label} is limited to cents (two decimal places)."
        )
    return int((exact * 100).to_integral_value())


def money_text(cents) -> str:
    """Exact dollars-and-cents text for one integer-cent amount (no float)."""
    return f"${Decimal(int(cents)) / Decimal(100):.2f}"


class ReceiptComponentForm(forms.Form):
    """The explicit component amounts of one recorded receipt.

    ``payment`` is only used to state the total the components must add to; the
    receipt's own facts are never supplied through this form. Component values are
    cleaned to exact integer cents (or ``None`` when blank), and ``typed_text``
    keeps the exact text the owner typed so a later stage can carry it unchanged.
    """

    def __init__(self, payment, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.payment = payment
        for name, cents_field, label, explanation in COMPONENTS:
            self.fields[name] = forms.CharField(
                required=False,
                initial="0" if name == "mileage" else None,
                max_length=16,
                label=f"{label} ({payment.currency})",
                help_text=(
                    f"{explanation} Enter 0 when you mean none of this kind. Leave "
                    f"it blank only if you do not know yet — nothing is guessed."
                ),
            )
        self.fields["reason"] = forms.CharField(
            max_length=500,
            label="Why are these amounts right?",
            help_text="Recorded with the review, so the journal entry stays "
                      "understandable later.",
        )
        self.fields["note"] = forms.CharField(
            required=False,
            max_length=500,
            widget=forms.Textarea(attrs={"rows": 2}),
            label="Note (optional)",
            help_text="Anything that helps you recognise this review later.",
        )
        self.components = {}
        self.typed_text = {}
        self.blank_fields = list(CENTS_FIELDS)

    def clean(self):
        data = super().clean()
        cents = {}
        typed = {}
        for name, cents_field, label, _ in COMPONENTS:
            raw = "0" if name == "mileage" and name not in self.data else data.get(name)
            raw_text = "" if raw is None else str(raw).strip()
            try:
                value = component_cents(raw, label=label)
            except forms.ValidationError as exc:
                self.add_error(name, exc)
                continue
            cents[cents_field] = value
            if value is not None:
                typed[cents_field] = raw_text
            data[name] = value
        self.components = {field: value for field, value in cents.items() if value is not None}
        # The full shape (blank or refused fields as ``None``) is the
        # exact shape the review service reports as an unresolved fact.
        self.all_components = {field: cents.get(field) for field in CENTS_FIELDS}
        self.typed_text = typed
        self.blank_fields = [field for field in CENTS_FIELDS if cents.get(field) is None]
        if self.components and len(self.components) == len(CENTS_FIELDS):
            total = sum(self.components.values())
            if total != self.payment.amount_cents:
                self.add_error(
                    None,
                    f"Your amounts add to {money_text(total)}, but this receipt "
                    f"is {money_text(self.payment.amount_cents)}. The components must "
                    f"add up to the receipt exactly. Nothing was recorded.",
                )
        return data

    def field_pairs(self):
        """``(bound field, plain label, plain explanation)`` in the order asked."""
        return [
            (self[name], label, explanation)
            for name, _, label, explanation in COMPONENTS
        ]
