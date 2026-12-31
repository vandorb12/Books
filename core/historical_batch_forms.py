"""M4-005 C3: the guided historical-backfill selection and correction forms (auth-gated front end).

Controlling documents: ``M4_EXECUTION_PLAN.md`` C3 (select confirmed source events
and a verified account checkpoint, show duplicate/already-posted matches and
missing facts, preview original economic dates and every bridge, then confirm
atomically), ``M4_005_TICKET.md`` (guided backfill; no unrestricted line editor),
``M0_CUTOVER_CONTRACT.md`` (backfill stays inside the verified checkpoint window),
``M0_POSTING_RULES.md`` invariants 1-3, and ``M0_TECHNICAL_PLAN.md`` (exact integer
cents, never binary floating point).

What the owner can legitimately supply here is a *selection* of the server-listed
candidate receipts and the four explicit component amounts of each selected
receipt. Nothing else: the receipt's own facts (client, amount, currency, dates,
receiving account, reference, evidence) are never form fields, and no browser value
ever names an event key, a revision, a journal line, an anchor date or an anchor
balance — those are derived in ``core.historical_batch`` from the source receipts
and the account's current verified checkpoint.

Component parsing is delegated to the same exact-money rule the accepted C1b
receipt-review form uses (``core.receipt_review_forms``): plain decimal text, at
most two decimal places, never negative, never a binary float. A blank field stays
an unresolved fact — nothing is guessed or allocated (OPEN M4-PAY-001) — and the
domain preview reports it as ``MISSING_COMPONENTS`` instead of inventing amounts.
"""

from django import forms

from .receipt_review_forms import COMPONENTS, component_cents, money_text

# (form field prefix, durable component field, plain label, plain explanation),
# reused unchanged from the accepted receipt-review form so both guided paths ask
# the same question in the same words.
# Historical imports keep their existing four-component contract.
_COMPONENTS = [row for row in COMPONENTS if row[1] != "mileage_cents"]

CENTS_FIELDS = tuple(cent for _, cent, _, _ in _COMPONENTS)


class HistoricalBackfillForm(forms.Form):
    """Which candidate receipts are in this batch, and each one's explicit split.

    ``account`` is the server-resolved account; ``candidates`` is the read-only
    candidate list the domain produced for it (``payment_id``, ``amount_cents``,
    ``currency``, ``client_name``, ``received_on``). A selection naming anything
    outside that server-derived list is refused here and re-refused by the domain,
    which re-reads every source row itself.
    """

    def __init__(self, account, candidates, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.account = account
        self.candidates = {row["payment_id"]: row for row in candidates}
        for payment_id, row in self.candidates.items():
            self.fields[f"select-{payment_id}"] = forms.BooleanField(
                required=False,
                label=(
                    f"{row['client_name']} — {money_text(row['amount_cents'])} "
                    f"{row['currency']} on {row['received_on']}"
                ),
            )
            for name, cents_field, label, explanation in _COMPONENTS:
                self.fields[f"{name}-{payment_id}"] = forms.CharField(
                    required=False,
                    max_length=16,
                    label=f"{label} ({row['currency']})",
                    help_text=(
                        f"{explanation} Enter 0 when you mean none of this kind. "
                        f"Leave it blank only if you do not know yet — nothing is "
                        f"guessed for you."
                    ),
                )
        self.fields["reason"] = forms.CharField(
            max_length=500,
            label="Why is this batch right?",
            help_text="Recorded with the batch, so each posted source stays "
                      "understandable later.",
        )
        self.selected_ids = []
        self.selections = []
        self.typed_text = {}

    def clean(self):
        data = super().clean()
        self.selected_ids = [
            payment_id
            for payment_id in self.candidates
            if data.get(f"select-{payment_id}")
        ]
        if not self.selected_ids:
            self.add_error(
                None,
                "Select at least one listed source receipt. A backfill batch never "
                "guesses which history you meant.",
            )
            return data

        selections = []
        typed = {}
        for payment_id in self.selected_ids:
            row = self.candidates[payment_id]
            cents = {}
            text = {}
            for name, cents_field, label, _ in _COMPONENTS:
                raw = data.get(f"{name}-{payment_id}")
                raw_text = "" if raw is None else str(raw).strip()
                try:
                    value = component_cents(raw, label=label)
                except forms.ValidationError as exc:
                    self.add_error(f"{name}-{payment_id}", exc)
                    continue
                cents[cents_field] = value
                if value is not None:
                    text[cents_field] = raw_text
            if len(cents) == len(_COMPONENTS) and all(
                value is not None for value in cents.values()
            ):
                total = sum(cents.values())
                if total != row["amount_cents"]:
                    self.add_error(
                        None,
                        f"Receipt {payment_id} ({row['client_name']}, "
                        f"{money_text(row['amount_cents'])}) has components adding "
                        f"to {money_text(total)}. The four amounts must add up to "
                        f"that receipt exactly. Nothing was recorded.",
                    )
            selections.append(
                {
                    "payment_id": payment_id,
                    "components": {field: cents.get(field) for field in CENTS_FIELDS},
                }
            )
            typed[payment_id] = text
        self.selections = selections
        self.typed_text = typed
        return data

    def candidate_rows(self):
        """``(bound select field, component fields, candidate row)`` in queue order."""
        rows = []
        for payment_id, row in self.candidates.items():
            rows.append(
                {
                    "select": self[f"select-{payment_id}"],
                    "components": [
                        (self[f"{name}-{payment_id}"], label, explanation)
                        for name, _cents_field, label, explanation in _COMPONENTS
                    ],
                    "row": row,
                }
            )
        return rows


class HistoricalCorrectionForm(forms.Form):
    """One backfilled source, corrected: only the owner-stated corrected source facts.

    ``item`` is the read-only history row the domain produced for this account
    (``payment_id``, ``current_amount_cents``, ``current_components``). What the
    owner supplies is the corrected amount, the corrected component split, the
    bank evidence line it was reviewed against, and the reason. What the owner
    never supplies is the event key, the revision being corrected, a journal line,
    the anchor date or the anchor balance: ``core.historical_batch`` derives all of
    those from the durable batch item and the account's current verified checkpoint.

    The same exact-money rule as the batch form: plain decimal text, at most two
    decimal places, never negative, never a binary float. A blank component stays
    an unresolved fact — nothing is guessed (OPEN M4-PAY-001) — and the corrected
    components must add up to the corrected amount exactly.
    """

    def __init__(self, account, item, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.account = account
        self.item = item
        self.fields["amount"] = forms.CharField(
            max_length=16,
            label=f"Corrected amount ({account.currency})",
            help_text="The exact amount this source really was, from the evidence. "
                      "The original receipt and its accepted review are never "
                      "overwritten: the correction is recorded alongside them.",
        )
        for name, cents_field, label, explanation in _COMPONENTS:
            self.fields[name] = forms.CharField(
                required=False,
                max_length=16,
                label=f"Corrected {label} ({account.currency})",
                help_text=f"{explanation} Enter 0 when you mean none of this kind. "
                          f"Leave it blank only if you do not know yet — nothing is "
                          f"guessed for you.",
            )
        self.fields["evidence_reference"] = forms.CharField(
            max_length=200,
            label="Bank evidence line",
            help_text="The reference the corrected amount was reviewed against, for "
                      "example the deposit reference on the statement.",
        )
        self.fields["evidence_note"] = forms.CharField(
            required=False,
            max_length=500,
            widget=forms.Textarea(attrs={"rows": 2}),
            label="What that evidence shows",
            help_text="Optional. Recorded with the correction so it is understandable later.",
        )
        self.fields["reason"] = forms.CharField(
            max_length=500,
            label="Why is this correction right?",
            help_text="Recorded with the correction, next to the original reviewed "
                      "batch it corrects.",
        )
        self.correction = None
        self.typed_text = {}
        self.typed_amount = ""

    def clean(self):
        data = super().clean()
        cents = {}
        typed = {}
        for name, cents_field, label, _ in _COMPONENTS:
            raw = data.get(name)
            raw_text = "" if raw is None else str(raw).strip()
            try:
                value = component_cents(raw, label=f"Corrected {label}")
            except forms.ValidationError as exc:
                self.add_error(name, exc)
                continue
            cents[cents_field] = value
            if value is not None:
                typed[cents_field] = raw_text

        amount = None
        self.typed_amount = str(data.get("amount") or "").strip()
        try:
            amount = component_cents(data.get("amount"), label="Corrected amount")
        except forms.ValidationError as exc:
            self.add_error("amount", exc)
        if amount is None:
            self.add_error(
                "amount",
                "State the exact corrected amount, for example 150.00. This guided "
                "path never guesses a corrected amount for you.",
            )
        elif amount <= 0:
            self.add_error(
                "amount",
                "The corrected amount must be more than zero. Removing a backfilled "
                "source entirely is not offered here — reverse it through the guided "
                "receipt path instead.",
            )
        if (
            amount is not None
            and amount > 0
            and len(cents) == len(_COMPONENTS)
            and all(value is not None for value in cents.values())
        ):
            total = sum(cents.values())
            if total != amount:
                self.add_error(
                    None,
                    f"The corrected components add to {money_text(total)}, not the "
                    f"corrected amount {money_text(amount)}. They must match that "
                    f"amount exactly. Nothing was recorded.",
                )
        reference = (data.get("evidence_reference") or "").strip()
        if not reference:
            self.add_error(
                "evidence_reference",
                "Name the bank evidence line this corrected amount was reviewed "
                "against. A corrected amount is never recorded without its evidence.",
            )
        self.correction = {
            "payment_id": self.item["payment_id"],
            "amount_cents": amount,
            "components": {field: cents.get(field) for field in CENTS_FIELDS},
            "evidence": {
                "reference": reference,
                "evidence_note": (data.get("evidence_note") or "").strip(),
            },
        }
        self.typed_text = typed
        return data
