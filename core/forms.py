"""Forms for M1 configuration records.

Money guardrail (M1 ticket D-4 / technical plan): rate forms accept dollars
as a `Decimal` and persist integer cents. No binary float ever touches a
persisted amount.
"""

import datetime
from decimal import Decimal, InvalidOperation

from django import forms
from django.db.models import Q

from .models import (
    Business,
    Client,
    EffectiveRate,
    Engagement,
    ExpenseCapture,
    ExpenseCategory,
    FinancialAccount,
    MileageTrip,
    PaymentSource,
    ReimbursablePurchase,
    Service,
    PAYMENT_TERM_CHOICES,
)


class BusinessForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Older settings pages did not send these fields. Preserve saved
        # choices when that form is submitted across an upgrade.
        if self.is_bound and not {"followup_weekday", "followup_time"}.intersection(self.data):
            self.data = self.data.copy()
            for name in ("followup_weekday", "followup_time"):
                self.data[name] = getattr(self.instance, name)

    class Meta:
        model = Business
        fields = [
            "name",
            "postal_address",
            "phone",
            "contact_details",
            "payment_to",
            "currency",
            "default_payment_term",
            "late_payment_wording",
            "confirmation_weekday",
            "confirmation_time",
            "followup_weekday",
            "followup_time",
        ]
        labels = {"confirmation_weekday": "First hours review",
                  "confirmation_time": "Review time (Pacific)",
                  "followup_weekday": "Follow-up if still unconfirmed",
                  "followup_time": "Follow-up time (Pacific)"}
        help_texts = {"followup_time": "Once after the first review, for the same week. This does not change invoice reminders."}
        widgets = {"late_payment_wording": forms.Textarea(attrs={"rows": 3, "placeholder": "Optional reviewed late-payment wording (left empty = omitted)"})}


class ClientForm(forms.ModelForm):
    class Meta:
        model = Client
        fields = ["name", "postal_address", "phone", "email", "contact_details", "default_payment_term", "late_payment_wording"]
        widgets = {"late_payment_wording": forms.Textarea(attrs={"rows": 3, "placeholder": "Optional override (left empty = inherit business wording)"})}


class RetractionForm(forms.Form):
    retraction_date = forms.DateTimeField(
        label="External retraction date and time (Pacific)",
        input_formats=["%Y-%m-%dT%H:%M"],
        widget=forms.DateTimeInput(format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"}),
        help_text="Enter the local time shown by your Bill.com retraction evidence. Times during daylight-saving changes must be unambiguous.",
    )
    reference = forms.CharField(label="Retraction / cancellation reference", required=False, max_length=255)


class RetractionRepairForm(forms.Form):
    """Audited repair of an already-invalid saved retraction (2026-10-11).

    Captures the corrected Pacific date/time evidence plus a required reason.
    The original evidence is preserved in an audit row; nothing is overwritten
    silently.
    """

    corrected_date = forms.DateTimeField(
        label="Corrected retraction date and time (Pacific)",
        input_formats=["%Y-%m-%dT%H:%M"],
        widget=forms.DateTimeInput(format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"}),
        help_text="Enter the accurate local time shown by your retraction evidence. Times during daylight-saving changes must be unambiguous.",
    )
    reference = forms.CharField(label="Corrected reference", required=False, max_length=255)
    reason = forms.CharField(
        label="Why is this retraction being corrected?",
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="Required. Explains the repair for the audit trail.",
    )


class InvoiceDraftTermsForm(forms.Form):
    payment_term_override = forms.ChoiceField(
        required=False,
        choices=[("", "Use the saved agreement"), *PAYMENT_TERM_CHOICES],
        label="When should the client pay?",
    )
    late_wording_mode = forms.ChoiceField(
        choices=[("inherit", "Use the saved note"),
                 ("custom", "Write a note for this invoice"),
                 ("omit", "Leave the note off this invoice")],
        widget=forms.RadioSelect,
        label="Add a note about late payment",
    )
    late_wording_override = forms.CharField(
        required=False, max_length=2000,
        widget=forms.Textarea(attrs={"rows": 3}),
        label="What should the note say?",
        help_text="Text only. Check the client's agreement before using it; no late fee is calculated.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["payment_term_override"].choices = [
            (value, f"Within {value[4:]} days (Net {value[4:]})" if value.startswith("net_") else label)
            for value, label in self.fields["payment_term_override"].choices
        ]

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("late_wording_mode") == "custom" and "late_wording_override" not in self.errors:
            wording = (cleaned.get("late_wording_override") or "").strip()
            if not wording:
                self.add_error("late_wording_override", "Enter the wording to use for this invoice.")
            else:
                cleaned["late_wording_override"] = wording
        return cleaned


class EngagementForm(forms.ModelForm):
    new_service_name = forms.CharField(
        max_length=300, required=False, label="Or add a new service",
        help_text="Creates a reusable option for this and future engagements.",
    )
    description = forms.CharField(
        max_length=300, required=False, label="Client-facing service description",
        help_text="Leave blank to use the selected service name; you can customize it for this engagement.",
    )

    class Meta:
        model = Engagement
        fields = [
            "client",
            "service",
            "new_service_name",
            "description",
            "expected_weekly_hours",
            "default_payment_term",
            "late_payment_wording",
        ]
        widgets = {
            "description": forms.TextInput(attrs={"placeholder": "e.g. IT Support Services"}),
            "late_payment_wording": forms.Textarea(
                attrs={"rows": 3, "placeholder": "Optional reviewed late-payment wording (left empty = inherit client)"}
            ),
        }
        help_texts = {
            "service": "Choose a reusable service, or add one below.",
            "default_payment_term": "Optional engagement default (left empty = inherit the client default).",
            "late_payment_wording": "Optional engagement default (left empty = inherit the client wording).",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        services = Service.objects.filter(is_active=True)
        if self.instance.pk and self.instance.service_id:
            services = Service.objects.filter(
                Q(is_active=True) | Q(pk=self.instance.service_id)
            )
        self.fields["service"].queryset = services.order_by("name")
        self.fields["service"].required = False

    def clean(self):
        cleaned = super().clean()
        selected = cleaned.get("service")
        new_name = (cleaned.get("new_service_name") or "").strip()
        if selected and new_name:
            raise forms.ValidationError("Choose an existing service or add a new one, not both.")
        if new_name and Service.objects.filter(name__iexact=new_name).exists():
            self.add_error("new_service_name", "This service already exists. Select it from the menu.")
        if not selected and not new_name:
            self.add_error("service", "Choose a service or add a new one.")
        if not cleaned.get("description"):
            cleaned["description"] = new_name or (selected.name if selected else "")
        return cleaned

    def save(self, commit=True):
        if not commit:
            raise ValueError("EngagementForm requires commit=True to save its service selection.")
        from django.db import transaction

        with transaction.atomic():
            new_name = (self.cleaned_data.get("new_service_name") or "").strip()
            if new_name:
                self.instance.service = Service.objects.create(name=new_name)
            return super().save(commit=True)


class ServiceForm(forms.ModelForm):
    class Meta:
        model = Service
        fields = ["name"]


def _weekend_rate_field():
    return forms.DecimalField(
        label="Weekend hourly rate (USD, optional)", min_value=Decimal("0.01"),
        max_digits=12, decimal_places=2, required=False,
        widget=forms.NumberInput(attrs={"step": "0.01"}),
        help_text="Saturday and Sunday only. Leave blank to use the regular rate.",
    )


class EffectiveRateForm(forms.ModelForm):
    """Append-only rate entry. Dollars in, integer cents out."""

    hourly_rate = forms.DecimalField(
        label="Hourly rate (USD)",
        min_value=Decimal("0.01"),
        max_digits=12,
        decimal_places=2,
        widget=forms.NumberInput(attrs={"placeholder": "100.00", "step": "0.01"}),
    )

    weekend_rate = _weekend_rate_field()

    class Meta:
        model = EffectiveRate
        fields = ["effective_from", "hourly_rate", "weekend_rate"]
        # HTML's native date control provides a month/day calendar in browsers
        # that support it. Django's SelectDateWidget is three dropdowns, not
        # a calendar. Keep the model/form DateField's server validation.
        widgets = {
            "effective_from": forms.DateInput(
                format="%Y-%m-%d", attrs={"type": "date"}
            )
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            # Append-only: existing rates are never edited (ticket D-2).
            for name in self.fields:
                self.fields[name].disabled = True

    def clean(self):
        cleaned = super().clean()
        rate = cleaned.get("hourly_rate")
        if rate is not None:
            try:
                cents = int((rate * 100).to_integral_value())
            except (InvalidOperation, ValueError):
                raise forms.ValidationError({"hourly_rate": "Enter a valid dollar amount."})
            if cents <= 0:
                raise forms.ValidationError({"hourly_rate": "Rate must be greater than zero."})
        return cleaned

    def save(self, commit=True):
        weekend = self.cleaned_data.get("weekend_rate")
        self.instance.weekend_hourly_cents = int(weekend * 100) if weekend is not None else None
        rate = self.cleaned_data.get("hourly_rate")
        if rate is not None:
            self.instance.hourly_cents = int((rate * 100).to_integral_value())
        return super().save(commit=commit)


class RateCorrectionForm(forms.Form):
    effective_from = forms.DateField(
        label="Correct effective date",
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    hourly_rate = forms.DecimalField(
        label="Correct hourly rate (USD)",
        min_value=Decimal("0.01"),
        max_digits=12,
        decimal_places=2,
        widget=forms.NumberInput(attrs={"step": "0.01"}),
    )
    weekend_rate = _weekend_rate_field()
    reason = forms.CharField(
        label="Why is this rate being corrected?", widget=forms.Textarea(attrs={"rows": 3})
    )
    confirm = forms.BooleanField(
        label="I reviewed the old and corrected values; keep the old rate in history."
    )


class ExpenseCategoryForm(forms.ModelForm):
    class Meta:
        model = ExpenseCategory
        fields = ["name"]


class PaymentSourceForm(forms.ModelForm):
    class Meta:
        model = PaymentSource
        fields = ["name", "ownership"]


class FinancialAccountForm(forms.ModelForm):
    class Meta:
        model = FinancialAccount
        fields = ["name", "account_type", "ownership", "institution", "last4"]

    def clean_last4(self):
        value = (self.cleaned_data.get("last4") or "").strip()
        if value and not (value.isdigit() and len(value) == 4):
            raise forms.ValidationError("Enter the last 4 digits (or leave blank).")
        return value


# --- M2-001: Work-week forms -------------------------------------------------


class WorkWeekAdjustmentForm(forms.Form):
    """Add a signed adjustment to a needs_confirmation work week."""

    service_date = forms.DateField(
        label="Service date (within this week)",
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    category = forms.CharField(
        max_length=200,
        label="Category",
        widget=forms.TextInput(
            attrs={"list": "adjustment-categories", "placeholder": "e.g. Vacation, Sick, Other"}
        ),
    )
    hours = forms.DecimalField(
        label="Hours (use negative to reduce)",
        max_digits=6,
        decimal_places=2,
        widget=forms.NumberInput(attrs={"step": "0.01", "placeholder": "-8.00"}),
        help_text="Enter the change, not the new total: -2 changes 40 hours to 38; +2 adds two hours.",
    )
    note = forms.CharField(
        required=False,
        label="Note",
        widget=forms.TextInput(attrs={"placeholder": "Optional"}),
    )

    def __init__(self, *args, week=None, **kwargs):
        super().__init__(*args, **kwargs)
        if week:
            self.fields["service_date"].widget.attrs["min"] = week.service_start_date.isoformat()
            self.fields["service_date"].widget.attrs["max"] = week.service_end_date.isoformat()
            from .workweeks import in_correction
            if in_correction(week):
                from .invoices import InvoiceServiceError, rate_options_for_week
                try:
                    options = rate_options_for_week(week)
                except InvoiceServiceError:
                    options = []
                if options:
                    self.fields["service_date"].required = False
                    regular = [o for o in options if o.day_kind == "regular"]
                    self.fields["undated_rate"] = forms.ChoiceField(
                        required=False, label="If the day is unknown",
                        choices=[("", "Use the service date above")] + [
                            (o.key, f"Day unknown Â· regular ${Decimal(o.hourly_cents)/100:.2f}/h from {o.rate.effective_from}")
                            for o in regular],
                        help_text="Only use this for a weekly correction. No hours will be assigned to a day, "
                                  "so the weekend price is not offered here.")
                    self.order_fields(["service_date", "undated_rate"])
                    self.hour_prices = {d.isoformat(): o.hourly_cents for o in options for d in o.dates}
                    self.hour_prices.update({o.key: o.hourly_cents for o in options})

    def clean(self):
        data = super().clean()
        if "undated_rate" in self.fields:
            if bool(data.get("service_date")) == bool(data.get("undated_rate")):
                raise forms.ValidationError("Choose a service day or an undated price, not both.")
            if not data.get("undated_rate"):
                data.pop("undated_rate", None)
        elif self.data.get("undated_rate"):
            raise forms.ValidationError("Only a reopened correction can use Day unknown.")
        return data


class WorkWeekReopenForm(forms.Form):
    """Reopen a skipped week with a required reason."""

    reason = forms.CharField(
        label="Why are you reopening this week?",
        widget=forms.Textarea(attrs={"rows": 2}),
    )
    confirm = forms.BooleanField(
        label="I understand this returns the week to Needs Confirmation."
    )


class EngagementFirstWeekForm(forms.Form):
    """Set the reviewed first expected Monday for an engagement."""

    first_expected_week_start = forms.DateField(
        label="First expected Monday",
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )

    def clean_first_expected_week_start(self):
        d = self.cleaned_data["first_expected_week_start"]
        if d.weekday() != 0:
            raise forms.ValidationError("The first expected week must start on a Monday.")
        return d


class WorkWeekCorrectionForm(forms.Form):
    """Start an auditable correction on a confirmed work week (D-6)."""

    reason = forms.CharField(
        label="Why is this correction needed?",
        widget=forms.Textarea(attrs={"rows": 2, "placeholder": "e.g. 2 hours were not tracked"}),
    )


class DailyEntryForm(forms.Form):
    """M10-006: explicit day-by-day hours for the selected week alone.

    Controls: M10_006_TICKET.md, M10_ROADMAP Â§Daily hours, DEC-WORK-MANUAL-009.
    Mondayâ€“Friday must be stated â€” a blank is refused, an entered 0 is a real
    zero. Saturday and Sunday are optional and default to zero. Each day whose
    hours differ from what is saved needs a category; the note is optional. The
    form describes one week: it never touches the engagement's expected hours,
    the stored baseline or another week, and it never invents a day for a
    weekly-only total (core.daily_entry refuses that).
    """

    def __init__(self, *args, week=None, known_days=None, holidays=None, **kwargs):
        super().__init__(*args, **kwargs)
        from .daily_entry import day_label, week_days
        from .workweeks import STANDARD_WORKDAYS

        self.week = week
        self.known_days = {day: Decimal(value) for day, value in (known_days or {}).items()}
        self.holidays = dict(holidays or {})
        self.entries = []
        self.entered_total = None
        self.day_fields = {}
        if week is None:
            return
        for offset, day in enumerate(week_days(week)):
            weekday = offset < STANDARD_WORKDAYS
            label = day_label(day)
            hours_name = f"hours_{offset}"
            category_name = f"category_{offset}"
            note_name = f"note_{offset}"
            self.day_fields[day] = (hours_name, category_name, note_name)
            initial = self.known_days.get(day)
            self.fields[hours_name] = forms.DecimalField(
                label=f"{label} â€” hours worked",
                required=weekday,
                max_digits=6,
                decimal_places=2,
                min_value=Decimal("0"),
                initial=initial,
                widget=forms.NumberInput(attrs={
                    "step": "0.01", "min": "0", "inputmode": "decimal",
                    "placeholder": "0" if not weekday else "8",
                }),
                error_messages={
                    "required": f"Enter hours for {label}, or 0 if you did not "
                                "work that day. A blank day is not a zero.",
                    "min_value": f"{label} cannot be negative. Enter 0 for a day off.",
                    "invalid": f"{label} needs a decimal hour value such as 7.25.",
                },
                help_text="Hours actually worked that day." if weekday
                else "Optional. Leave blank for no weekend hours.",
            )
            self.fields[category_name] = forms.CharField(
                label=f"{label} â€” reason for any change",
                required=False,
                max_length=200,
                widget=forms.TextInput(attrs={
                    "list": "adjustment-categories",
                    "placeholder": "e.g. Vacation, Sick / Personal, Extra work",
                }),
                help_text="Needed only when this day's hours differ from the saved hours.",
            )
            self.fields[note_name] = forms.CharField(
                label=f"{label} â€” note",
                required=False,
                max_length=2000,
                widget=forms.TextInput(attrs={"placeholder": "Optional"}),
            )
        self.order_fields([name for names in self.day_fields.values() for name in names])

    def rows(self):
        """One display row per service day: date, saved hours and its fields."""
        from .daily_entry import day_label
        from .workweeks import STANDARD_WORKDAYS

        rows = []
        for offset, (day, (hours_name, category_name, note_name)) in enumerate(
                sorted(self.day_fields.items())):
            rows.append({
                "date": day,
                "label": day_label(day),
                "weekday": offset < STANDARD_WORKDAYS,
                "saved": self.known_days.get(day),
                "holiday": self.holidays.get(day, ""),
                "hours": self[hours_name],
                "category": self[category_name],
                "note": self[note_name],
            })
        return rows

    def clean(self):
        data = super().clean()
        if self.week is None:
            raise forms.ValidationError("Day entry needs the week it describes.")
        from .daily_entry import day_label
        from .workweeks import STANDARD_WORKDAYS

        days = sorted(self.day_fields)
        entries = []
        total = Decimal("0")
        for offset, day in enumerate(days):
            hours_name, category_name, note_name = self.day_fields[day]
            hours = data.get(hours_name)
            category = (data.get(category_name) or "").strip()
            note = (data.get(note_name) or "").strip()
            raw = self.data.get(hours_name, "") if self.is_bound else ""
            if isinstance(raw, str) and raw.strip().count(".") == 1 \
                    and len(raw.strip().split(".", 1)[1]) > 2:
                # Never round a day silently: hundredths are what Books stores.
                self.add_error(hours_name, (
                    f"{day_label(day)} is stored to hundredths; give at most "
                    "two decimal places."))
                continue
            if hours is None:
                # A weekend blank means zero. A weekday blank was already
                # refused by the field's own required error.
                if offset >= STANDARD_WORKDAYS:
                    hours = Decimal("0.00")
                else:
                    continue
            hours = hours.quantize(Decimal("0.01"))
            saved = self.known_days.get(day)
            if saved is None:
                self.add_error(hours_name, (
                    f"Books cannot compare {day_label(day)} with the saved week. "
                    "Review the week and try again."))
                continue
            if hours != saved and not category:
                self.add_error(category_name, (
                    f"Give a reason for the change you entered on {day_label(day)}."))
            entries.append({"service_date": day, "hours": hours,
                            "category": category, "note": note})
            total += hours
        if not self.errors:
            self.entries = entries
            self.entered_total = total.quantize(Decimal("0.01"))
        return data


class WeekQuickEditForm(DailyEntryForm):
    """M10-007: the compact seven-day editor for one unconfirmed saved week.

    Controls: M10_007_TICKET.md, M10_ROADMAP Â§Edit week and Â§Owner decisions
    after the prototypes. The day-by-day contract is 006's, unchanged: every
    weekday is stated, a blank is not a zero, weekend hours are optional, each
    changed day carries a category and an optional note, and the entered hours
    are compared with the saved hours rather than added to them. The difference
    is what this editor may do: it has no confirmation intent, and its
    eligibility is narrower than day entry (core.daily_entry
    .quick_edit_block_reason) â€” never-confirmed weeks with known daily hours
    only, rechecked inside the audited command.
    """


# --- M2-003: Purchase reimbursement forms ----------------------------------


class PurchaseCreateForm(forms.ModelForm):
    """Capture a dated client purchase. Dollars in, integer cents out.

    No receipt or category is required before capture (M2_003_TICKET R3).
    """

    amount = forms.DecimalField(
        label="Amount (USD)",
        min_value=Decimal("0.01"),
        max_digits=12,
        decimal_places=2,
        widget=forms.NumberInput(attrs={"step": "0.01", "placeholder": "20.00"}),
    )
    engagement = forms.ModelChoiceField(
        queryset=Engagement.objects.none(),
        required=False,
        label="Engagement (optional)",
    )

    class Meta:
        model = ReimbursablePurchase
        fields = [
            "client",
            "purchase_date",
            "vendor",
            "description",
            "amount",
            "engagement",
            "business_purpose",
            "payment_source_hint",
        ]
        widgets = {
            "purchase_date": forms.DateInput(
                format="%Y-%m-%d", attrs={"type": "date"}
            ),
            "vendor": forms.TextInput(attrs={"placeholder": "e.g. Office Depot"}),
            "description": forms.TextInput(
                attrs={"placeholder": "e.g. Replacement toner cartridge"}
            ),
            "business_purpose": forms.Textarea(attrs={"rows": 2, "placeholder": "Optional"}),
            "payment_source_hint": forms.TextInput(
                attrs={"placeholder": "e.g. Client A corporate card"}
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        client = self.initial.get("client") if self.initial else None
        if not client and self.instance.pk and self.instance.client_id:
            client = Client.objects.filter(pk=self.instance.client_id).first()
        if client:
            self.fields["engagement"].queryset = Engagement.objects.filter(
                client=client
            ).order_by("description")
        self.fields["purchase_date"].widget.attrs["max"] = datetime.date.today().isoformat()

    def clean(self):
        cleaned = super().clean()
        amount = cleaned.get("amount")
        client = cleaned.get("client")
        engagement = cleaned.get("engagement")
        if engagement and client and engagement.client_id != client.id:
            self.add_error("engagement", "This engagement belongs to a different client.")
        if amount is not None:
            try:
                cents = int((amount * 100).to_integral_value())
            except (InvalidOperation, ValueError):
                self.add_error("amount", "Enter a valid dollar amount.")
            else:
                if cents <= 0:
                    self.add_error("amount", "Amount must be greater than zero.")
                cleaned["amount_cents"] = cents
        return cleaned


class ReceiptUploadForm(forms.Form):
    """Upload a receipt file (PDF/JPEG/PNG, max 10 MB)."""

    receipt_file = forms.FileField(
        label="Receipt file",
        help_text="PDF, JPEG, or PNG. Max 10 MB. Stored outside Git; only you can download it after signing in.",
    )

    def clean_receipt_file(self):
        f = self.cleaned_data.get("receipt_file")
        if not f:
            return f
        if f.size > 10 * 1024 * 1024:
            raise forms.ValidationError("File is larger than 10 MB.")
        return f


# --- M2-004: Mileage trip capture -------------------------------------------


class MileageRateForm(forms.ModelForm):
    class Meta:
        from .models import MileageRate
        model = MileageRate
        fields = ["effective", "schedule", "dollars_per_mile"]
        widgets = {"effective": forms.DateInput(attrs={"type": "date"})}
        labels = {"effective": "Effective from (trip date)", "dollars_per_mile": "Custom dollars per mile"}

    def clean(self):
        data = super().clean()
        if data.get("schedule") == "custom":
            if (data.get("dollars_per_mile") or 0) <= 0:
                self.add_error("dollars_per_mile", "Enter a positive rate.")
        elif data.get("dollars_per_mile") is not None:
            self.add_error("dollars_per_mile", "Leave blank unless choosing Custom.")
        return data


class MileageTripForm(forms.ModelForm):
    """Capture a personal vehicle mileage trip (no rate/amount)."""

    class Meta:
        model = MileageTrip
        fields = [
            "client", "engagement", "trip_date",
            "start_location", "destination", "purpose",
            "entered_miles", "odometer_start", "odometer_end",
        ]
        widgets = {
            "trip_date": forms.DateInput(attrs={"type": "date"}),
            "entered_miles": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
            "odometer_start": forms.NumberInput(attrs={"step": "0.1", "placeholder": "optional"}),
            "odometer_end": forms.NumberInput(attrs={"step": "0.1", "placeholder": "optional"}),
        }


# --- M5-001: Expense capture -------------------------------------------------


class ExpenseCaptureForm(forms.ModelForm):
    """Quick expense capture. Dollars in, integer cents out.

    Required at capture (M0_SCOPE.md: "Capture an expense quickly with date,
    vendor/description, amount, and business purpose"): date, a vendor or a
    description, a positive amount, and a nonblank business purpose. Category,
    payment source, funding account, and the receipt may be added later. The
    hidden ``capture_token`` makes a retried submit return the existing capture
    instead of duplicating it; the same token with changed details is refused
    (core.expenses.CaptureConflictError) rather than silently accepted.

    The model field stays blank-tolerant on purpose: captures backfilled from
    older client purchases that never recorded a purpose must remain valid
    records, and they show the missing purpose in their review list.
    """

    capture_token = forms.CharField(widget=forms.HiddenInput(), max_length=64)
    business_purpose = forms.CharField(
        label="Business purpose",
        max_length=500,
        widget=forms.Textarea(
            attrs={"rows": 2, "placeholder": "Required: what this purchase was for the business"}
        ),
    )
    amount = forms.DecimalField(
        label="Amount (USD)",
        min_value=Decimal("0.01"),
        max_digits=12,
        decimal_places=2,
        widget=forms.NumberInput(attrs={"step": "0.01", "placeholder": "20.00"}),
    )
    category = forms.ModelChoiceField(
        queryset=ExpenseCategory.objects.filter(is_active=True),
        required=False,
        label="Category (optional)",
        empty_label="Not chosen yet",
    )
    payment_source = forms.ModelChoiceField(
        queryset=PaymentSource.objects.filter(is_active=True),
        required=False,
        label="Payment source (optional)",
        empty_label="Not chosen yet",
    )
    funding_account = forms.ModelChoiceField(
        queryset=FinancialAccount.objects.filter(is_active=True),
        required=False,
        label="Paid from account (optional)",
        empty_label="Not known yet",
    )

    class Meta:
        model = ExpenseCapture
        fields = [
            "capture_date",
            "vendor",
            "description",
            "amount",
            "business_purpose",
            "category",
            "payment_source",
            "funding_account",
        ]
        widgets = {
            "capture_date": forms.DateInput(
                format="%Y-%m-%d", attrs={"type": "date"}
            ),
            "vendor": forms.TextInput(attrs={"placeholder": "e.g. Office Depot"}),
            "description": forms.TextInput(
                attrs={"placeholder": "e.g. Replacement toner cartridge"}
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["capture_date"].widget.attrs["max"] = datetime.date.today().isoformat()

    def clean(self):
        cleaned = super().clean()
        vendor = (cleaned.get("vendor") or "").strip()
        description = (cleaned.get("description") or "").strip()
        if not vendor and not description:
            self.add_error("description", "Enter a vendor or a description.")
        # Whitespace-only purpose: CharField already rejects a blank one, so
        # this only catches a value that looked filled but carries no content.
        if "business_purpose" in cleaned and not (cleaned["business_purpose"] or "").strip():
            self.add_error(
                "business_purpose",
                "Enter a business purpose: what this purchase was for the business.",
            )
        amount = cleaned.get("amount")
        if amount is not None:
            try:
                cents = int((amount * 100).to_integral_value())
            except (InvalidOperation, ValueError):
                self.add_error("amount", "Enter a valid dollar amount.")
            else:
                if cents <= 0:
                    self.add_error("amount", "Amount must be greater than zero.")
                cleaned["amount_cents"] = cents
        return cleaned
