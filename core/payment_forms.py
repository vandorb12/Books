"""M3-002 guided payment forms.

Customer flow (M3_IMPLEMENTATION_HANDOFF): Record a payment → who paid / how
much → when and which account received it → choose invoices and amounts →
check and save. Amounts are entered in dollars and converted to exact cents by
the service; nothing is inferred.
"""

from decimal import Decimal

from django import forms

from .models import Client, FinancialAccount


class PaymentRecordForm(forms.Form):
    """Stage 1 — record a payment notice or confirm a received payment."""

    request_id = forms.CharField(widget=forms.HiddenInput(), required=False)
    client = forms.ModelChoiceField(queryset=Client.objects.order_by("name"), label="Who paid")
    amount = forms.DecimalField(
        max_digits=12, decimal_places=2, min_value=Decimal("0.01"), label="Amount received (USD)"
    )
    notice_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
        label="Notice date (when you were told it was coming/sent)",
    )
    reference = forms.CharField(
        required=False, max_length=500, label="External reference (Bill.com or another source)"
    )
    evidence_note = forms.CharField(
        required=False, widget=forms.Textarea(attrs={"rows": 2}), label="Evidence notes"
    )
    received_on = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
        label="Confirmed receipt date (only if the money is actually received)",
    )
    destination_account = forms.ModelChoiceField(
        queryset=FinancialAccount.objects.filter(is_active=True).order_by("name"),
        required=False,
        empty_label="(Not yet received — leave blank)",
        label="Which account actually received it",
    )

    def clean(self):
        data = super().clean()
        has_date = data.get("received_on") is not None
        has_account = data.get("destination_account") is not None
        if has_date != has_account:
            raise forms.ValidationError(
                "To save this as a received payment, provide both the confirmed receipt date "
                "and the account that received it. Otherwise it stays pending evidence and "
                "cannot reduce an invoice balance."
            )
        return data


class PaymentApplyForm(forms.Form):
    """Stage 2 — apply a received payment to eligible invoices.

    B1: when a receipt carries distinct correction-origin credits, the owner must
    choose the actual funding source for each application. Ordinary (advance /
    other) draws and per-credit draws are validated against their own exact
    headroom, so an ordinary application can never consume a distinct credit pool.

    M4-003 C2a: when the receipt has an accepted component review, its own
    reviewed pools become the named funding sources — the receipt's service money,
    its client credit, and its service advance — each capped by that pool's own
    reviewed amount, not by the receipt total. A draw from a reviewed pool may
    also state the exact reviewed service/reimbursement split of that application;
    stating only part of it is refused rather than inferred (OPEN M4-PAY-001).
    """

    SOURCE_OTHER = "other"
    SOURCE_RECEIPT_DIRECT = "receipt_direct"
    SOURCE_RECEIPT_CREDIT = "receipt_credit"
    SOURCE_RECEIPT_ADVANCE = "receipt_advance"

    # Named reviewed pool -> (label, the reviewed component it is capped by).
    REVIEWED_POOLS = {
        SOURCE_RECEIPT_DIRECT: ("Reviewed direct payment (service, purchases and mileage)", "service"),
        SOURCE_RECEIPT_CREDIT: ("Reviewed client credit", "credit"),
        SOURCE_RECEIPT_ADVANCE: ("Reviewed service advance", "advance"),
    }

    effective_date = forms.DateField(
        widget=forms.DateInput(attrs={"type": "date"}), label="Effective date of the application"
    )
    request_id = forms.CharField(widget=forms.HiddenInput(), required=False)
    # M10-009: the signed suggestion snapshot from core/payment_suggestions.py.
    # It round-trips through this screen so a confirmed split is re-checked
    # against the exact balances and funds the owner was shown. An empty value
    # means the owner allocated everything by hand — the accepted manual path.
    suggest_snapshot = forms.CharField(widget=forms.HiddenInput(), required=False)

    def __init__(self, payment, *args, **kwargs):
        from .models import (
            FUNDING_KIND_ADVANCE,
            FUNDING_KIND_CREDIT,
            FUNDING_KIND_DIRECT,
            CorrectionCredit,
        )
        from .payments import (
            correction_credit_remaining,
            eligible_invoices,
            eligible_legacy,
            reviewed_pool_headroom_cents,
            reviewed_receipt_components,
            target_balance_cents,
        )

        self.payment = payment
        self.invoices = list(eligible_invoices(payment))
        self.legacy = list(eligible_legacy(payment))
        self.targets = [("invoice", invoice) for invoice in self.invoices] + [
            ("legacy", archive) for archive in self.legacy
        ]
        self.credits = [
            c for c in CorrectionCredit.objects.filter(payment=payment).order_by("created_at")
            if correction_credit_remaining(c) > 0
        ]
        self.credit_by_id = {str(c.pk): c for c in self.credits}
        super().__init__(*args, **kwargs)

        # C2a: the accepted review (if any) is the only real source of this
        # receipt's own pools, and the headroom shown here is the same number the
        # service enforces, computed once for the whole form.
        self.reviewed = reviewed_receipt_components(payment)
        self.pool_headroom: dict[str, int | None] = {}
        self.pool_funding_kind = {
            self.SOURCE_RECEIPT_DIRECT: FUNDING_KIND_DIRECT,
            self.SOURCE_RECEIPT_CREDIT: FUNDING_KIND_CREDIT,
            self.SOURCE_RECEIPT_ADVANCE: FUNDING_KIND_ADVANCE,
        }
        if self.reviewed is not None:
            for source, (_label, component) in self.REVIEWED_POOLS.items():
                pool_cents = self.reviewed[
                    {
                        "service": "service_cents",
                        "credit": "credit_cents",
                        "advance": "advance_cents",
                    }[component]
                ]
                if component == "service":
                    pool_cents += self.reviewed["reimbursement_cents"] + self.reviewed.get("mileage_cents", 0)
                if pool_cents > 0:
                    self.pool_headroom[source] = reviewed_pool_headroom_cents(
                        payment, self.pool_funding_kind[source]
                    )
        self.balances = {}
        self.field_keys = {}
        self.source_keys = {}
        self.component_keys = {}
        for kind, target in self.targets:
            balance = target_balance_cents(target)
            key = f"apply_{target.pk}" if kind == "invoice" else f"apply_legacy_{target.pk}"
            self.field_keys[(kind, target.pk)] = key
            self.balances[key] = balance
            if kind == "invoice":
                label = f"{target.number or target.pk} — {target.client.name}"
            else:
                label = f"{target.number or target.original_id or target.pk} — {target.client.name} (legacy archive)"
            self.fields[key] = forms.DecimalField(
                required=False,
                max_digits=12,
                decimal_places=2,
                min_value=Decimal("0"),
                label=f"{label} (remaining ${balance / 100:.2f})",
            )
            source_key = f"source_{kind}_{target.pk}"
            self.source_keys[(kind, target.pk)] = source_key
            choices = []
            if self.reviewed is None:
                choices.append((self.SOURCE_OTHER, "Advance / other unapplied funds"))
            else:
                # A reviewed receipt names its own pools; "other" would merge them.
                choices.append(("", "Choose a funding source"))
                for source, (pool_label, _component) in self.REVIEWED_POOLS.items():
                    if source not in self.pool_headroom:
                        continue
                    headroom = self.pool_headroom[source] or 0
                    choices.append((source, f"{pool_label} (available ${headroom / 100:.2f})"))
            for credit in self.credits:
                remaining = correction_credit_remaining(credit)
                label = f"Correction credit #{credit.pk} (available ${remaining / 100:.2f})"
                choices.append((str(credit.pk), label))
            self.fields[source_key] = forms.ChoiceField(
                choices=choices,
                initial=choices[0][0] if choices else self.SOURCE_OTHER,
                required=False,
                label=f"Funding source for {label}",
            )
            if self.reviewed is not None:
                # Exact reviewed components of this application, or none at all.
                service_key = f"service_{kind}_{target.pk}"
                reimb_key = f"reimb_{kind}_{target.pk}"
                miles_key = f"mileage_{kind}_{target.pk}"
                self.component_keys[(kind, target.pk)] = (service_key, reimb_key, miles_key)
                self.fields[miles_key] = forms.DecimalField(
                    required=False, max_digits=12, decimal_places=2, min_value=Decimal("0"),
                    label=f"Client Mileage Income (USD) for {label}")
                self.fields[service_key] = forms.DecimalField(
                    required=False,
                    max_digits=12,
                    decimal_places=2,
                    min_value=Decimal("0"),
                    label=f"of which service (USD) for {label}",
                )
                self.fields[reimb_key] = forms.DecimalField(
                    required=False,
                    max_digits=12,
                    decimal_places=2,
                    min_value=Decimal("0"),
                    label=f"of which client reimbursement (USD) for {label}",
                )

    def clean(self):
        data = super().clean()
        from .funds import correction_credit_spendable_cents
        from .payments import (
            PaymentServiceError,
            available_funds_cents,
            component_dollars_to_cents,
            correction_credit_remaining,
            dollars_to_cents,
        )

        applications = []
        ordinary_total = 0
        credit_totals: dict[int, int] = {}
        pool_totals: dict[str, int] = {}
        for kind, target in self.targets:
            key = f"apply_{target.pk}" if kind == "invoice" else f"apply_legacy_{target.pk}"
            raw = data.get(key)
            if raw is None or str(raw).strip() == "":
                continue
            try:
                cents = dollars_to_cents(raw)
            except PaymentServiceError as exc:
                raise forms.ValidationError(str(exc))
            if cents <= 0:
                continue
            if cents > self.balances[key]:
                label = target.number or getattr(target, "original_id", None) or target.pk
                raise forms.ValidationError(
                    f"{label} has only ${self.balances[key] / 100:.2f} remaining."
                )
            source = data.get(self.source_keys[(kind, target.pk)]) or (
                self.SOURCE_OTHER if self.reviewed is None else None
            )
            if source is None:
                raise forms.ValidationError(
                    "Choose the actual funding source for every application on a "
                    "reviewed receipt; nothing is allocated automatically."
                )
            service_cents = None
            reimbursement_cents = None
            mileage_cents = None
            if self.reviewed is not None:
                service_key, reimb_key, miles_key = self.component_keys[(kind, target.pk)]
                stated = [data.get(service_key), data.get(reimb_key), data.get(miles_key)]
                if any(v is not None and str(v).strip() != "" for v in stated):
                    # Exact components or none: a partial split is refused, never
                    # completed by inference (OPEN M4-PAY-001). A component may be
                    # zero — the reviewed split can be entirely one kind — so this
                    # parse allows zero where an application amount may not.
                    try:
                        mileage_cents = component_dollars_to_cents(stated[2] or 0, label="mileage component")
                        service_cents = (
                            component_dollars_to_cents(stated[0], label="service component")
                            if stated[0] not in (None, "")
                            else 0
                        )
                        reimbursement_cents = (
                            component_dollars_to_cents(stated[1], label="reimbursement component")
                            if stated[1] not in (None, "")
                            else 0
                        )
                    except PaymentServiceError as exc:
                        raise forms.ValidationError(str(exc))
                    if service_cents + reimbursement_cents + mileage_cents != cents:
                        raise forms.ValidationError(
                            f"Reviewed components total ${(service_cents + reimbursement_cents + mileage_cents) / 100:.2f} "
                            f"but this application is ${cents / 100:.2f}; state both parts exactly."
                        )
            if source == self.SOURCE_OTHER:
                applications.append(
                    {
                        "target": target,
                        "cents": cents,
                        "credit": None,
                        "pool": None,
                        "service_cents": None,
                        "reimbursement_cents": None,
                    }
                )
                ordinary_total += cents
            elif source in self.REVIEWED_POOLS:
                pool_totals[source] = pool_totals.get(source, 0) + cents
                applications.append(
                    {
                        "target": target,
                        "cents": cents,
                        "credit": None,
                        "pool": source,
                        "service_cents": service_cents,
                        "reimbursement_cents": reimbursement_cents,
                        "mileage_cents": mileage_cents,
                    }
                )
            else:
                credit = self.credit_by_id.get(source)
                if credit is None:
                    raise forms.ValidationError("Choose a valid correction credit as the funding source.")
                applications.append(
                    {
                        "target": target,
                        "cents": cents,
                        "credit": credit,
                        "pool": None,
                        "service_cents": service_cents,
                        "reimbursement_cents": reimbursement_cents,
                        "mileage_cents": mileage_cents,
                    }
                )
                credit_totals[credit.pk] = credit_totals.get(credit.pk, 0) + cents

        if not applications:
            raise forms.ValidationError("Enter at least one application amount.")

        available = available_funds_cents(self.payment)
        spendable_credit = correction_credit_spendable_cents(self.payment)
        other_headroom = max(available - spendable_credit, 0)
        if ordinary_total > other_headroom:
            raise forms.ValidationError(
                f"Advance/other funds have only ${other_headroom / 100:.2f} unapplied "
                f"(correction credits are kept separate). You entered ${ordinary_total / 100:.2f}."
            )
        for pk, total in credit_totals.items():
            remaining = correction_credit_remaining(self.credit_by_id[str(pk)])
            if total > remaining:
                raise forms.ValidationError(
                    f"Correction credit #{pk} has only ${remaining / 100:.2f} available; "
                    f"you applied ${total / 100:.2f} from it."
                )
        # C2a: each reviewed pool is its own limit, enforced here with the same
        # headroom the service re-checks before it writes anything.
        for source, drawn in pool_totals.items():
            headroom = self.pool_headroom.get(source)
            if headroom is None:
                continue
            if drawn > headroom:
                pool_label = self.REVIEWED_POOLS[source][0]
                raise forms.ValidationError(
                    f"{pool_label} has only ${headroom / 100:.2f} left; you applied "
                    f"${drawn / 100:.2f} from it."
                )
        self.applications = applications
        return data
