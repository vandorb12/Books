"""M1 business-skeleton records (configuration only — no invoicing or ledger).

Controlling documents: M1_TICKET.md, M0_SCOPE.md, M0_CHART_OF_ACCOUNTS.md,
M0_DOMAIN_MODEL.md (structural sketch), M0_TECHNICAL_PLAN.md (integer minor
units for money). MILESTONES.md M1 boundary: no invoicing or ledger posting.
"""

import datetime
import time
import uuid
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, models, transaction
from django.db.models import Q
from django.utils import timezone

# --- Shared choice sets -----------------------------------------------------

PAYMENT_TERM_DUE_ON_RECEIPT = "due_on_receipt"
PAYMENT_TERM_NET_7 = "net_7"
PAYMENT_TERM_NET_15 = "net_15"
PAYMENT_TERM_NET_30 = "net_30"
PAYMENT_TERM_NET_45 = "net_45"
PAYMENT_TERM_NET_60 = "net_60"
PAYMENT_TERM_NET_90 = "net_90"
PAYMENT_TERM_EOM = "eom"
PAYMENT_TERM_CUSTOM = "custom"

# Presets from M0_SCOPE.md (DEC-BILL-TERM-001). "custom" means the owner picks
# the actual due date per invoice; the date is stored at finalization (M2).
PAYMENT_TERM_CHOICES = [
    (PAYMENT_TERM_DUE_ON_RECEIPT, "Due on receipt"),
    (PAYMENT_TERM_NET_7, "Net 7"),
    (PAYMENT_TERM_NET_15, "Net 15"),
    (PAYMENT_TERM_NET_30, "Net 30"),
    (PAYMENT_TERM_NET_45, "Net 45"),
    (PAYMENT_TERM_NET_60, "Net 60"),
    (PAYMENT_TERM_NET_90, "Net 90"),
    (PAYMENT_TERM_EOM, "End of month"),
    (PAYMENT_TERM_CUSTOM, "Custom date (chosen per invoice)"),
]
PAYMENT_TERM_DEFAULT = PAYMENT_TERM_NET_15  # Net 15 business default (LOCKED)

WEEKDAY_MONDAY = "mon"
WEEKDAY_TUESDAY = "tue"
WEEKDAY_WEDNESDAY = "wed"
WEEKDAY_THURSDAY = "thu"
WEEKDAY_FRIDAY = "fri"
WEEKDAY_SATURDAY = "sat"
WEEKDAY_SUNDAY = "sun"
WEEKDAY_CHOICES = [
    (WEEKDAY_MONDAY, "Monday"),
    (WEEKDAY_TUESDAY, "Tuesday"),
    (WEEKDAY_WEDNESDAY, "Wednesday"),
    (WEEKDAY_THURSDAY, "Thursday"),
    (WEEKDAY_FRIDAY, "Friday"),
    (WEEKDAY_SATURDAY, "Saturday"),
    (WEEKDAY_SUNDAY, "Sunday"),
]
WEEKDAY_DEFAULT = WEEKDAY_FRIDAY  # Friday-evening default (DEC-WORK-001..006)

# v1 is USD-only configuration (M1 ticket: "currency (USD in v1)"; M0 keeps
# imported non-USD items in Needs Review, but M1 configuration records are
# USD). Non-USD support is a deliberate later change, not a configuration
# option.
CURRENCY_USD = "USD"
CURRENCY_CHOICES = [(CURRENCY_USD, "US dollar (USD)")]

OWNERSHIP_BUSINESS = "business"
OWNERSHIP_PERSONAL = "personal"
OWNERSHIP_OTHER = "other"
OWNERSHIP_CHOICES = [
    (OWNERSHIP_BUSINESS, "Business"),
    (OWNERSHIP_PERSONAL, "Personal"),
    (OWNERSHIP_OTHER, "Other (cash, etc.)"),
]


class Timestamped(models.Model):
    """created/updated metadata for configuration records."""

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


# --- Organization ------------------------------------------------------------


def last_completed_month():
    return (timezone.localdate().replace(day=1) - datetime.timedelta(days=1)).replace(day=1)


class Business(Timestamped):
    """Single-owner business settings (M0 domain model: Business/Setting).

    v1 is a single-company installation (DEC-SEC-001): exactly one Business
    record. A second record is rejected at the model layer (F-4); the web UI
    only ever edits the existing record.
    """

    name = models.CharField(max_length=200)
    postal_address = models.TextField(blank=True, verbose_name="Business mailing address", help_text="Shown in the From block on invoices.")
    phone = models.CharField(max_length=40, blank=True, verbose_name="Business contact phone", help_text="Shown in the From block on invoices.")
    contact_details = models.TextField(blank=True, help_text="Other contact details to show on invoices.")
    payment_to = models.TextField(blank=True, help_text="Payment instructions shown on invoices. Keep sensitive account details out of test data.")
    currency = models.CharField(
        max_length=3, choices=CURRENCY_CHOICES, default=CURRENCY_USD
    )  # v1: USD only

    def save(self, *args, **kwargs):
        if self.pk is None and Business.objects.exists():
            raise ValidationError(
                "A business settings record already exists. v1 is a "
                "single-company installation (DEC-SEC-001): edit the existing "
                "record instead of creating a second one."
            )
        super().save(*args, **kwargs)

    default_payment_term = models.CharField(
        max_length=32, choices=PAYMENT_TERM_CHOICES, default=PAYMENT_TERM_DEFAULT
    )
    # Optional reviewed late-payment wording (DEC-TERM-002); empty = omitted.
    # No automatic late-fee calculation in v1.
    late_payment_wording = models.TextField(blank=True)

    # Confirmation schedule (DEC-WORK: Friday-evening default, configurable).
    confirmation_weekday = models.CharField(
        max_length=3, choices=WEEKDAY_CHOICES, default=WEEKDAY_DEFAULT
    )
    confirmation_time = models.TimeField(default=datetime.time(18, 0))
    followup_weekday = models.CharField(max_length=3, choices=WEEKDAY_CHOICES, default=WEEKDAY_MONDAY)
    followup_time = models.TimeField(default=datetime.time(9, 0))
    billing_cadence = models.CharField(max_length=7, default="weekly",
        choices=[("weekly", "Monday at 9 a.m."), ("monthly", "First of the month at 9 a.m.")])
    review_from = models.DateField(default=last_completed_month)
    confirmation_due_through = models.DateField(null=True, editable=False)

    class Meta:
        verbose_name_plural = "businesses"

    def __str__(self):
        return self.name


class Client(Timestamped):
    """Client. v1 launches with one current client; many later."""

    name = models.CharField(max_length=200)
    email = models.EmailField(blank=True)
    postal_address = models.TextField(blank=True, verbose_name="Client billing address", help_text="Shown in the Bill To block on invoices.")
    phone = models.CharField(max_length=40, blank=True, verbose_name="Client contact phone", help_text="Shown in the Bill To block on invoices.")
    contact_details = models.TextField(blank=True, help_text="Other billing contact details shown on invoices.")
    # Blank = inherit business default (DEC-BILL-TERM-001).
    default_payment_term = models.CharField(
        max_length=32, choices=PAYMENT_TERM_CHOICES, blank=True
    )
    # Blank = inherit business wording (DEC-TERM-002).
    late_payment_wording = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class Service(Timestamped):
    """Reusable service name; engagements keep their own description snapshot."""

    name = models.CharField(max_length=300, unique=True)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class Engagement(Timestamped):
    """A client engagement with its billing description and expected week.

    Service is a reusable menu choice. The engagement description is its
    client-specific snapshot and does not change when a service is renamed.
    """

    client = models.ForeignKey(Client, on_delete=models.PROTECT, related_name="engagements")
    service = models.ForeignKey(
        Service, on_delete=models.PROTECT, related_name="engagements", null=True
    )
    description = models.CharField(max_length=300)
    expected_weekly_hours = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal("40"))
    # Optional engagement-level defaults (M0_INVOICE_CONTRACT.md "Terms and due
    # dates": precedence is invoice override -> engagement default -> client
    # default -> business default). Blank = inherit the client default.
    default_payment_term = models.CharField(
        max_length=32, choices=PAYMENT_TERM_CHOICES, blank=True
    )
    # Blank = inherit the client late-payment wording (DEC-TERM-002).
    late_payment_wording = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    # M2-001 D-7: reviewed first expected Monday; unset = prompt for setup.
    first_expected_week_start = models.DateField(null=True, blank=True)

    def __str__(self):
        return f"{self.client.name} — {self.description}"


class EffectiveRate(models.Model):
    """Engagement hourly rate with an effective date.

    Corrections append a replacement linked to the original; source date and
    amounts never change. Future invoices select current rates and snapshot the
    selected rate so historical billing is not silently repriced.

    M10-004A (DEC-WORK-RATE-005): a version may also store a fixed
    Saturday/Sunday hourly amount alongside the regular one. Blank means
    weekend service dates use the regular amount. No automatic multiplier.
    """

    engagement = models.ForeignKey(Engagement, on_delete=models.PROTECT, related_name="rates")
    effective_from = models.DateField()
    # Integer minor units (cents). Never binary floating point (technical plan).
    hourly_cents = models.PositiveBigIntegerField()
    # Optional Saturday/Sunday hourly amount in cents (DEC-WORK-RATE-005).
    # Blank = weekend service dates bill at hourly_cents. When set it must be
    # positive, at model and database level, and it is as immutable as
    # hourly_cents: change it only through a corrected replacement version.
    weekend_hourly_cents = models.PositiveBigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    is_current = models.BooleanField(default=True)
    supersedes = models.OneToOneField(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="replacement"
    )
    correction_reason = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["engagement", "effective_from"],
                condition=Q(is_current=True),
                name="unique_current_rate_effective_from_per_engagement",
            ),
            models.CheckConstraint(
                condition=Q(weekend_hourly_cents__isnull=True)
                | Q(weekend_hourly_cents__gt=0),
                name="effective_rate_weekend_amount_positive_when_set",
            ),
        ]
        ordering = ["effective_from"]

    def save(self, *args, **kwargs):
        if self.pk:
            original = type(self).objects.get(pk=self.pk)
            if (
                self.engagement_id != original.engagement_id
                or self.effective_from != original.effective_from
                or self.hourly_cents != original.hourly_cents
                or self.weekend_hourly_cents != original.weekend_hourly_cents
                or self.supersedes_id != original.supersedes_id
                or self.correction_reason != original.correction_reason
            ):
                raise ValidationError("Saved rate facts cannot be edited; use Correct rate.")
            if original.is_current is False and self.is_current is True:
                raise ValidationError("A superseded rate cannot become current again.")
        super().save(*args, **kwargs)

    def clean(self):
        super().clean()
        if self.weekend_hourly_cents is not None and self.weekend_hourly_cents <= 0:
            raise ValidationError(
                {
                    "weekend_hourly_cents": (
                        "Enter a weekend rate greater than zero or leave it blank "
                        "to use the regular rate."
                    )
                }
            )

    def __str__(self):
        label = f"${self.hourly_cents // 100}.{self.hourly_cents % 100:02d} from {self.effective_from}"
        if self.weekend_hourly_cents is not None:
            amount = self.weekend_hourly_cents
            label += f" (weekends ${amount // 100}.{amount % 100:02d})"
        return label

    def hourly_cents_on(self, service_date):
        """Cents this selected version bills for one actual service date.

        Saturday and Sunday use the weekend amount when one is set; blank
        means the regular amount, and Monday returns to regular pricing
        (DEC-WORK-RATE-005). No automatic multiplier. A missing service date
        returns None explicitly: undated work must be allocated to rates by
        explicit review, never guessed from a weekly total (DEC-WORK-RATE-004).
        """
        if service_date is None:
            return None
        if service_date.weekday() in (5, 6) and self.weekend_hourly_cents is not None:
            return self.weekend_hourly_cents
        return self.hourly_cents


# --- Configurable references -------------------------------------------------


class ExpenseCategory(Timestamped):
    """Broad expense bucket (M0_CHART_OF_ACCOUNTS.md, DEC-COA-001–021).

    Deactivate without erasing history; never hard-delete from the UI.
    Internal categories do not decide tax deductibility.
    """

    name = models.CharField(max_length=200, unique=True)
    is_active = models.BooleanField(default=True)

    # Starter buckets locked at category level by DEC-COA-001–021; seeded by
    # the 0002 data migration and editable (add/deactivate) afterwards.
    STARTER_NAMES = [
        "Supplies & Small Equipment",
        "Software & Online Services",
        "Professional Certifications & Dues",
        "Education & Training",
        "Travel",
        "Vehicle / Transportation",
        "Internet & Communications",
        "Home Office / Utilities",
        "Professional Services",
        "Insurance",
        "Banking & Payment Fees",
        "Office / Administrative",
        "Other / Needs Review",
    ]

    def __str__(self):
        return self.name


class PaymentSource(Timestamped):
    """Named quick-capture payment reference (DEC-EXP-001–003).

    `ownership` is a configuration hint (D-7) used later by M5 posting rules;
    it is not itself a posting decision. Distinct from FinancialAccount,
    which is a tracked real account with a register (M6).
    """

    name = models.CharField(max_length=200)
    ownership = models.CharField(max_length=16, choices=OWNERSHIP_CHOICES, default=OWNERSHIP_OTHER)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


# --- Banking -----------------------------------------------------------------


ACCOUNT_TYPE_CHECKING = "checking"
ACCOUNT_TYPE_SAVINGS = "savings"
ACCOUNT_TYPE_CREDIT_CARD = "credit_card"
ACCOUNT_TYPE_OTHER = "other"
ACCOUNT_TYPE_CHOICES = [
    (ACCOUNT_TYPE_CHECKING, "Checking"),
    (ACCOUNT_TYPE_SAVINGS, "Savings"),
    (ACCOUNT_TYPE_CREDIT_CARD, "Credit card"),
    (ACCOUNT_TYPE_OTHER, "Other"),
]

ACCOUNT_OWNERSHIP_CHOICES = [
    (OWNERSHIP_BUSINESS, "Business"),
    (OWNERSHIP_PERSONAL, "Personal"),
]


class FinancialAccount(Timestamped):
    """Definition of a real tracked bank/card account (M0 domain model).

    Each actual card is a separate tracked account (DEC-CUT-002). Statement
    checkpoints, import profiles, and registers belong to M6; M1 stores the
    definition only. No balance fields here.
    """

    name = models.CharField(max_length=200)
    account_type = models.CharField(max_length=16, choices=ACCOUNT_TYPE_CHOICES)
    ownership = models.CharField(max_length=16, choices=ACCOUNT_OWNERSHIP_CHOICES)
    institution = models.CharField(max_length=200, blank=True)
    last4 = models.CharField(max_length=4, blank=True)
    currency = models.CharField(
        max_length=3, choices=CURRENCY_CHOICES, default=CURRENCY_USD
    )  # v1: USD only
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


# --- M2: Work weeks (M2-001) ------------------------------------------------
# Controlling documents: M2_TICKET.md, M0_SCOPE.md (Work and billing — LOCKED),
# M0_INVOICE_CONTRACT.md (Rates and weekly work), M0_DOMAIN_MODEL.md (Work
# records, structural sketch), DECISIONS.md (DEC-WORK-001–006,
# DEC-WORK-CALENDAR-001, DEC-WORK-STATE-001).
# Boundary: no invoice, PDF, purchase, trip, or posting code in this slice.

WORK_WEEK_NEEDS_CONFIRMATION = "needs_confirmation"
WORK_WEEK_CONFIRMED = "confirmed"
WORK_WEEK_SKIPPED = "skipped"
WORK_WEEK_STATUS_CHOICES = [
    (WORK_WEEK_NEEDS_CONFIRMATION, "Needs confirmation"),
    (WORK_WEEK_CONFIRMED, "Confirmed"),
    (WORK_WEEK_SKIPPED, "Skipped"),
]

EVENT_CONFIRM = "confirm"
EVENT_SKIP = "skip"
EVENT_REOPEN = "reopen"
EVENT_CORRECTION_START = "correction_start"
EVENT_RECONFIRM = "reconfirm"
EVENT_ACTIONS = [
    (EVENT_CONFIRM, "Confirmed"),
    (EVENT_SKIP, "Skipped"),
    (EVENT_REOPEN, "Reopened"),
    (EVENT_CORRECTION_START, "Correction started"),
    (EVENT_RECONFIRM, "Reconfirmed"),
]


class WorkWeek(models.Model):
    """One Monday–Friday service week for an engagement.

    baseline_hours is a snapshot of engagement.expected_weekly_hours at
    creation time (D-5); it does not change if the engagement is later edited.
    Effective hours = baseline_hours + sum(WorkAdjustment.hours).
    Confirmation is the atomic billable-work unit (M0).
    """

    engagement = models.ForeignKey(
        Engagement, on_delete=models.PROTECT, related_name="work_weeks"
    )
    service_start_date = models.DateField()
    service_end_date = models.DateField()
    baseline_hours = models.DecimalField(max_digits=6, decimal_places=2)
    status = models.CharField(
        max_length=20, choices=WORK_WEEK_STATUS_CHOICES,
        default=WORK_WEEK_NEEDS_CONFIRMATION,
    )
    confirmed_at = models.DateTimeField(null=True, blank=True)
    # M10-001 (M10_001_TICKET.md, PERMISSIONS.md enforcement rule 2): the
    # optimistic concurrency revision of this saved week. It starts at 1 and
    # advances exactly once per accepted week-change command through
    # core.week_changes.execute_week_change. Positive (never 0) so a claimed
    # revision is unambiguous.
    revision = models.PositiveIntegerField(
        default=1,
        help_text="Which accepted edit of this week stands now, counting from "
                  "one. Each accepted week-change command advances it exactly "
                  "once; a stale edit is refused.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["engagement", "service_start_date"],
                name="unique_workweek_per_engagement_per_start",
            ),
            models.CheckConstraint(
                check=models.Q(revision__gt=0),
                name="workweek_revision_positive",
            ),
        ]
        ordering = ["-service_start_date"]

    def __str__(self):
        return (
            f"{self.engagement.client.name} "
            f"{self.service_start_date}–{self.service_end_date}"
        )

    @property
    def adjustment_total(self):
        from django.db.models import Sum

        if hasattr(self, "queue_adjustments"):
            return sum((a.hours for a in self.queue_adjustments), Decimal("0"))
        result = self.adjustments.aggregate(s=Sum("hours"))
        total = result.get("s")
        return total if total is not None else Decimal("0")

    @property
    def effective_hours(self):
        return self.baseline_hours + self.adjustment_total

    def clean(self):
        super().clean()
        if self.service_start_date and self.service_end_date:
            if self.service_end_date < self.service_start_date:
                raise ValidationError(
                    "service_end_date must be on or after service_start_date."
                )
            span = (self.service_end_date - self.service_start_date).days
            # A week is one billable identity: Monday to Friday (the shape every
            # existing artifact keeps) or Monday to Sunday (M10-004 new weeks).
            # Anything else would silently widen or shorten a stored span.
            if span not in (4, 6):
                raise ValidationError(
                    "A work week ends on its Friday or its Sunday. "
                    f"{self.service_start_date} to {self.service_end_date} is neither."
                )
        if self.baseline_hours is not None and self.baseline_hours < 0:
            raise ValidationError("baseline_hours must be nonnegative.")


class WorkAdjustment(models.Model):
    """A signed adjustment to a work week, dated when the day is known.

    Preserved individually even if they cancel out (M0: \"signed adjustments
    preserve date, category, hours, and optional note even if they cancel
    out\"). service_date must fall within the parent week's range when present.

    service_date is nullable only for an audited correction that records a
    real signed hour change with no known service day
    (DEC-WORK-CORRECTION-006): such a change no longer manufactures the
    week's Monday. Ordinary work entry always names a day (enforced in
    core.workweeks.add_adjustment and the entry form). No existing row is
    re-dated and nothing is backfilled.
    """

    work_week = models.ForeignKey(
        WorkWeek, on_delete=models.CASCADE, related_name="adjustments"
    )
    service_date = models.DateField(
        null=True,
        blank=True,
        help_text=(
            "The service day this signed adjustment applies to. Required for "
            "ordinary work entry. Left empty only by an audited correction "
            "that records a real hour change with no known service day."
        ),
    )
    # Explicit price evidence for an undated, unbilled correction. The
    # immutable rate version and category survive later rate corrections.
    reviewed_rate = models.ForeignKey(EffectiveRate, null=True, blank=True, on_delete=models.PROTECT)
    reviewed_weekend = models.BooleanField(default=False)
    category = models.CharField(max_length=200)
    hours = models.DecimalField(max_digits=6, decimal_places=2)
    note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["service_date", "created_at"]

    @property
    def reviewed_cents(self):
        if not self.reviewed_rate_id:
            return None
        return self.reviewed_rate.weekend_hourly_cents if self.reviewed_weekend else self.reviewed_rate.hourly_cents

    def __str__(self):
        when = str(self.service_date) if self.service_date else "undated"
        return f"{when} {self.category} {self.hours:+.2f} h"

    def clean(self):
        super().clean()
        ww = self.work_week
        if ww and self.service_date:
            if (
                self.service_date < ww.service_start_date
                or self.service_date > ww.service_end_date
            ):
                raise ValidationError(
                    f"Service date {self.service_date} is outside the week "
                    f"{ww.service_start_date}–{ww.service_end_date}."
                )


class WorkWeekEvent(models.Model):
    """Immutable audit event for work-week state transitions.

    Records who/when/why for confirmation, skip, reopen, correction start,
    and reconfirmation. No silent status overwrite (AGENTS.md rule 5).
    """

    work_week = models.ForeignKey(
        WorkWeek, on_delete=models.CASCADE, related_name="events"
    )
    action = models.CharField(max_length=30, choices=EVENT_ACTIONS)
    actor = models.CharField(max_length=150)
    timestamp = models.DateTimeField(auto_now_add=True)
    old_status = models.CharField(max_length=20, blank=True)
    new_status = models.CharField(max_length=20, blank=True)
    old_effective_hours = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True
    )
    new_effective_hours = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True
    )
    reason = models.TextField(blank=True)

    class Meta:
        ordering = ["timestamp"]

    def __str__(self):
        return f"{self.timestamp:%Y-%m-%d %H:%M} {self.action} by {self.actor}"


# --- M2-002: Invoice drafts -------------------------------------------------
# Controlling documents: M2_002_TICKET.md, M0_INVOICE_CONTRACT.md (Draft,
# Rates and weekly work, Terms and due dates), M0_TECHNICAL_PLAN.md (integer
# cents), DECISIONS.md (DEC-RATE-002, DEC-BILL-TERM-001, DEC-TERM-002).
# Boundary: no issued number, PDF, purchase/mileage lines, Bill.com,
# payment/credit, ledger posting, invoice correction, tax treatment.

INVOICE_STATUS_DRAFT = "draft"
INVOICE_STATUS_FINALIZED = "finalized"
INVOICE_STATUS_SUBMITTED = "submitted"
INVOICE_STATUS_VOID = "void"
INVOICE_STATUS_CHOICES = [
    (INVOICE_STATUS_DRAFT, "Draft"),
    (INVOICE_STATUS_FINALIZED, "Finalized"),
    (INVOICE_STATUS_SUBMITTED, "Submitted"),
    (INVOICE_STATUS_VOID, "Void"),
]


class Invoice(Timestamped):
    """An invoice belonging to one client.

    M2-002: draft status only (create, edit, abandon), term override, D4 review.
    M2-005 adds: number, due_date, PDF, submitted marker.
    M2-006 adds: correction/replacement paths.
    """

    client = models.ForeignKey(
        Client, on_delete=models.PROTECT, related_name="invoices"
    )
    status = models.CharField(
        max_length=20, choices=INVOICE_STATUS_CHOICES, default=INVOICE_STATUS_DRAFT
    )
    # D5: invoice-level payment-term override (blank = inherit engagement/client/business)
    payment_term_override = models.CharField(
        max_length=32, choices=PAYMENT_TERM_CHOICES, blank=True
    )
    # Empty override inherits defaults; omit takes precedence over both.
    late_wording_override = models.TextField(blank=True)
    # D5: explicit Omit late wording (suppresses inherited text)
    omit_late_wording = models.BooleanField(default=False)
    # D4: owner acknowledged stale-rate review
    rate_review_acknowledged_at = models.DateTimeField(null=True, blank=True)

    # M2-005: Finalization fields
    number = models.CharField(max_length=20, blank=True, null=True, default=None)
    issue_date = models.DateField(null=True, blank=True)
    due_date = models.DateField(null=True, blank=True)
    # M2 PDF deadline gate (M2_M3_CLOSEOUT.md): provenance that the owner
    # explicitly confirmed a payment deadline that does not match the saved
    # payment-term wording. When true, customer-facing issued PDFs show the
    # explicit due date as the payment deadline and omit the conflicting saved
    # Net wording. Saved terms, dates, snapshot and audit history are unchanged.
    due_date_override = models.BooleanField(default=False)
    finalized_at = models.DateTimeField(null=True, blank=True)
    # Frozen snapshot (immutable after finalization)
    frozen_service_cents = models.PositiveBigIntegerField(null=True, blank=True)
    frozen_reimbursements_cents = models.PositiveBigIntegerField(null=True, blank=True)
    frozen_total_cents = models.PositiveBigIntegerField(null=True, blank=True)
    frozen_terms = models.TextField(blank=True)
    frozen_late_wording = models.TextField(blank=True)
    document_snapshot = models.JSONField(default=dict, blank=True)
    # M2-005: Manual submission marker
    submission_date = models.DateTimeField(null=True, blank=True)
    submission_reference = models.CharField(max_length=500, blank=True)
    submitted_pdf_version = models.PositiveIntegerField(null=True, blank=True)
    # M2-006: Correction/replacement linkage
    replacement_for = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="replacements",
    )
    correction_reason = models.TextField(blank=True)
    retracted_at = models.DateTimeField(null=True, blank=True)
    retraction_reference = models.CharField(max_length=500, blank=True)
    retraction_evidence = models.TextField(blank=True)
    abandoned_at = models.DateTimeField(null=True, blank=True)
    # Second-round finding 2 (F2): once a submitted invoice is replaced by the
    # linked replacement draft, it becomes historical/inactive for ACTIVE
    # OPERATIONAL receivables. The flag points to the replacement and keeps the
    # original's source work/purchases/trips RESERVED against the correction
    # chain (never released into the general unbilled pool) while excluding its
    # frozen totals from active-receivable summaries. The original invoice row,
    # number, PDF versions and retraction evidence are all preserved.
    superseded_by = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="supersedes",
    )

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["number"],
                condition=Q(number__isnull=False),
                name="unique_invoice_number",
            ),
        ]

    def __str__(self):
        if self.number:
            return f"{self.number} — {self.client.name} ({self.status})"
        return f"{self.client.name} invoice #{self.id} ({self.status})"

    @property
    def service_cents(self):
        """Sum of current service line cents (work-week allocations only)."""
        from django.db.models import Sum

        result = self.allocations.aggregate(
            total=Sum("segments__line_cents", filter=None)
        ) if False else None
        # Only sum current segments
        total = 0
        for alloc in self.allocations.all():
            total += alloc.line_total_cents
        return total

    @property
    def reimbursements_cents(self):
        """Sum of purchase allocation snapshots."""
        from django.db.models import Sum

        result = self.purchase_allocations.aggregate(total=Sum("amount_cents_snapshot"))
        return result["total"] or 0

    @property
    def mileage_summary(self):
        from .mileage import summarize_mileage
        return summarize_mileage([{"miles": str(a.entered_miles_snapshot), **a.pricing}
                                  for a in self.mileage_allocations.all()])

    @property
    def total_cents(self):
        """Service, purchases and explicitly priced mileage only.
        """
        return self.service_cents + self.reimbursements_cents + self.mileage_summary["mileage_cents"]


class InvoiceRevision(Timestamped):
    """Owner-reviewed proposal; issued content changes only on confirmation."""
    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="revisions")
    status = models.CharField(max_length=20, default="pending")
    base_signature = models.CharField(max_length=64)
    proposed_snapshot = models.JSONField(default=dict)
    before_snapshot = models.JSONField(default=dict)
    reason = models.TextField()
    actor = models.CharField(max_length=150)
    unsent_confirmed = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["invoice"], condition=Q(status="pending"),
            name="one_pending_invoice_revision")]


class InvoiceSourceChange(models.Model):
    revision = models.ForeignKey(InvoiceRevision, on_delete=models.PROTECT, related_name="source_changes")
    kind = models.CharField(max_length=20)
    source_id = models.PositiveBigIntegerField()
    before = models.JSONField()
    after = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)


class RetractionRepairAudit(models.Model):
    """Audited correction of an already-invalid saved external retraction.

    Owner remediation 2026-10-11: old retraction evidence that precedes the
    invoice's issue date or recorded submission is preserved, never silently
    rewritten. An explicit owner repair appends this row (original + corrected
    evidence, reason, actor, time) and is the only way the corrected evidence
    becomes usable. The original invoice row, its number/PDFs, its linked
    replacement draft and reservations stay intact; no second successor is
    created.
    """

    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="retraction_repairs")
    original_retracted_at = models.DateTimeField()
    original_reference = models.CharField(max_length=500, blank=True)
    corrected_retracted_at = models.DateTimeField()
    corrected_reference = models.CharField(max_length=500, blank=True)
    reason = models.TextField()
    actor = models.CharField(max_length=150)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return (
            f"Retraction repair on invoice {self.invoice_id}: "
            f"{self.original_retracted_at} -> {self.corrected_retracted_at}"
        )


class InvoiceWorkAllocation(Timestamped):
    """Links an invoice to one confirmed positive-hour work week.

    A work week can be allocated to exactly one invoice (draft, finalized,
    or submitted). Abandoning a draft deletes its allocations, releasing the
    week. Finalized/submitted allocations are not released by draft actions.
    """

    is_active = models.BooleanField(default=True)

    invoice = models.ForeignKey(
        Invoice, on_delete=models.CASCADE, related_name="allocations"
    )
    work_week = models.ForeignKey(
        WorkWeek, on_delete=models.PROTECT, related_name="allocations"
    )
    description_snapshot = models.CharField(max_length=500)
    # Include zero-hour options so a later boundary cannot masquerade as
    # a price the owner reviewed and deliberately left unused.
    reviewed_prices = models.JSONField(default=list, blank=True, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["invoice", "work_week"], name="invoice_work_week_once"),
            models.UniqueConstraint(
                fields=["work_week"],
                name="unique_workweek_allocation",
                condition=Q(is_active=True),
            ),
        ]
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.invoice.client.name} / {self.work_week.service_start_date}"

    @property
    def line_total_cents(self):
        """Sum of current rate segment line_cents for this allocation."""
        from django.db.models import Sum

        result = self.segments.filter(is_current=True).aggregate(total=Sum("line_cents"))
        return result["total"] or 0

    @property
    def total_hours(self):
        """Sum of current rate segment allocated_hours for this allocation."""
        from django.db.models import Sum

        result = self.segments.filter(is_current=True).aggregate(total=Sum("allocated_hours"))
        return result["total"] or Decimal("0")


class InvoiceRateSegment(models.Model):
    """One rate allocation within a work-week line.

    Snapshots the rate ID, cents/hour, allocated hours, and computed cents.
    If the rate is later corrected, the segment remains inspectable; the
    draft is flagged for explicit rate review.
    """

    allocation = models.ForeignKey(
        InvoiceWorkAllocation, on_delete=models.CASCADE, related_name="segments"
    )
    rate = models.ForeignKey(
        EffectiveRate, on_delete=models.PROTECT, related_name="segments"
    )
    day_kind = models.CharField(max_length=7, default="regular",
                                choices=[("regular", "Regular"), ("weekend", "Weekend")])
    hourly_cents = models.PositiveBigIntegerField()
    allocated_hours = models.DecimalField(max_digits=6, decimal_places=2)
    line_cents = models.BigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    is_current = models.BooleanField(default=True)

    class Meta:
        ordering = ["created_at"]

    def _is_issued_invoice(self) -> bool:
        """True when this segment's invoice has been finalized/issued.

        A freshly-created segment (pk is None) belongs to a draft being built,
        so the guard only applies once it already exists on an issued invoice.
        """
        if self.pk is None:
            return False
        try:
            inv = self.allocation.invoice
        except InvoiceWorkAllocation.DoesNotExist:
            return False
        return inv.status in (INVOICE_STATUS_FINALIZED, INVOICE_STATUS_SUBMITTED)

    def save(self, *args, **kwargs):
        """Guard: an ISSUED invoice's segments cannot be silently edited.

        Second-round review finding 4: once an invoice is finalized/submitted,
        its rate segments are a frozen snapshot. Changing them must go through
        the guided correction path (core.corrections.apply_work_correction),
        which re-derives segments from the corrected confirmed week and emits
        a new PDF version with a before/after diff — not an in-place .save().

        The guided path sets ``_allow_direct_save`` on the instance to bypass
        this check (it still audits + supersedes rows explicitly). Ordinary
        ORM .save() calls from tests/views are blocked.
        """
        if self.pk is not None and getattr(self, "_allow_direct_save", False) is False:
            fresh = type(self).objects.filter(pk=self.pk).first()
            if fresh is not None and self._is_issued_invoice():
                mutated = (
                    (fresh.allocated_hours != self.allocated_hours)
                    or (fresh.line_cents != self.line_cents)
                    or (fresh.hourly_cents != self.hourly_cents)
                    or (fresh.day_kind != self.day_kind)
                    or (fresh.rate_id != self.rate_id)
                    or (bool(fresh.is_current) != bool(self.is_current))
                )
                if mutated:
                    raise ValidationError(
                        "This rate segment belongs to an issued invoice and "
                        "cannot be edited directly. Use the guided correction "
                        "path on the invoice instead."
                    )
        super().save(*args, **kwargs)

    def __str__(self):
        return (
            f"{self.allocated_hours}h @ ${self.hourly_cents // 100}."
            f"{self.hourly_cents % 100:02d} = ${self.line_cents // 100}."
            f"{self.line_cents % 100:02d}"
        )


# --- M2-003: Purchase reimbursements ----------------------------------------
# Controlling documents: M2_003_TICKET.md, M0_SCOPE.md (Expenses),
# M0_INVOICE_CONTRACT.md (Draft), M0_TECHNICAL_PLAN.md (protected storage,
# source hashes), DECISIONS.md (DEC-BILL-REIMB-001).
# Boundary: no ledger posting, no bank CSV, no Bill.com API, no tax.


class ReimbursablePurchase(Timestamped):
    """A dated client purchase captured for reimbursement.

    Stable source ID. Manual capture does not post a ledger event.
    The same purchase may not appear on two active invoice drafts/final
    invoices. Amount is integer cents; zero/negative rejected.
    """

    client = models.ForeignKey(
        Client, on_delete=models.PROTECT, related_name="purchases"
    )
    engagement = models.ForeignKey(
        Engagement, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="purchases",
    )
    purchase_date = models.DateField()
    vendor = models.CharField(max_length=300, blank=True)
    description = models.CharField(max_length=500)
    amount_cents = models.PositiveBigIntegerField()
    business_purpose = models.CharField(max_length=500, blank=True)
    payment_source_hint = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["-purchase_date", "-created_at"]

    def __str__(self):
        return f"{self.client.name} {self.purchase_date} ${self.amount_cents // 100}.{self.amount_cents % 100:02d} {self.description[:30]}"

    def clean(self):
        super().clean()
        if self.amount_cents is not None and self.amount_cents <= 0:
            raise ValidationError("Purchase amount must be positive.")

    @property
    def billing_status(self):
        """unbilled / draft / finalized — derived from allocations."""
        allocs = list(self.allocations.all())
        if not allocs:
            return "unbilled"
        statuses = {a.invoice.status for a in allocs}
        if INVOICE_STATUS_FINALIZED in statuses or INVOICE_STATUS_SUBMITTED in statuses:
            return "finalized"
        return "draft"

    @property
    def current_receipt(self):
        """The current (active) receipt for this purchase, or None."""
        return self.receipts.filter(is_current=True).first()


class PurchaseAllocation(models.Model):
    """Links a purchase to an invoice (draft or final).

    A purchase can be allocated to exactly one invoice at a time.
    Abandoning a draft deletes its allocations, releasing the purchase.
    """

    is_active = models.BooleanField(default=True)

    invoice = models.ForeignKey(
        Invoice, on_delete=models.CASCADE, related_name="purchase_allocations"
    )
    purchase = models.ForeignKey(
        ReimbursablePurchase, on_delete=models.PROTECT, related_name="allocations"
    )
    amount_cents_snapshot = models.PositiveBigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["invoice", "purchase"], name="invoice_purchase_once"),
            models.UniqueConstraint(
                fields=["purchase"],
                name="unique_purchase_allocation",
                condition=Q(is_active=True),
            ),
        ]

    def __str__(self):
        return f"{self.invoice.client.name} / {self.purchase.purchase_date}"


class ReceiptDocument(models.Model):
    """A stored receipt file with SHA-256 hash and byte length.

    Served only after owner authentication. Never exposed via public URL.
    Bytes stored outside Git in protected app data.
    Multiple revisions are preserved; is_current marks the active one.
    """

    purchase = models.ForeignKey(
        ReimbursablePurchase, on_delete=models.CASCADE, related_name="receipts"
    )
    filename = models.CharField(max_length=300)
    content_type = models.CharField(max_length=100, default="application/octet-stream")
    byte_length = models.PositiveBigIntegerField()
    sha256_hex = models.CharField(max_length=64)
    storage_path = models.CharField(max_length=500)
    uploaded_at = models.DateTimeField(auto_now_add=True)
    is_current = models.BooleanField(default=True)

    class Meta:
        ordering = ["-uploaded_at"]

    def __str__(self):
        return f"Receipt for {self.purchase_id}: {self.filename} ({self.byte_length}B)"


# --- M2-003 R5: Purchase correction history ---------------------------------
# Controlling document: M2_003_TICKET.md R5 (auditable correction, not silent
# editing). The original cents and document evidence remain inspectable.


class PurchaseCorrection(models.Model):
    """An auditable correction to a ReimbursablePurchase amount.

    Preserves: previous amount, new amount, reason, actor, timestamp.
    Multiple corrections are appended (not overwritten). A finalized-source
    guard blocks corrections after the purchase is allocated to a finalized
    invoice.
    """

    purchase = models.ForeignKey(
        ReimbursablePurchase, on_delete=models.PROTECT, related_name="corrections"
    )
    previous_amount_cents = models.PositiveBigIntegerField()
    new_amount_cents = models.PositiveBigIntegerField()
    reason = models.TextField()
    actor = models.CharField(max_length=150)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return (
            f"Correction for purchase {self.purchase_id}: "
            f"${self.previous_amount_cents // 100}.{self.previous_amount_cents % 100:02d} "
            f"-> ${self.new_amount_cents // 100}.{self.new_amount_cents % 100:02d}"
        )


# --- M2-004: Personal Vehicle Mileage ----------------------------------------
# Controlling documents: M2_004_TICKET.md, M0_SCOPE.md (Personal Vehicle
# Mileage), M0_INVOICE_CONTRACT.md, DECISIONS.md (DEC-BILL-MILE-001,
# DEC-M2-MILE-DETAIL-001).
# Boundary: no rate, no amount, no tax. Rate-dependent billing is OPEN-MILE-001.


class MileageTrip(Timestamped):
    """A personal vehicle mileage trip source.

    entered_miles is the source quantity (exact nonnegative Decimal).
    Optional odometer fields may validate consistency but do not
    silently replace entered miles. No rate or amount is stored here;
    rate-dependent billing is OPEN-MILE-001.
    """

    client = models.ForeignKey(
        Client, on_delete=models.PROTECT, related_name="mileage_trips"
    )
    engagement = models.ForeignKey(
        Engagement, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="mileage_trips",
    )
    trip_date = models.DateField()
    start_location = models.CharField(max_length=500)
    destination = models.CharField(max_length=500)
    purpose = models.TextField(blank=True)
    entered_miles = models.DecimalField(max_digits=8, decimal_places=2)
    odometer_start = models.DecimalField(
        max_digits=10, decimal_places=1, null=True, blank=True
    )
    odometer_end = models.DecimalField(
        max_digits=10, decimal_places=1, null=True, blank=True
    )

    class Meta:
        ordering = ["-trip_date", "-created_at"]

    def __str__(self):
        return (
            f"{self.client.name} {self.trip_date} "
            f"{self.start_location[:20]}→{self.destination[:20]} "
            f"{self.entered_miles}mi"
        )

    def clean(self):
        super().clean()
        if self.entered_miles is not None and self.entered_miles < 0:
            raise ValidationError("entered_miles must be nonnegative.")
        # Odometer consistency check (advisory, not blocking)
        if (
            self.odometer_start is not None
            and self.odometer_end is not None
            and self.odometer_end < self.odometer_start
        ):
            raise ValidationError(
                "odometer_end must be >= odometer_start."
            )

    @property
    def billing_quote(self):
        from .mileage import quote
        for allocation in self.allocations.all():
            if allocation.is_active:
                return allocation.pricing
        return quote(self)

    @property
    def odometer_difference(self):
        """Computed from odometer fields (for review, not substitution)."""
        if self.odometer_start is not None and self.odometer_end is not None:
            return self.odometer_end - self.odometer_start
        return None

    @property
    def billing_status(self):
        """unbilled / draft / finalized — derived from allocations."""
        allocs = list(self.allocations.all())
        if not allocs:
            return "unbilled"
        statuses = {a.invoice.status for a in allocs}
        if INVOICE_STATUS_FINALIZED in statuses or INVOICE_STATUS_SUBMITTED in statuses:
            return "finalized"
        return "draft"


class MileageRate(models.Model):
    engagement = models.ForeignKey(Engagement, on_delete=models.PROTECT, related_name="mileage_rates")
    effective = models.DateField()
    schedule = models.CharField(max_length=12, choices=[
        ("irs", "IRS business"), ("custom", "Custom"), ("off", "Log only")])
    dollars_per_mile = models.DecimalField(max_digits=8, decimal_places=4, null=True, blank=True)

    class Meta:
        ordering = ["-effective"]
        constraints = [models.UniqueConstraint(fields=["engagement", "effective"],
                                               name="unique_mileage_rate_start")]


class MileageTripAllocation(models.Model):
    pricing = models.JSONField(default=dict, blank=True)

    """Links a mileage trip to an invoice (draft or final).

    A trip can be allocated to exactly one invoice at a time.
    Abandoning a draft deletes its allocations, releasing the trip.
    """

    is_active = models.BooleanField(default=True)

    invoice = models.ForeignKey(
        Invoice, on_delete=models.CASCADE, related_name="mileage_allocations"
    )
    trip = models.ForeignKey(
        MileageTrip, on_delete=models.PROTECT, related_name="allocations"
    )
    entered_miles_snapshot = models.DecimalField(max_digits=8, decimal_places=2)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["invoice", "trip"], name="invoice_trip_once"),
            models.UniqueConstraint(
                fields=["trip"],
                name="unique_mileage_trip_allocation",
                condition=Q(is_active=True),
            ),
        ]

    def __str__(self):
        return f"{self.invoice.client.name} / {self.trip.trip_date} {self.entered_miles_snapshot}mi"


# --- M2-005: Invoice PDF and numbering ---------------------------------------
# Controlling documents: M2_005_TICKET.md, M0_INVOICE_CONTRACT.md (Finalized),
# M0_TECHNICAL_PLAN.md (WeasyPrint, protected immutable PDF/hash),
# DECISIONS.md (DEC-BILL-NUM-001, DEC-M2-NUM-FORMAT-001, DEC-M2-DUE-001).


class InvoiceNumberSequence(models.Model):
    """Year-sequential number reservation (atomic, no reuse).

    DEC-BILL-NUM-001: year-sequential, no reuse after void/retraction.
    DEC-M2-NUM-FORMAT-001: YYYY-NNN format.
    """

    year = models.PositiveIntegerField(unique=True)
    last_number = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.CharField(max_length=150, blank=True)
    review_note = models.TextField(blank=True)

    class Meta:
        verbose_name_plural = "invoice number sequences"

    def __str__(self):
        return f"{self.year}: next = {self.last_number + 1}"


# --- M2 second-round F6: visible number reservations ------------------------
# Controlling documents: M2_005_TICKET.md F4 ("any number reservation is
# visible and not reused"), M2_SECOND_ROUND_REVIEW.md finding 6, M0_TECHNICAL_PLAN.md
# (short SQLite-safe atomic reservation/retry path), DEC-BILL-NUM-001.

RESERVATION_STATUS_RESERVED = "reserved"
RESERVATION_STATUS_CONSUMED = "consumed"
RESERVATION_STATUS_FAILED = "failed"
RESERVATION_STATUSES = [
    (RESERVATION_STATUS_RESERVED, "Reserved"),
    (RESERVATION_STATUS_CONSUMED, "Consumed"),
    (RESERVATION_STATUS_FAILED, "Failed (visible, never reused)"),
]


class InvoiceNumberReservation(models.Model):
    """A visible record of every consumed invoice number.

    A number is allocated once and never reused: a failed finalization
    leaves the row in 'failed' status (visible in the settings/history UI)
    rather than decrementing the sequence. This satisfies M2-005 F4 and the
    second-round review finding 6.
    """

    year = models.PositiveIntegerField()
    number = models.PositiveIntegerField()
    status = models.CharField(
        max_length=16, choices=RESERVATION_STATUSES, default=RESERVATION_STATUS_RESERVED
    )
    invoice = models.ForeignKey(
        Invoice, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="number_reservations",
    )
    failure_detail = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["year", "number"],
                name="unique_year_number_reservation",
            ),
        ]
        ordering = ["-year", "-number"]

    @property
    def display_number(self) -> str:
        return f"{self.year}-{self.number:03d}"

    def __str__(self):
        return f"{self.display_number} ({self.status})"


class InvoicePDF(models.Model):
    """An immutable PDF document version for an invoice.

    Stored outside Git in DATA_DIR. Served only after owner authentication.
    Multiple versions are preserved for M2-006 correction history.
    """

    invoice = models.ForeignKey(
        Invoice, on_delete=models.CASCADE, related_name="pdf_versions"
    )
    version = models.PositiveIntegerField()
    sha256_hex = models.CharField(max_length=64)
    byte_length = models.PositiveBigIntegerField()
    storage_path = models.CharField(max_length=500)
    template_version = models.CharField(max_length=100, blank=True)
    snapshot = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    is_current = models.BooleanField(default=True)

    class Meta:
        unique_together = ["invoice", "version"]
        ordering = ["-version"]

    def __str__(self):
        return f"{self.invoice.number or self.invoice_id} v{self.version}"


# --- M2-006: Legacy coverage --------------------------------------------------
# Controlling documents: M2_006_TICKET.md C4, M0_CUTOVER_CONTRACT.md
# (reviewed legacy coverage), DECISIONS.md (DEC-CUT-004–006).


class LegacyInvoice(Timestamped):
    client = models.ForeignKey(Client, on_delete=models.PROTECT, related_name="legacy_invoices")
    original_id = models.CharField(max_length=100)
    number = models.CharField(max_length=50, unique=True, null=True, blank=True)
    issue_date = models.DateField(null=True, blank=True)
    due_date = models.DateField(null=True, blank=True)
    original_total_cents = models.PositiveBigIntegerField(null=True, blank=True)
    known_balance_cents = models.PositiveBigIntegerField(null=True, blank=True)
    externally_settled = models.BooleanField(default=False)
    payment_history_unknown = models.BooleanField(default=True)
    evidence_source = models.CharField(max_length=500)
    evidence_label = models.CharField(max_length=40, default="reviewed_coverage")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewer = models.CharField(max_length=150, blank=True)
    document_path = models.CharField(max_length=500, blank=True)
    document_sha256 = models.CharField(max_length=64, blank=True)
    document_size = models.PositiveBigIntegerField(default=0)
    notes = models.TextField(blank=True)
    covered_purchases = models.ManyToManyField(ReimbursablePurchase, blank=True, related_name="legacy_invoices")
    covered_trips = models.ManyToManyField(MileageTrip, blank=True, related_name="legacy_invoices")


class LegacyCoverage(models.Model):
    """Reviewed legacy invoice coverage for a specific work week.

    A reviewed billed-through entry may substitute for a missing PDF with
    a lower-evidence label. An uploaded PDF alone does not infer coverage,
    payment, or revenue (M2-006 C4/C5).

    Covered weeks are excluded from expected-week generation and draft
    selection. Legacy invoice numbers are reserved against new-number
    collisions.
    """

    legacy_invoice = models.ForeignKey(LegacyInvoice, on_delete=models.PROTECT, null=True, blank=True, related_name="coverage")
    week = models.ForeignKey(
        WorkWeek, on_delete=models.CASCADE, related_name="legacy_coverage"
    )
    original_invoice_id = models.CharField(max_length=100, blank=True)
    original_invoice_number = models.CharField(max_length=50, blank=True)
    client = models.CharField(max_length=200, blank=True)
    known_dates = models.TextField(blank=True)
    evidence_source = models.CharField(max_length=200, blank=True)
    evidence_label = models.CharField(
        max_length=50, default="reviewed_coverage",
        help_text="reviewed_coverage / billed_through / pdf_only",
    )
    is_reviewed = models.BooleanField(default=False)
    reviewer = models.CharField(max_length=150, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    payment_status_unknown = models.BooleanField(default=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["week", "original_invoice_id"],
                name="unique_week_legacy_invoice",
            ),
        ]
        ordering = ["-created_at"]

    def __str__(self):
        return f"Week {self.week_id} covered by {self.original_invoice_id or 'legacy'}"


# --- W8a: Owner-controlled holiday calendar source (M2 second-round F3) ----
# Controlling documents: M2_TICKET.md W8a (first-launch opt-in fetch,
# manual settings refresh with preview/accept/reject, persisted accepted
# calendar with source + last refresh + year coverage, failure/malformed
# preservation, restart persistence), M2_SECOND_ROUND_REVIEW.md finding 3.
# The bundled offline calendar (core/holidays.py) remains the fallback when
# the owner declines the fetch or no accepted calendar exists.
# Advisory only: never modifies hours (M0_SCOPE.md).

CALENDAR_SOURCE_BUNDLED = "bundled"
CALENDAR_SOURCE_OPM = "opm"
CALENDAR_SOURCES = [
    (CALENDAR_SOURCE_BUNDLED, "Bundled offline calendar"),
    (CALENDAR_SOURCE_OPM, "Fetched from OPM"),
]

# First-launch onboarding choice (W8a: "no OPM request occurs before an
# explicit onboarding choice").
OPM_CHOICE_PENDING = "pending"
OPM_CHOICE_ACCEPTED = "accepted"
OPM_CHOICE_DECLINED = "declined"
OPM_CHOICES = [
    (OPM_CHOICE_PENDING, "Pending"),
    (OPM_CHOICE_ACCEPTED, "Accepted"),
    (OPM_CHOICE_DECLINED, "Declined"),
]


class AcceptedHolidayCalendar(models.Model):
    """The owner-accepted holiday calendar, persisted across restarts.

    An accepted update survives restart and shows source, last successful
    refresh, and year coverage (W8a). Rejection or fetch failure preserves
    the prior usable calendar (this row is left untouched).
    """

    source = models.CharField(max_length=32, choices=CALENDAR_SOURCES, default=CALENDAR_SOURCE_BUNDLED)
    last_successful_refresh = models.DateTimeField(null=True, blank=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    _singleton = models.PositiveIntegerField(default=1, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ["_singleton"]

    def __str__(self):
        years = sorted({e.year for e in self.entries.all()})
        return f"{self.source} calendar ({years[0]}–{years[-1]})" if years else f"{self.source} calendar (empty)"


class AcceptedHoliday(models.Model):
    """One observed holiday entry in the accepted calendar."""

    calendar = models.ForeignKey(
        AcceptedHolidayCalendar, on_delete=models.CASCADE, related_name="entries"
    )
    year = models.PositiveIntegerField()
    date = models.DateField()
    name = models.CharField(max_length=300)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["calendar", "year", "date", "name"],
                name="unique_accepted_holiday_entry",
            ),
        ]
        ordering = ["year", "date"]

    def __str__(self):
        return f"{self.date} — {self.name}"


class OpmFetchChoice(models.Model):
    """Single-row record of the owner's first-launch OPM fetch choice (W8a).

    'pending' until the owner explicitly accepts or declines onboarding.
    No fetch occurs before this choice is made (W8a boundary).
    """

    choice = models.CharField(max_length=16, choices=OPM_CHOICES, default=OPM_CHOICE_PENDING)
    chosen_at = models.DateTimeField(null=True, blank=True)
    _singleton = models.PositiveIntegerField(default=1, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ["_singleton"]

    def __str__(self):
        return f"OPM fetch choice: {self.choice}"


# --- M3-002: Client money receipts and applications ---------------------------
# Controlling documents: M3_002_TICKET.md, M3_ROADMAP.md (DEC-M3-RECEIPT-001,
# DEC-M3-EVIDENCE-001, LOCKED M3-DEST-001), M3_M4_HANDOFF.md (facts M4 needs),
# M0_ACCOUNTING_CONTRACT.md (operational receivables; overpayment becomes a
# client credit in M3-003), V1_PORTABILITY.md (stable IDs and links).
# Boundary: no ledger posting, no bank import, no credit/advance/refund
# implementation (M3-003), no funded replacement (M3-004).
#
# A ClientPayment is client money received. It is NOT a ReceiptDocument
# (M2-003 purchase evidence) and never generates or alters an invoice PDF.

CLIENT_PAYMENT_PENDING = "pending"
CLIENT_PAYMENT_RECEIVED = "received"
CLIENT_PAYMENT_REVERSED = "reversed"
CLIENT_PAYMENT_STATUS_CHOICES = [
    (CLIENT_PAYMENT_PENDING, "Pending — evidence recorded, not confirmed as received funds"),
    (CLIENT_PAYMENT_RECEIVED, "Received — confirmed amount, date and receiving account"),
    (CLIENT_PAYMENT_REVERSED, "Reversed — audited reversal; original retained"),
]

APPLICATION_APPLIED = "applied"
APPLICATION_REVERSED = "reversed"
APPLICATION_STATUS_CHOICES = [
    (APPLICATION_APPLIED, "Applied"),
    (APPLICATION_REVERSED, "Reversed"),
]

COMPONENT_UNREVIEWED = "unreviewed"
COMPONENT_REVIEWED = "reviewed"
COMPONENT_REVIEW_CHOICES = [
    (COMPONENT_UNREVIEWED, "Component attribution unreviewed (not postable)"),
    (COMPONENT_REVIEWED, "Component amounts explicitly reviewed"),
]

# M3-003 funding provenance. Purpose is preserved on the originating receipt so
# a later posting (M4) can distinguish credit from advance; UI may group funds
# but never erases this origin (M3_M4_HANDOFF.md).
FUND_PURPOSE_NEEDS_REVIEW = "needs_review"
FUND_PURPOSE_ACCIDENTAL_CREDIT = "accidental_credit"
FUND_PURPOSE_SERVICE_ADVANCE = "service_advance"
FUND_PURPOSE_OTHER_REVIEWED = "other_reviewed"
FUND_PURPOSE_CHOICES = [
    (FUND_PURPOSE_NEEDS_REVIEW, "Unexplained remainder — Needs Review"),
    (FUND_PURPOSE_ACCIDENTAL_CREDIT, "Accidental excess / client credit"),
    (FUND_PURPOSE_SERVICE_ADVANCE, "Contracted intentional service advance"),
    (FUND_PURPOSE_OTHER_REVIEWED, "Another already-reviewed purpose"),
]

FUNDING_KIND_DIRECT = "direct"
FUNDING_KIND_CREDIT = "credit"
FUNDING_KIND_ADVANCE = "advance"
FUNDING_KIND_OTHER = "other_reviewed"
FUNDING_KIND_CHOICES = [
    (FUNDING_KIND_DIRECT, "Applied directly from the new receipt"),
    (FUNDING_KIND_CREDIT, "Applied from a recognized client credit"),
    (FUNDING_KIND_ADVANCE, "Applied from a recognized service advance"),
    (FUNDING_KIND_OTHER, "Applied from another reviewed purpose"),
]

REFUND_INTENT_PROPOSED = "proposed"
REFUND_INTENT_CONFIRMED = "confirmed"
REFUND_INTENT_CANCELLED = "cancelled"
REFUND_INTENT_STATUS_CHOICES = [
    (REFUND_INTENT_PROPOSED, "Proposed — reserves funds, no money moved"),
    (REFUND_INTENT_CONFIRMED, "Confirmed — actual evidenced disbursement recorded"),
    (REFUND_INTENT_CANCELLED, "Cancelled — reservation released"),
]

REFUND_DISBURSED = "disbursed"
REFUND_REVERSED = "reversed"
REFUND_STATUS_CHOICES = [
    (REFUND_DISBURSED, "Disbursed — actual refund recorded"),
    (REFUND_REVERSED, "Reversed — audited reversal; original retained"),
]

# M3-004 funded invoice correction. A proposal is an explicit, reviewable plan
# that moves real applications onto a linked replacement (or a same-number
# re-finalization) and turns any excess into an explicit correction-origin
# client credit. It is an operational proposal, never a ledger posting and
# never a fabricated refund.
FUNDED_CORRECTION_MODE_REPLACEMENT = "replacement"
FUNDED_CORRECTION_MODE_SAME_NUMBER = "same_number"
FUNDED_CORRECTION_MODE_CHOICES = [
    (FUNDED_CORRECTION_MODE_REPLACEMENT, "Linked new-number replacement"),
    (FUNDED_CORRECTION_MODE_SAME_NUMBER, "Same-number re-finalization (unsent invoice)"),
]

FUNDED_CORRECTION_OPEN = "open"
FUNDED_CORRECTION_CONFIRMED = "confirmed"
FUNDED_CORRECTION_CANCELLED = "cancelled"
FUNDED_CORRECTION_STATUS_CHOICES = [
    (FUNDED_CORRECTION_OPEN, "Open — reviewed proposal, no money moved yet"),
    (FUNDED_CORRECTION_CONFIRMED, "Confirmed — applications moved atomically"),
    (FUNDED_CORRECTION_CANCELLED, "Cancelled — current applications unchanged"),
]


class ClientPayment(models.Model):
    """One actual receipt of client money, independent of any invoice.

    DEC-M3-RECEIPT-001: a receipt has its own identity and can fund several
    invoices. A payment *notice* date is stored separately from the confirmed
    date funds were received or made available, and from a later bank-posted
    date; a notice alone never makes the money received (DEC-M3-EVIDENCE-001).

    LOCKED M3-DEST-001: a payment only becomes 'received' once the owner has
    established the receipt date AND chosen the actual receiving account
    (business or personal). Unknown-destination evidence stays pending and can
    never fund an application or reduce an invoice balance.

    `request_id` is the stable idempotency key: a retried browser POST or
    service retry with the same request_id must not create a second receipt.
    """

    client = models.ForeignKey(Client, on_delete=models.PROTECT, related_name="payments")
    request_id = models.CharField(max_length=64, unique=True)
    # Integer minor units; never binary floating point (M0_TECHNICAL_PLAN.md).
    amount_cents = models.PositiveBigIntegerField()
    currency = models.CharField(max_length=3, choices=CURRENCY_CHOICES, default=CURRENCY_USD)
    status = models.CharField(
        max_length=16, choices=CLIENT_PAYMENT_STATUS_CHOICES, default=CLIENT_PAYMENT_PENDING
    )
    notice_date = models.DateField(null=True, blank=True,
        help_text="Date the owner was told a payment was coming or sent. Not proof of received funds.")
    received_on = models.DateField(null=True, blank=True,
        help_text="Owner-confirmed date the money was received or made available.")
    bank_posted_on = models.DateField(null=True, blank=True,
        help_text="Later bank-posted date when known. Never inferred from the notice.")
    destination_account = models.ForeignKey(
        FinancialAccount, on_delete=models.PROTECT, null=True, blank=True,
        related_name="client_payments",
        help_text="The actual account that received the money, including a personal account.",
    )
    reference = models.CharField(max_length=500, blank=True,
        help_text="External evidence reference (Bill.com or another source).")
    evidence_note = models.TextField(blank=True)
    # Concurrency guard: funds reserved by applications. Reserved atomically
    # with a conditional UPDATE so concurrent attempts can never consume more
    # than the receipt actually holds (M3-002 P6). It is a cap counter, not a
    # report total; the applications themselves remain the record.
    consumed_cents = models.PositiveBigIntegerField(default=0)
    # M3-003: funds reserved by a *proposed* refund that has not been disbursed
    # yet. A pending refund and a new application compete for the same headroom
    # so they can never together exceed the receipt (M3_003_TICKET C5).
    reserved_cents = models.PositiveBigIntegerField(default=0)
    recorded_by = models.CharField(max_length=150)
    recorded_at = models.DateTimeField(auto_now_add=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    confirmed_by = models.CharField(max_length=150, blank=True)
    # Duplicate detection is a review flag, never a suppression: two genuine
    # same-day/same-amount payments stay recordable (M3-002 P3).
    needs_review = models.BooleanField(default=False)
    review_note = models.TextField(blank=True)
    duplicate_of = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True, related_name="duplicate_candidates"
    )
    reversal_of = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="reversals"
    )
    reversed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-recorded_at"]
        constraints = [
            models.CheckConstraint(
                check=models.Q(amount_cents__gt=0), name="client_payment_amount_positive"
            ),
            models.CheckConstraint(
                check=models.Q(consumed_cents__lte=models.F("amount_cents")),
                name="client_payment_consumed_within_amount",
            ),
            models.CheckConstraint(
                check=(
                    models.Q(consumed_cents__lte=models.F("amount_cents") - models.F("reserved_cents"))
                ),
                name="client_payment_consumed_reserved_within_amount",
            ),
        ]

    def __str__(self):
        return (
            f"{self.client.name} ${self.amount_cents // 100}.{self.amount_cents % 100:02d} "
            f"({self.status})"
        )


class PaymentApplication(models.Model):
    """One confirmed application of received client money to one invoice.

    Applications are separate records from the receipt: one receipt may fund
    several invoices, and a reversed application never deletes its original.
    The application records the reviewed invoice/PDF version identity so
    historical money stays tied to the version it was applied against.

    Invoice-level application is the normal path (owner answer 2026-09-29):
    the amount reduces the whole invoice balance. Service/reimbursement
    component attribution is a separate, explicitly reviewed concern and
    stays 'unreviewed' until exact approved amounts exist (M4-PAY-001); an
    unreviewed application is never postable.
    """

    payment = models.ForeignKey(ClientPayment, on_delete=models.PROTECT, related_name="applications")
    invoice = models.ForeignKey(
        Invoice, on_delete=models.PROTECT, null=True, blank=True, related_name="payment_applications"
    )
    # M3-005: a reviewed legacy archive is an explicit application target through
    # the same common application service (no duplicate allocation logic and no
    # renumbering). Exactly one of invoice/legacy_invoice is set (XOR below).
    legacy_invoice = models.ForeignKey(
        LegacyInvoice, on_delete=models.PROTECT, null=True, blank=True, related_name="payment_applications"
    )
    invoice_pdf_version = models.PositiveIntegerField(null=True, blank=True)
    amount_cents = models.PositiveBigIntegerField()
    effective_date = models.DateField()
    status = models.CharField(
        max_length=16, choices=APPLICATION_STATUS_CHOICES, default=APPLICATION_APPLIED
    )
    actor = models.CharField(max_length=150)
    created_at = models.DateTimeField(auto_now_add=True)
    reversed_at = models.DateTimeField(null=True, blank=True)
    component_review_status = models.CharField(
        max_length=16, choices=COMPONENT_REVIEW_CHOICES, default=COMPONENT_UNREVIEWED
    )
    # Exact reviewed component cents, only when the owner explicitly supplied
    # them. They must sum to amount_cents; nothing is ever inferred.
    service_cents = models.PositiveBigIntegerField(null=True, blank=True)
    mileage_cents = models.PositiveBigIntegerField(null=True, blank=True)
    reimbursement_cents = models.PositiveBigIntegerField(null=True, blank=True)
    component_note = models.TextField(blank=True)
    # M3-003: which kind of funding source this application draws from, so a
    # credit/advance consumption is never represented as a second new receipt
    # (M3_M4_HANDOFF.md). The source receipt/credit stays linked via `payment`.
    funding_kind = models.CharField(
        max_length=16, choices=FUNDING_KIND_CHOICES, default=FUNDING_KIND_DIRECT
    )
    # R10: an application drawn from a specific correction-origin credit links to
    # that CorrectionCredit so its origin stays distinct from a pre-existing
    # advance/credit classification on the same receipt (M3_M4_HANDOFF.md).
    correction_credit = models.ForeignKey(
        "CorrectionCredit", on_delete=models.PROTECT, null=True, blank=True,
        related_name="applications",
    )
    # R4: stable operation identity for an apply POST. All applications created
    # by one guided apply operation share the same request_id, so a replayed
    # browser POST returns the original applications instead of creating a
    # second set. Not unique (one operation may fund several invoices).
    request_id = models.CharField(max_length=64, null=True, blank=True, db_index=True)
    # B7 (M3-005 behavior 2 / R9 frozen review identity): a legacy application
    # captures the exact reviewed baseline/version it was applied against at the
    # moment of application, so a later archive re-review cannot rewrite that
    # application's historical identity. This is a frozen copy of the archive's
    # review state (reviewer, evidence, coverage) plus a signature; it preserves
    # source identity and coverage/evidence state and never infers a pre-cutover
    # cash event. Null for applications against a live Invoice (those bind
    # invoice_pdf_version instead).
    legacy_review_signature = models.CharField(max_length=64, blank=True)
    legacy_baseline = models.JSONField(null=True, blank=True)

    class Meta:
        ordering = ["created_at"]
        constraints = [
            models.CheckConstraint(
                check=models.Q(amount_cents__gt=0), name="payment_application_amount_positive"
            ),
            models.CheckConstraint(
                check=(
                    models.Q(invoice__isnull=False, legacy_invoice__isnull=True)
                    | models.Q(invoice__isnull=True, legacy_invoice__isnull=False)
                ),
                name="payment_application_exactly_one_target",
            ),
        ]

    def __str__(self):
        target = self.invoice if self.invoice_id else self.legacy_invoice
        label = ""
        if self.invoice_id:
            label = self.invoice.number or self.invoice_id
        elif self.legacy_invoice_id:
            label = self.legacy_invoice.number or self.legacy_invoice.original_id or self.legacy_invoice_id
        return (
            f"{label} <- payment {self.payment_id}: "
            f"${self.amount_cents // 100}.{self.amount_cents % 100:02d} ({self.status})"
        )


class PaymentCorrection(models.Model):
    """Auditable change to a recorded payment or application fact.

    Consequential confirmed facts are never silently overwritten: each change
    appends a reason, actor and timestamp while the previous value stays
    inspectable (AGENTS.md rule 5).
    """

    payment = models.ForeignKey(ClientPayment, on_delete=models.PROTECT, related_name="corrections")
    application = models.ForeignKey(
        PaymentApplication, on_delete=models.PROTECT, null=True, blank=True, related_name="corrections"
    )
    field = models.CharField(max_length=50)
    previous_value = models.CharField(max_length=200)
    new_value = models.CharField(max_length=200)
    reason = models.TextField()
    actor = models.CharField(max_length=150)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.field}: {self.previous_value} -> {self.new_value}"


class ClientFundClassification(models.Model):
    """Owner-confirmed business purpose of a received payment's remainder.

    An excess or unapplied remainder starts as an unexplained remainder and is
    only ever given a purpose by an explicit owner classification (M3_003_TICKET
    behavior 1). The purpose is preserved on the originating receipt so M4 can
    post a credit differently from an intentional advance; grouping funds in the
    UI never erases this origin (M3_M4_HANDOFF.md). Reclassification is an
    audited correction, never a silent overwrite (AGENTS.md rule 5).
    """

    payment = models.OneToOneField(
        ClientPayment, on_delete=models.PROTECT, related_name="classification"
    )
    purpose = models.CharField(
        max_length=24, choices=FUND_PURPOSE_CHOICES, default=FUND_PURPOSE_NEEDS_REVIEW
    )
    reviewed_by = models.CharField(max_length=150, blank=True)
    reviewed_on = models.DateField(null=True, blank=True)
    note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]

    def __str__(self):
        return f"Payment {self.payment_id}: {self.purpose}"


class ReceiptReviewImmutableError(ValidationError):
    """An accepted receipt component review was edited through an ordinary
    application path. Reviewed posted facts are corrected explicitly later."""


class ReceiptComponentReview(models.Model):
    """The durable, owner-explicit component review behind one receipt (M4-003 C1a).

    ``ClientPayment`` keeps the receipt's operational facts and
    ``ClientFundClassification`` keeps the remainder's single business purpose;
    neither retains the *exact reviewed component amounts* of the receipt itself,
    and ``PaymentApplication`` component cents describe one application, not the
    receipt. This row is that missing durable fact: the accepted service,
    purchase-reimbursement, accidental-credit and intentional-advance cents, each
    kept separate so service revenue and an intentional advance are never
    conflated even though both are recognized as service income (M3_M4_HANDOFF.md
    provenance table).

    The row is written only by the accepted review/posting service, together with
    the posting it reviewed, and freezes the effect-determining source facts it was
    accepted against (amount, currency, received date, destination identity,
    standing fund purpose, posting state) plus a signature over them. The absence
    of this row means "unreviewed" — it is never a default or proportional
    allocation (OPEN M4-PAY-001). Accepted facts are immutable: a later change is
    an explicit correction, never an edit (AGENTS.md rule 5).
    """

    payment = models.OneToOneField(
        ClientPayment, on_delete=models.PROTECT, related_name="component_review"
    )
    client = models.ForeignKey(
        Client, on_delete=models.PROTECT, related_name="component_reviews"
    )
    # Frozen source facts the review was accepted against.
    receipt_amount_cents = models.PositiveBigIntegerField()
    currency = models.CharField(max_length=3, choices=CURRENCY_CHOICES, default=CURRENCY_USD)
    received_on = models.DateField()
    destination_account = models.ForeignKey(
        FinancialAccount, on_delete=models.PROTECT, related_name="component_reviews"
    )
    # Exact reviewed components. Zero means "explicitly none of this kind"; an
    # unreviewed receipt has no row at all. Service and intentional advance stay
    # separate columns so the durable record never merges them.
    service_cents = models.PositiveBigIntegerField(default=0)
    mileage_cents = models.PositiveBigIntegerField(default=0)
    reimbursement_cents = models.PositiveBigIntegerField(default=0)
    credit_cents = models.PositiveBigIntegerField(default=0)
    advance_cents = models.PositiveBigIntegerField(default=0)
    # Canonical reviewed source identity and its signature (C0 execution freshness).
    source_identity = models.JSONField(default=dict)
    review_signature = models.CharField(max_length=64)
    # The posting this review was accepted against; never a caller-supplied key.
    event_key = models.CharField(max_length=120)
    revision = models.PositiveIntegerField(default=1)
    posting_record = models.ForeignKey(
        "PostingRecord", on_delete=models.PROTECT, null=True, blank=True,
        related_name="component_reviews",
    )
    entry = models.ForeignKey(
        "JournalEntry", on_delete=models.PROTECT, null=True, blank=True,
        related_name="component_reviews",
    )
    reviewed_by = models.CharField(max_length=150)
    reviewed_on = models.DateField()
    note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-reviewed_on", "payment_id"]
        db_table = "ledger_receipt_component_review"
        constraints = [
            models.UniqueConstraint(fields=["payment"], name="uniq_receipt_review_payment"),
            models.CheckConstraint(
                check=models.Q(receipt_amount_cents__gt=0),
                name="receipt_review_amount_positive",
            ),
            models.CheckConstraint(
                check=models.Q(
                    service_cents__gte=0,
                    reimbursement_cents__gte=0,
                    credit_cents__gte=0,
                    advance_cents__gte=0,
                ),
                name="receipt_review_components_nonnegative",
            ),
            models.CheckConstraint(
                check=models.Q(
                    service_cents=(
                        models.F("receipt_amount_cents")
                        - models.F("mileage_cents")
                        - models.F("reimbursement_cents")
                        - models.F("credit_cents")
                        - models.F("advance_cents")
                    )
                ),
                name="receipt_review_components_equal_amount",
            ),
        ]

    def __str__(self):
        return (
            f"Receipt review {self.payment_id}: service {self.service_cents} "
            f"reimbursement {self.reimbursement_cents} credit {self.credit_cents} "
            f"advance {self.advance_cents}"
        )

    def save(self, *args, **kwargs):
        if self.pk is not None:
            prior = ReceiptComponentReview.objects.filter(pk=self.pk).first()
            if prior is not None and (
                prior.payment_id != self.payment_id
                or prior.client_id != self.client_id
                or prior.receipt_amount_cents != self.receipt_amount_cents
                or prior.currency != self.currency
                or prior.received_on != self.received_on
                or prior.destination_account_id != self.destination_account_id
                or prior.service_cents != self.service_cents
                or prior.mileage_cents != self.mileage_cents
                or prior.reimbursement_cents != self.reimbursement_cents
                or prior.credit_cents != self.credit_cents
                or prior.advance_cents != self.advance_cents
                or prior.source_identity != self.source_identity
                or prior.review_signature != self.review_signature
                or prior.event_key != self.event_key
                or prior.revision != self.revision
                or prior.posting_record_id != self.posting_record_id
                or prior.entry_id != self.entry_id
                or prior.reviewed_by != self.reviewed_by
                or prior.reviewed_on != self.reviewed_on
            ):
                raise ReceiptReviewImmutableError(
                    f"Receipt review for payment {self.payment_id} is immutable. "
                    f"Correct the reviewed facts explicitly instead of editing them."
                )
        return super().save(*args, **kwargs)


class CorrectionCredit(Timestamped):
    """A distinct correction-origin client credit (R10).

    A funded correction frees an exact amount on the originating receipt. That
    freed amount keeps its own identity and remaining balance, separate from the
    receipt's existing purpose classification, so a pre-existing advance remainder
    and a newly freed correction credit never merge into one indistinguishable
    pool (M3_M4_HANDOFF.md line 20/23). It is an operational sub-ledger identity
    within the receipt's available funds, never a fabricated receipt or a ledger
    posting. Consumption caps stay shared through the receipt's consumed/reserved
    balances.
    """

    payment = models.ForeignKey(
        ClientPayment, on_delete=models.PROTECT, related_name="correction_credits"
    )
    proposal = models.ForeignKey(
        "FundedCorrectionProposal", on_delete=models.PROTECT, null=True, blank=True,
        related_name="correction_credits",
    )
    amount_cents = models.PositiveBigIntegerField()
    remaining_cents = models.PositiveBigIntegerField()
    # M4-003 C2b: the journal entry that gives this credit its ledger counterpart
    # (Dr Service Revenue / Cr Client Credits linked adjustment). Null means the
    # credit has no reviewed backing yet: it stays an operational Needs Review row
    # and the refund/application gates must not move Client Credits for it.
    ledger_entry = models.ForeignKey(
        "JournalEntry", on_delete=models.PROTECT, null=True, blank=True,
        related_name="correction_credit_links",
    )

    class Meta:
        ordering = ["created_at"]
        constraints = [
            models.CheckConstraint(
                check=models.Q(amount_cents__gt=0), name="correction_credit_amount_positive"
            ),
            models.CheckConstraint(
                check=models.Q(remaining_cents__gte=0), name="correction_credit_remaining_nonnegative"
            ),
        ]

    def __str__(self):
        return f"Correction credit {self.payment_id}: ${self.remaining_cents}"


class RefundIntent(models.Model):
    """A proposed refund that reserves funds but moves no money (M3-003 behavior 4).

    Creating an intent reserves the funding it expects to return so a concurrent
    application cannot overspend the same receipt. Confirming discharges the
    reservation into an actual `Refund`; cancelling releases it.
    """

    client = models.ForeignKey(Client, on_delete=models.PROTECT, related_name="refund_intents")
    payment = models.ForeignKey(
        ClientPayment, on_delete=models.PROTECT, related_name="refund_intents"
    )
    # R10: when a refund returns a specific correction-origin credit, the intent
    # links to it so confirmation reduces that credit's remaining balance.
    correction_credit = models.ForeignKey(
        "CorrectionCredit", on_delete=models.PROTECT, null=True, blank=True,
        related_name="refund_intents",
    )
    # M4-003 C2a: a refund may return the receipt's own owner-reviewed
    # client-credit component (M0_ACCOUNTING_CONTRACT row 34/36). This names that
    # real source identity so confirmation posts Dr Client Credits / Cr the actual
    # funding account. It is mutually exclusive with a correction-origin credit and
    # is never inferred from the amount alone.
    source_receipt_credit = models.BooleanField(
        default=False,
        help_text=(
            "This refund returns the receipt's own owner-reviewed "
            "client-credit component (M4-003 C2a). Distinct from a "
            "correction-origin credit; provenance decides the posting."
        ),
    )
    request_id = models.CharField(max_length=64, unique=True)
    amount_cents = models.PositiveBigIntegerField()
    currency = models.CharField(max_length=3, choices=CURRENCY_CHOICES, default=CURRENCY_USD)
    intended_source_account = models.ForeignKey(
        FinancialAccount, on_delete=models.PROTECT, null=True, blank=True,
        related_name="refund_intents",
        help_text="Account the refund is expected to come from; required at confirmation.",
    )
    note = models.TextField(blank=True)
    status = models.CharField(
        max_length=16, choices=REFUND_INTENT_STATUS_CHOICES, default=REFUND_INTENT_PROPOSED
    )
    created_by = models.CharField(max_length=150)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                check=models.Q(amount_cents__gt=0), name="refund_intent_amount_positive"
            ),
        ]

    def __str__(self):
        return (
            f"Refund intent {self.client.name} "
            f"${self.amount_cents // 100}.{self.amount_cents % 100:02d} ({self.status})"
        )


class Refund(models.Model):
    """An owner-confirmed, evidenced actual disbursement returning client funds.

    Distinct from a `RefundIntent`: an intent proposes, a refund records that
    money actually left a specific account on a specific date with evidence. It
    consumes the reserved funds exactly once and keeps full history
    (M3_M4_HANDOFF.md; DEC-M3-RECEIPT-001). No ledger posting happens here.
    """

    intent = models.ForeignKey(
        RefundIntent, on_delete=models.PROTECT, null=True, blank=True, related_name="refunds"
    )
    client = models.ForeignKey(Client, on_delete=models.PROTECT, related_name="refunds")
    payment = models.ForeignKey(
        ClientPayment, on_delete=models.PROTECT, related_name="refunds"
    )
    request_id = models.CharField(max_length=64, unique=True)
    amount_cents = models.PositiveBigIntegerField()
    currency = models.CharField(max_length=3, choices=CURRENCY_CHOICES, default=CURRENCY_USD)
    source_account = models.ForeignKey(
        FinancialAccount, on_delete=models.PROTECT, related_name="refunds",
        help_text="The actual account the refund was paid from (business or personal).",
    )
    disbursed_on = models.DateField()
    evidence_reference = models.CharField(max_length=500, blank=True)
    evidence_note = models.TextField(blank=True)
    status = models.CharField(
        max_length=16, choices=REFUND_STATUS_CHOICES, default=REFUND_DISBURSED
    )
    confirmed_by = models.CharField(max_length=150)
    created_at = models.DateTimeField(auto_now_add=True)
    reversed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                check=models.Q(amount_cents__gt=0), name="refund_amount_positive"
            ),
        ]

    def __str__(self):
        return (
            f"Refund {self.client.name} "
            f"${self.amount_cents // 100}.{self.amount_cents % 100:02d} from "
            f"{self.source_account.name} ({self.status})"
        )


class FundedCorrectionProposal(Timestamped):
    """Explicit, reviewable plan to correct an invoice that has real payments.

    M3-004. The proposal records the funding facts (receipts/applications/balances)
    and invoice content captured at review time, so confirmation is guarded by a
    stale-data signature. It links the historical original to a replacement
    (or, for an unsent invoice, re-finalizes under the same number). Confirming
    reverses/supersedes the old applications and creates linked applications
    atomically up to the corrected total; excess becomes an explicit
    correction-origin client credit. No ledger posting, no fabricated refund, and
    no payment history is ever deleted (M3_004_TICKET.md; M3_M4_HANDOFF.md).
    """

    original = models.ForeignKey(
        Invoice, on_delete=models.PROTECT, related_name="funded_corrections"
    )
    replacement = models.ForeignKey(
        Invoice, on_delete=models.PROTECT, null=True, blank=True,
        related_name="funded_correction_of",
        help_text="Linked replacement draft for the replacement mode; null for a same-number correction.",
    )
    mode = models.CharField(
        max_length=16, choices=FUNDED_CORRECTION_MODE_CHOICES,
        default=FUNDED_CORRECTION_MODE_REPLACEMENT,
    )
    status = models.CharField(
        max_length=16, choices=FUNDED_CORRECTION_STATUS_CHOICES, default=FUNDED_CORRECTION_OPEN
    )
    request_id = models.CharField(max_length=64, unique=True)
    reason = models.TextField()
    actor = models.CharField(max_length=150)
    # Stale-data signatures captured at proposal time and re-checked at confirmation.
    funding_signature = models.CharField(max_length=64)
    content_signature = models.CharField(max_length=64)
    # Same-number mode stores the reviewed corrected content; replacement mode
    # derives the corrected total from the finalized replacement instead.
    proposed_snapshot = models.JSONField(default=dict, blank=True)
    # R7: replacement mode captures a content-only signature of the replacement
    # at review time so confirmation can require re-review if it changed.
    replacement_signature = models.CharField(max_length=64, blank=True)
    excess_cents = models.PositiveBigIntegerField(default=0)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return (
            f"Funded correction of invoice {self.original_id} "
            f"({self.mode}, {self.status})"
        )


class CorrectionCreditReview(models.Model):
    """Owner-reviewed composition of the funds a funded correction will free (C2b).

    A funded correction frees an exact amount on a specific receipt, but the
    ledger counterpart needs to know *what that freed money was*: reviewed service
    income, reviewed reimbursement income, or an unresolved mix. The accepted
    receipt review cannot answer that for a trimmed application, and OPEN
    M4-PAY-001 forbids inferring the split, so the owner states it explicitly
    here, per proposal and receipt, before confirmation. When the stated facts
    match the actual freed amount exactly, confirmation posts the linked
    adjustment; otherwise the credit stays an operational Needs Review row with no
    posting. This row is a proposal-level reviewed input, never a posting.
    """

    proposal = models.ForeignKey(
        FundedCorrectionProposal, on_delete=models.PROTECT, related_name="credit_reviews"
    )
    payment = models.ForeignKey(
        ClientPayment, on_delete=models.PROTECT, related_name="correction_credit_reviews"
    )
    service_cents = models.PositiveBigIntegerField(default=0)
    reimbursement_cents = models.PositiveBigIntegerField(default=0)
    actor = models.CharField(max_length=150)
    reason = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["proposal", "payment"], name="correction_credit_review_unique"
            ),
            models.CheckConstraint(
                check=(
                    models.Q(service_cents__gt=0)
                    | models.Q(reimbursement_cents__gt=0)
                ),
                name="correction_credit_review_states_amount",
            ),
        ]

    def __str__(self):
        return (
            f"Correction credit review {self.proposal_id}/{self.payment_id}: "
            f"service {self.service_cents} reimbursement {self.reimbursement_cents}"
        )


# --- M4-001: ledger chart and journal structure ------------------------------
# Controlling documents: M4_001_TICKET.md, M0_CHART_OF_ACCOUNTS.md,
# M0_ACCOUNTING_CONTRACT.md (Two scopes, Report contracts), M0_CUTOVER_CONTRACT.md
# (opening rules), V1_PORTABILITY.md (architecture guardrails).
#
# Scope: chart + journal STRUCTURE and reference roles only. No posting service,
# no opening balances, no postings, no balance enforcement (that is M4-002).
# Money is integer minor units (cents); never binary float. Stable IDs and
# source/correction links are retained for the portability export.

LEDGER_CATEGORY_ASSET = "asset"
LEDGER_CATEGORY_LIABILITY = "liability"
LEDGER_CATEGORY_EQUITY = "equity"
LEDGER_CATEGORY_INCOME = "income"
LEDGER_CATEGORY_EXPENSE = "expense"
LEDGER_CATEGORY_CHOICES = [
    (LEDGER_CATEGORY_ASSET, "Asset"),
    (LEDGER_CATEGORY_LIABILITY, "Liability"),
    (LEDGER_CATEGORY_EQUITY, "Equity"),
    (LEDGER_CATEGORY_INCOME, "Income"),
    (LEDGER_CATEGORY_EXPENSE, "Expense"),
]

LEDGER_ROLE_ASSET_CASH = "asset_cash"
LEDGER_ROLE_ASSET_RECEIVABLE_VIEW = "asset_receivable_view"
LEDGER_ROLE_LIABILITY_CARD = "liability_card"
LEDGER_ROLE_LIABILITY_CLIENT_CREDIT = "liability_client_credit"
LEDGER_ROLE_EQUITY_OPENING = "equity_opening"
LEDGER_ROLE_EQUITY_CONTRIBUTION = "equity_contribution"
LEDGER_ROLE_EQUITY_DRAW = "equity_draw"
LEDGER_ROLE_INCOME_SERVICE = "income_service"
LEDGER_ROLE_INCOME_MILEAGE = "income_mileage"
LEDGER_ROLE_INCOME_REIMBURSEMENT = "income_reimbursement"
LEDGER_ROLE_INCOME_INTEREST = "income_interest"
LEDGER_ROLE_EXPENSE = "expense"
LEDGER_ROLE_CHOICES = [
    (LEDGER_ROLE_ASSET_CASH, "Business cash asset"),
    (LEDGER_ROLE_ASSET_RECEIVABLE_VIEW, "Operational receivables (not a posting account)"),
    (LEDGER_ROLE_LIABILITY_CARD, "Business card liability"),
    (LEDGER_ROLE_LIABILITY_CLIENT_CREDIT, "Client credit liability"),
    (LEDGER_ROLE_EQUITY_OPENING, "Opening equity"),
    (LEDGER_ROLE_EQUITY_CONTRIBUTION, "Owner contribution"),
    (LEDGER_ROLE_EQUITY_DRAW, "Owner draw"),
    (LEDGER_ROLE_INCOME_SERVICE, "Service revenue"),
    (LEDGER_ROLE_INCOME_MILEAGE, "Client Mileage Income"),
    (LEDGER_ROLE_INCOME_REIMBURSEMENT, "Client reimbursement income"),
    (LEDGER_ROLE_INCOME_INTEREST, "Interest income"),
    (LEDGER_ROLE_EXPENSE, "Operating expense"),
]

# Roles that must never receive a posting line (operational A/R view).
LEDGER_NON_POSTING_ROLES = {LEDGER_ROLE_ASSET_RECEIVABLE_VIEW}

JOURNAL_ENTRY_NORMAL = "normal"
JOURNAL_ENTRY_CORRECTION = "correction"
JOURNAL_ENTRY_REVERSAL = "reversal"
JOURNAL_ENTRY_OPENING = "opening"
JOURNAL_ENTRY_BRIDGE = "bridge"
JOURNAL_ENTRY_TYPE_CHOICES = [
    (JOURNAL_ENTRY_NORMAL, "Normal posting"),
    (JOURNAL_ENTRY_CORRECTION, "Correction"),
    (JOURNAL_ENTRY_REVERSAL, "Reversal"),
    (JOURNAL_ENTRY_OPENING, "Opening position"),
    (JOURNAL_ENTRY_BRIDGE, "Opening bridge (balance-only)"),
]

JOURNAL_STATUS_POSTED = "posted"
JOURNAL_STATUS_SUPERSEDED = "superseded"
JOURNAL_STATUS_CHOICES = [
    (JOURNAL_STATUS_POSTED, "Posted"),
    (JOURNAL_STATUS_SUPERSEDED, "Superseded by a linked correction"),
]

JOURNAL_DIRECTION_DEBIT = "debit"
JOURNAL_DIRECTION_CREDIT = "credit"
JOURNAL_DIRECTION_CHOICES = [
    (JOURNAL_DIRECTION_DEBIT, "Debit"),
    (JOURNAL_DIRECTION_CREDIT, "Credit"),
]


class PostedRecordImmutable(RuntimeError):
    """A posted journal record cannot be edited or deleted through any ordinary
    application path. Corrections are new linked reversal/replacement entries."""


class AccountReinterpretError(ValidationError):
    """Changing an account's type/role would reinterpret already-posted lines."""


class LedgerAccount(models.Model):
    """Stable business ledger account (chart of accounts).

    Retains a stable code, category and internal role, currency, optional
    parent, label and active state. Each business-owned real account gets its
    own linked ledger account through ``source_account``; personal accounts keep
    their register reference but get no business ledger balance. Renaming or
    deactivating preserves historical meaning; type/role changes that would
    reinterpret posted lines are refused.
    """

    code = models.CharField(max_length=40, unique=True)
    label = models.CharField(max_length=200)
    category = models.CharField(max_length=16, choices=LEDGER_CATEGORY_CHOICES)
    role = models.CharField(max_length=40, choices=LEDGER_ROLE_CHOICES)
    currency = models.CharField(max_length=3, choices=CURRENCY_CHOICES, default=CURRENCY_USD)
    parent = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="children"
    )
    source_account = models.OneToOneField(
        FinancialAccount, on_delete=models.PROTECT, null=True, blank=True,
        related_name="ledger_account",
        help_text="Linked real account for a business-owned bank/card account; null for chart-only roles.",
    )
    is_active = models.BooleanField(default=True)
    posting_allowed = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["code"]

    def __str__(self):
        return f"{self.code} {self.label}"

    def save(self, *args, **kwargs):
        if self.pk is not None:
            prior = LedgerAccount.objects.filter(pk=self.pk).first()
            if prior is not None and (
                prior.category != self.category
                or prior.role != self.role
                or prior.posting_allowed != self.posting_allowed
            ) and self.journal_lines.exists():
                raise AccountReinterpretError(
                    f"Account {self.code} has posted journal lines; its category, "
                    f"role or posting eligibility cannot be changed because that "
                    f"would reinterpret already-posted history. Rename or "
                    f"deactivate it instead and post a linked correction."
                )
        return super().save(*args, **kwargs)


class JournalEntry(models.Model):
    """Posted journal header. Immutable once created.

    Carries stable identity, economic date, recorded-at time, actor/reason,
    currency, a business-event key, typed source references and correction /
    reversal links. Balance enforcement and the single-active-per-event rule are
    implemented by the M4-002 write service, not by these fields alone.
    """

    entry_type = models.CharField(max_length=16, choices=JOURNAL_ENTRY_TYPE_CHOICES, default=JOURNAL_ENTRY_NORMAL)
    status = models.CharField(max_length=16, choices=JOURNAL_STATUS_CHOICES, default=JOURNAL_STATUS_POSTED)
    economic_date = models.DateField()
    recorded_at = models.DateTimeField(auto_now_add=True)
    actor = models.CharField(max_length=150)
    reason = models.TextField()
    currency = models.CharField(max_length=3, choices=CURRENCY_CHOICES, default=CURRENCY_USD)
    event_key = models.CharField(max_length=120, blank=True, db_index=True)
    source_refs = models.JSONField(default=list, blank=True)
    reverses = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="reversed_by"
    )
    replaces = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="replaced_by"
    )
    sealed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-economic_date", "id"]
        db_table = "ledger_journal_entry"

    def __str__(self):
        return f"Journal entry {self.pk} ({self.entry_type}, {self.economic_date})"

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise PostedRecordImmutable(
                "A posted journal entry cannot be edited. Post a linked reversal "
                "and replacement instead."
            )
        return super().save(*args, **kwargs)

    def seal(self, using="default"):
        """Close the assembly boundary for this entry.

        An entry is being assembled while ``sealed_at`` is null: its lines may
        still be created. Sealing stamps ``sealed_at`` (the single permitted
        update) and, together with the database trigger, makes the entry and its
        lines immutable. Sealing is idempotent.
        """
        if self.pk is None:
            raise PostedRecordImmutable(
                "Only a persisted journal entry can be sealed."
            )
        if self.sealed_at is not None:
            return
        self.sealed_at = timezone.now()
        super(JournalEntry, self).save(using=using, update_fields=["sealed_at"])

    def delete(self, *args, **kwargs):
        raise PostedRecordImmutable(
            "A posted journal entry cannot be deleted. Post a linked reversal "
            "and replacement instead."
        )


class JournalLineManager(models.Manager):
    def bulk_create(self, objs, batch_size=None, ignore_conflicts=False, using=None):
        # Guard: lines cannot be bulk-added to a sealed journal entry. During
        # assembly (entry sealed_at is null) the atomic post_event boundary may
        # still create lines; once the entry is sealed, any line targeting it is
        # rejected here and by the database trigger.
        for obj in objs:
            if obj.entry_id is not None:
                try:
                    entry = obj.entry
                except JournalEntry.DoesNotExist:
                    continue
                if entry.sealed_at is not None:
                    raise PostedRecordImmutable(
                        "Lines cannot be added to a sealed journal entry. "
                        "Post a linked reversal and replacement instead."
                    )
        return super().bulk_create(
            objs, batch_size=batch_size,
            ignore_conflicts=ignore_conflicts, using=using,
        )


class JournalLine(models.Model):
    """Posted journal line. Immutable once created. Exact integer cents.

    ``account`` is PROTECT so a source account cannot be deleted out from under
    posted history. Amounts are non-negative minor units with an explicit
    debit/credit direction so no sign or binary float is ever stored.
    """

    objects = JournalLineManager()

    entry = models.ForeignKey(
        JournalEntry, on_delete=models.PROTECT, related_name="lines"
    )
    account = models.ForeignKey(
        LedgerAccount, on_delete=models.PROTECT, related_name="journal_lines"
    )
    direction = models.CharField(max_length=6, choices=JOURNAL_DIRECTION_CHOICES)
    amount_cents = models.PositiveBigIntegerField()
    currency = models.CharField(max_length=3, choices=CURRENCY_CHOICES, default=CURRENCY_USD)
    memo = models.TextField(blank=True)
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]
        db_table = "ledger_journal_line"

    def __str__(self):
        return f"{self.direction} {self.account_id} {self.amount_cents}"

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise PostedRecordImmutable(
                "A posted journal line cannot be edited. Post a linked reversal "
                "and replacement instead."
            )
        # Block adding a new line to a sealed journal entry. During assembly the
        # entry's sealed_at is null, so the atomic post_event boundary may create
        # its initial lines; after sealing, line insertion is rejected here and
        # by the database trigger.
        if self.entry_id is not None:
            try:
                entry = self.entry
            except JournalEntry.DoesNotExist:
                entry = None
            if entry is not None and entry.sealed_at is not None:
                raise PostedRecordImmutable(
                    "A line cannot be added to a sealed journal entry. Post a "
                    "linked reversal and replacement instead."
                )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PostedRecordImmutable(
            "A posted journal line cannot be deleted. Post a linked reversal "
            "and replacement instead."
        )


def _block_journal_delete(sender, instance, **kwargs):
    # Blocks QuerySet/bulk/admin/cascading deletes that bypass instance.delete().
    raise PostedRecordImmutable(
        "Posted journal records cannot be deleted through bulk, admin or "
        "cascading source deletion."
    )


from django.db.models.signals import pre_delete  # noqa: E402

pre_delete.connect(_block_journal_delete, sender=JournalEntry)
pre_delete.connect(_block_journal_delete, sender=JournalLine)


# --- M4-002: posting identity and audit linkage ------------------------------
# Controlling documents: M4_002_TICKET.md, M0_POSTING_RULES.md invariants,
# M0_ACCOUNTING_CONTRACT.md (Two scopes, Corrections), M3_M4_HANDOFF.md.
#
# PostingRecord is the durable business-event identity for one posting attempt
# (event_key + revision). It is the table that enforces event/revision
# uniqueness in the database (a unique constraint, not only a pre-insert
# query) and stores the canonical fact snapshot used to tell an identical
# repeat from a changed-facts conflict. A posted record's identity, status,
# snapshot and linked entry are immutable; only its evidence lineage may grow
# (additional evidence links to the same event and never creates a journal).

POSTING_STATUS_POSTED = "posted"
POSTING_STATUS_NO_POST = "no_post"
POSTING_STATUS_CHOICES = [
    (POSTING_STATUS_POSTED, "Posted journal entry created"),
    (POSTING_STATUS_NO_POST, "Confirmed no business posting (no journal created)"),
]


class PostingIdentityError(ValidationError):
    """A posting record's immutable identity was changed through an ordinary
    application path. Corrections are new linked revisions, not edits."""


class PostingRecord(models.Model):
    """Stable identity of one posted (or explicitly no-post) business event.

    ``event_key`` + ``revision`` is unique in the database. ``fact_snapshot``
    is the canonical posting-fact comparison (currency, economic date, entry
    type and exact lines) used by the posting service to return an identical
    repeat unchanged and to reject changed posting facts under the same
    identity as a conflict requiring a linked correction. ``entry`` is null
    only for an explicit confirmed no-post decision. ``evidence_refs`` is the
    append-only evidence lineage; additional matching evidence links here and
    never creates a second journal.
    """

    event_key = models.CharField(max_length=120)
    revision = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=8, choices=POSTING_STATUS_CHOICES)
    fact_snapshot = models.JSONField(default=dict)
    entry = models.OneToOneField(
        JournalEntry, on_delete=models.PROTECT, null=True, blank=True,
        related_name="posting_record",
    )
    evidence_refs = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["event_key", "revision"]
        db_table = "ledger_posting_record"
        constraints = [
            models.UniqueConstraint(
                fields=["event_key", "revision"],
                name="uniq_posting_event_revision",
            ),
        ]

    def __str__(self):
        return f"Posting {self.event_key} rev{self.revision} ({self.status})"

    def save(self, *args, **kwargs):
        if self.pk is not None:
            prior = PostingRecord.objects.filter(pk=self.pk).first()
            if prior is not None and (
                prior.event_key != self.event_key
                or prior.revision != self.revision
                or prior.status != self.status
                or prior.fact_snapshot != self.fact_snapshot
                or prior.entry_id != self.entry_id
            ):
                raise PostingIdentityError(
                    f"Posting record {self.event_key} rev{self.revision} has an "
                    f"immutable identity, status, fact snapshot or linked entry. "
                    f"Post a linked revision instead of editing it."
                )
        return super().save(*args, **kwargs)

    def attach_evidence(self, source_ref):
        """Append one evidence reference to this posting's lineage atomically.

        EvidenceLink is authoritative: the unique (posting_record, kind, ref)
        constraint makes concurrent appends preserve both links and duplicates
        idempotent. evidence_refs is a cached JSON view rebuilt from the links
        after every successful append. A missing row lock on SQLite is
        compensated by optimistic concurrency: the evidence_refs column is only
        overwritten when it still matches the value read, otherwise the append
        retries (bounded). No write is lost and retries are bounded. Extra
        dict fields and legacy JSON in ``source_ref`` are preserved in
        EvidenceLink.data. Legacy evidence_refs entries that have not yet been
        migrated to EvidenceLink are backfilled on first touch so they are never
        dropped.
        """
        if not isinstance(source_ref, dict) or not source_ref.get("kind") or not source_ref.get("ref"):
            raise ValidationError("Evidence reference needs a 'kind' and a 'ref'.")
        max_retries = 5
        last_error = None
        for attempt in range(max_retries):
            try:
                with transaction.atomic():
                    record = PostingRecord.objects.get(pk=self.pk)
                    # Backfill legacy evidence_refs into EvidenceLink so nothing
                    # is dropped when the cached JSON column is rebuilt.
                    for ref in record.evidence_refs or []:
                        if isinstance(ref, dict) and ref.get("kind") and ref.get("ref"):
                            EvidenceLink.objects.get_or_create(
                                posting_record=record,
                                kind=ref["kind"],
                                ref=ref["ref"],
                                defaults={"data": dict(ref)},
                            )
                    link, _created = EvidenceLink.objects.get_or_create(
                        posting_record=record,
                        kind=source_ref["kind"],
                        ref=source_ref["ref"],
                        defaults={"data": dict(source_ref)},
                    )
                    if not _created:
                        # Duplicate append is idempotent: never overwrite the
                        # originally stored data.
                        pass
                    new_refs = [link.data for link in record.evidence_links.all()]
                    current = record.evidence_refs or []
                    updated = PostingRecord.objects.filter(
                        pk=record.pk, evidence_refs=current
                    ).update(evidence_refs=new_refs)
                    if updated:
                        self.refresh_from_db()
                        return self
                    # evidence_refs changed under us: retry with fresh data.
                    raise IntegrityError("concurrent evidence_refs change")
            except (IntegrityError, OperationalError) as exc:
                last_error = exc
                if attempt == max_retries - 1:
                    raise
                # SQLite returns SQLITE_BUSY immediately (ignoring busy_timeout)
                # when two read-then-write transactions deadlock on the WAL write
                # lock, so immediate retries can all collide with the same holder.
                # A bounded wait lets the competing writer commit; the retry then
                # re-reads fresh data. Retries remain bounded and no append is lost.
                time.sleep(0.05 * (attempt + 1))
        raise last_error

    def delete(self, *args, **kwargs):
        raise PostedRecordImmutable(
            "A posting record cannot be deleted; post a linked revision instead."
        )


def _block_posting_record_delete(sender, instance, **kwargs):
    raise PostedRecordImmutable(
        "Posting records cannot be deleted through bulk, admin or cascading "
        "source deletion; post a linked revision instead."
    )


pre_delete.connect(_block_posting_record_delete, sender=PostingRecord)


# --- M4-004: corrections and period impact ------------------------------------
# Controlling documents: M4_004_TICKET.md, M0_ACCOUNTING_CONTRACT.md (Corrections
# and closed periods; $400 -> $300 and $60/$40 examples), M0_INVOICE_CONTRACT.md,
# M3_M4_HANDOFF.md, V1_PORTABILITY.md.
#
# These are operational review records, not posted ledger records. A correction
# never edits or deletes a posted journal entry, posting record, source row or
# saved export; it only appends a PeriodImpact and, where a reconciled period is
# affected, moves a StatementReconciliation to Needs Recheck while retaining its
# prior review and saved export metadata. A formally locked period blocks the
# correction command rather than mutating silently (M4-PERIOD-001 stays OPEN; no
# lock/unlock/adjustment workflow or tax-close policy is invented here).

RECONCILIATION_RECONCILED = "reconciled"
RECONCILIATION_NEEDS_RECHECK = "needs_recheck"
RECONCILIATION_LOCKED = "locked"
RECONCILIATION_STATUS_CHOICES = [
    (RECONCILIATION_RECONCILED, "Reconciled"),
    (RECONCILIATION_NEEDS_RECHECK, "Needs Recheck (prior review retained)"),
    (RECONCILIATION_LOCKED, "Formally locked (corrections blocked pending review)"),
]



class EvidenceLink(models.Model):
    """Append-only evidence link for a PostingRecord. Each (posting_record,
    kind, ref) combination is unique, ensuring concurrent appends preserve
    both links and duplicates are idempotent. The full source-ref dict is kept
    in ``data`` so extra fields and legacy JSON are never lost."""

    posting_record = models.ForeignKey(
        PostingRecord, on_delete=models.CASCADE, related_name="evidence_links"
    )
    kind = models.CharField(max_length=50)
    ref = models.CharField(max_length=200)
    data = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ["posting_record", "kind", "ref"]
        ordering = ["created_at"]


class EvidenceLinkManager(models.Manager):
    pass

class StatementReconciliation(Timestamped):
    """One account's statement reconciliation checkpoint.

    Represents an existing reconciled period for a single real account. A
    correction that touches this account/date range moves the checkpoint to Needs
    Recheck while preserving the prior review (`prior_review`) and the saved
    export identity (`export_metadata`). A formally locked checkpoint blocks a
    correction command instead of silently mutating it. M6 owns the real
    reconciliation workflow; until then this record proves the M4 contract
    synthetically.
    """

    account = models.ForeignKey(
        FinancialAccount, on_delete=models.PROTECT, related_name="reconciliations"
    )
    period_start = models.DateField()
    period_end = models.DateField()
    status = models.CharField(
        max_length=16, choices=RECONCILIATION_STATUS_CHOICES, default=RECONCILIATION_RECONCILED
    )
    reviewed_by = models.CharField(max_length=150, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    locked_at = models.DateTimeField(null=True, blank=True)
    # Retained copy of the reconciliation review before it was moved to Needs
    # Recheck, so the prior reconciliation record is never lost.
    prior_review = models.JSONField(default=dict, blank=True)
    # Saved export identity (generation time, correction history) kept so a
    # historical export remains identifiable after a recheck.
    export_metadata = models.JSONField(default=dict, blank=True)
    note = models.TextField(blank=True)

    class Meta:
        ordering = ["account", "period_start"]
        constraints = [
            models.CheckConstraint(
                check=models.Q(period_start__lte=models.F("period_end")),
                name="reconciliation_period_ordered",
            ),
        ]

    def __str__(self):
        return (
            f"Reconciliation {self.account.name} "
            f"{self.period_start}..{self.period_end} ({self.status})"
        )


class PeriodImpact(Timestamped):
    """Append-only record of the account/date range a correction affected.

    Written once per correction command (reversal-and-replacement or linked
    adjustment). It is the durable handle M6/M7 reconciliation and report
    invalidation must consume; until those exist the integration is labeled
    pending. It never changes a posted record.
    """

    event_key = models.CharField(max_length=120, db_index=True)
    revision = models.PositiveIntegerField()
    strategy = models.CharField(max_length=24)
    actor = models.CharField(max_length=150)
    reason = models.TextField()
    account_codes = models.JSONField(default=list)
    date_from = models.DateField()
    date_to = models.DateField()

    class Meta:
        ordering = ["event_key", "revision"]

    def __str__(self):
        return f"Period impact {self.event_key} rev{self.revision} ({self.strategy})"


# --- M4-005 C3: durable reviewed historical backfill batches -------------------
# Controlling documents: M4_005_TICKET.md (guided backfill preview/confirm),
# M0_CUTOVER_CONTRACT.md (Registers/checkpoints/backfill), V1_PORTABILITY.md
# (stable IDs, exact source links, correction history).
#
# One reviewed guided batch is one durable record: the account and verified
# opening checkpoint it was confirmed against, the exact preview signature it
# was confirmed with, and per item the source receipt identity linked to the
# posted event and its opening bridge. The browser never supplies an event key,
# revision or journal line; these rows record what the guided command actually
# posted, so the batch stays inspectable and correctable as one reviewed unit.

class HistoricalBackfillBatch(Timestamped):
    """One owner-reviewed historical backfill batch (M4-005 C3).

    ``review_signature`` is the signature of the read-only preview the owner
    was shown; an exact repeat of that confirmation recognizes this row instead
    of posting anything new. The preserved anchor facts (date, verified closing
    balance, checkpoint revision and source ref) name the exact opening
    checkpoint the batch's bridges were balanced against.
    """

    batch_key = models.CharField(max_length=160, unique=True)
    account = models.ForeignKey(
        FinancialAccount, on_delete=models.PROTECT, related_name="backfill_batches"
    )
    anchor_date = models.DateField()
    anchor_balance_cents = models.PositiveBigIntegerField()
    anchor_revision = models.PositiveIntegerField()
    anchor_source_ref = models.CharField(max_length=500, blank=True)
    currency = models.CharField(max_length=3, choices=CURRENCY_CHOICES, default=CURRENCY_USD)
    reviewer = models.CharField(max_length=150)
    reason = models.TextField()
    review_signature = models.CharField(max_length=64)

    class Meta:
        ordering = ["-created_at"]
        db_table = "ledger_backfill_batch"
        constraints = [
            models.UniqueConstraint(
                fields=["account", "review_signature"],
                name="backfill_batch_review_unique",
            ),
        ]

    def __str__(self):
        return (
            f"Backfill batch {self.batch_key}: account {self.account_id} "
            f"anchor {self.anchor_date} rev{self.anchor_revision}"
        )


class HistoricalBatchItem(models.Model):
    """One source receipt inside one reviewed backfill batch (M4-005 C3).

    It records the reviewed source identity (the receipt), the posting identity
    the batch derived from it (``event_key``, never caller-supplied), the
    original economic date and amount, and the exact journal entries the batch
    posted: the historical event and its linked balance-only opening bridge.
    Later corrections advance the posting chain; this row keeps the batch's
    original links intact, and the current chain stays inspectable through the
    posting records.
    """

    batch = models.ForeignKey(
        HistoricalBackfillBatch, on_delete=models.PROTECT, related_name="items"
    )
    payment = models.ForeignKey(
        ClientPayment, on_delete=models.PROTECT, related_name="backfill_batch_items"
    )
    event_key = models.CharField(max_length=120)
    economic_date = models.DateField()
    amount_cents = models.PositiveBigIntegerField()
    entry = models.ForeignKey(
        JournalEntry, on_delete=models.PROTECT, related_name="backfill_items"
    )
    bridge_entry = models.ForeignKey(
        JournalEntry, on_delete=models.PROTECT, null=True, blank=True,
        related_name="backfill_bridge_items",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["economic_date", "payment_id"]
        db_table = "ledger_backfill_batch_item"
        constraints = [
            models.UniqueConstraint(fields=["batch", "payment"], name="backfill_item_batch_payment_unique"),
            models.UniqueConstraint(fields=["event_key"], name="backfill_item_event_unique"),
        ]

    def __str__(self):
        return (
            f"Backfill item {self.event_key}: receipt {self.payment_id} "
            f"{self.economic_date} {self.amount_cents}"
        )


class HistoricalBatchCorrection(models.Model):
    """A reviewed, source-backed correction of one backfilled batch source (M4-005 C3).

    The owner states the corrected source facts — the exact amount, the component
    split, the evidence and the reason. Everything the journal needs is derived by
    the server from those facts plus the durable batch item and the current
    verified checkpoint: the corrected event lines, the revision being corrected,
    the linked bridge correction and the anchor it must keep balanced. Nothing here
    rewrites the original receipt or its accepted review row: the original source
    and the original posting stay exactly as they were, and this row is the durable
    current result of that source, linked to both the reviewed source and the new
    journal revision.
    """

    correction_key = models.CharField(max_length=180, unique=True)
    batch = models.ForeignKey(
        HistoricalBackfillBatch, on_delete=models.PROTECT, related_name="corrections"
    )
    item = models.ForeignKey(
        HistoricalBatchItem, on_delete=models.PROTECT, related_name="corrections"
    )
    payment = models.ForeignKey(
        ClientPayment, on_delete=models.PROTECT, related_name="backfill_corrections"
    )
    event_key = models.CharField(max_length=120)
    previous_revision = models.PositiveIntegerField()
    revision = models.PositiveIntegerField()
    entry = models.ForeignKey(
        JournalEntry, on_delete=models.PROTECT, null=True, blank=True,
        related_name="backfill_corrections",
    )
    bridge_entry = models.ForeignKey(
        JournalEntry, on_delete=models.PROTECT, null=True, blank=True,
        related_name="backfill_bridge_corrections",
    )
    posting_record = models.ForeignKey(
        PostingRecord, on_delete=models.PROTECT, null=True, blank=True,
        related_name="backfill_corrections",
    )
    previous_amount_cents = models.PositiveBigIntegerField()
    amount_cents = models.PositiveBigIntegerField()
    components = models.JSONField()
    evidence = models.JSONField()
    reviewed_facts = models.JSONField()
    correction_signature = models.CharField(max_length=64)
    reviewer = models.CharField(max_length=150)
    reason = models.TextField()
    reviewed_on = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "pk"]
        db_table = "ledger_backfill_correction"
        constraints = [
            models.UniqueConstraint(
                fields=["item", "correction_signature"],
                name="backfill_correction_item_signature_unique",
            ),
        ]

    def __str__(self):
        return (
            f"Backfill correction {self.correction_key}: {self.event_key} "
            f"rev{self.previous_revision} -> rev{self.revision} "
            f"{self.previous_amount_cents} -> {self.amount_cents}"
        )


class HistoricalExpenseBatchItem(models.Model):
    """One reviewed pre-anchor expense inside one reviewed backfill batch (M6-004).

    ``HistoricalBatchItem`` is keyed on a ``ClientPayment`` and cannot record an
    expense, so this row is its expense counterpart. It records the durable source
    identity the batch reviewed (the register movement and the expense review its
    confirmation produced), the posting identity the batch derived from it
    (``event_key``, never caller-supplied), the original economic date and reviewed
    gross amount, and the exact journal entries the batch posted: the historical
    event at its original date and its linked balance-only opening bridge at the
    anchor. When the item is dated exactly on the checkpoint's closing date it also
    records the owner's reviewed decision that the activity was included in that
    verified closing balance, and the acknowledgement that carried it
    (``DECISIONS.md`` DEC-M6-ANCHOR-001). The batch row, the capture, the review, the
    posting and this row are written in one transaction, so a confirmed historical
    expense is one inspectable unit with durable lineage the backfill history reads
    directly.
    """

    batch = models.ForeignKey(
        HistoricalBackfillBatch, on_delete=models.PROTECT, related_name="expense_items"
    )
    movement = models.ForeignKey(
        "StatementMovement", on_delete=models.PROTECT, related_name="backfill_expense_items"
    )
    expense_review = models.OneToOneField(
        "ExpenseReview", on_delete=models.PROTECT, related_name="backfill_expense_item",
        help_text="The durable review this batch confirmation produced; one reviewed "
                  "expense review belongs to at most one batch item.",
    )
    event_key = models.CharField(max_length=120)
    economic_date = models.DateField()
    amount_cents = models.PositiveBigIntegerField(
        help_text="The gross capture amount the batch reviewed at the original date."
    )
    currency = models.CharField(max_length=3, choices=CURRENCY_CHOICES, default=CURRENCY_USD)
    entry = models.ForeignKey(
        JournalEntry, on_delete=models.PROTECT, related_name="expense_backfill_items"
    )
    bridge_entry = models.ForeignKey(
        JournalEntry, on_delete=models.PROTECT, null=True, blank=True,
        related_name="expense_backfill_bridge_items",
    )
    reviewed_in_closing_balance = models.BooleanField(
        default=False,
        help_text="True only when the owner explicitly reviewed this item as included in "
                  "the verified statement closing balance of its checkpoint date "
                  "(DECISIONS.md DEC-M6-ANCHOR-001): a closing balance covers the statement "
                  "through its closing date, and such an item posts at that date with its "
                  "bridge at the same date. Inclusion is recorded from the reviewed "
                  "decision, never inferred from the date alone.",
    )
    closing_balance_acknowledgement = models.CharField(
        max_length=64, blank=True,
        help_text="The acknowledgement token the confirmation carried, bound to the exact "
                  "preview signature and checkpoint facts the owner reviewed. Empty when the "
                  "item is dated strictly before the closing date, where no such decision "
                  "was needed.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["economic_date", "id"]
        db_table = "ledger_backfill_expense_item"
        constraints = [
            models.UniqueConstraint(
                fields=["batch", "movement"],
                name="backfill_expense_item_batch_movement_unique",
            ),
            models.UniqueConstraint(
                fields=["event_key"], name="backfill_expense_item_event_unique"
            ),
        ]

    def __str__(self):
        return (
            f"Backfill expense item {self.event_key}: movement {self.movement_id} "
            f"{self.economic_date} {self.amount_cents}"
        )


# --- M5-001: Expense capture and evidence -------------------------------------
# Controlling documents: M5_ROADMAP.md (First dispatch draft — M5-001),
# M0_SCOPE.md (Expenses, mileage, and banking), M0_POSTING_RULES.md,
# M0_ACCOUNTING_CONTRACT.md (Two scopes), M0_RETENTION.md, DECISIONS.md
# (DEC-EXP-001–003).
# Boundary: capture and evidence only. No review confirmation, no ledger
# posting, no reimbursement integration, no vendor refunds (M5-002+). A
# capture or attachment creates zero journal entries.
#
# Chosen link and migration behavior (recorded per the ticket):
# - ExpenseCapture is the stable source identity for ordinary expenses.
# - Migration 0044 backfills one linked capture for every existing
#   ReimbursablePurchase (purchase facts copied, never moved), so ordinary
#   expenses and linked reimbursables share one identity for later review.
#   Existing purchase rows, allocations, receipts, corrections, and issued
#   invoice references keep working unchanged as compatibility fixtures.
# - New reimbursable purchases are created through the existing M2 path;
#   linking them into this identity is the M5-003 reimbursement-integration
#   ticket's job (core.expenses.ensure_capture_for_purchase is the seam).


EXPENSE_REVIEW_NEEDS_REVIEW = "needs_review"
EXPENSE_REVIEW_REVIEWED = "reviewed"
EXPENSE_REVIEW_CHOICES = [
    (EXPENSE_REVIEW_NEEDS_REVIEW, "Needs Review"),
    (EXPENSE_REVIEW_REVIEWED, "Reviewed"),
]


class ExpenseCapture(Timestamped):
    """A quick expense capture: date, vendor/description, exact amount,
    optional purpose/category/payment source, optional receipt later.

    Stable source ID. Capture creates zero journal entries. The unique
    ``capture_token`` makes a retried capture request return the existing
    capture instead of duplicating it, while a fresh form (new token) allows
    a separate intentional purchase of the same amount. Money is integer
    minor units (cents); never binary float. ``review_status`` stays
    needs_review for all of M5-001; only M5-002 review may set reviewed.
    """

    capture_token = models.CharField(max_length=64, unique=True)
    capture_date = models.DateField()
    vendor = models.CharField(max_length=300, blank=True)
    description = models.CharField(max_length=500, blank=True)
    amount_cents = models.PositiveBigIntegerField()
    currency = models.CharField(max_length=3, choices=CURRENCY_CHOICES, default=CURRENCY_USD)
    business_purpose = models.CharField(max_length=500, blank=True)
    category = models.ForeignKey(
        ExpenseCategory, on_delete=models.PROTECT, null=True, blank=True,
        related_name="expense_captures",
    )
    payment_source = models.ForeignKey(
        PaymentSource, on_delete=models.PROTECT, null=True, blank=True,
        related_name="expense_captures",
    )
    funding_account = models.ForeignKey(
        FinancialAccount, on_delete=models.PROTECT, null=True, blank=True,
        related_name="expense_captures",
        help_text="Actual funding account when known; empty means funding needs review.",
    )
    linked_purchase = models.OneToOneField(
        ReimbursablePurchase, on_delete=models.PROTECT, null=True, blank=True,
        related_name="expense_capture",
        help_text="Set for captures backfilled from existing client purchases; the shared reimbursable identity.",
    )
    review_status = models.CharField(
        max_length=16, choices=EXPENSE_REVIEW_CHOICES, default=EXPENSE_REVIEW_NEEDS_REVIEW
    )

    class Meta:
        ordering = ["-capture_date", "-created_at"]

    def __str__(self):
        label = self.vendor or self.description
        return (
            f"{self.capture_date} ${self.amount_cents // 100}.{self.amount_cents % 100:02d} "
            f"{label[:30]}"
        )

    def clean(self):
        super().clean()
        if self.amount_cents is not None and self.amount_cents <= 0:
            raise ValidationError("Capture amount must be positive.")
        if not (self.vendor or "").strip() and not (self.description or "").strip():
            raise ValidationError("Enter a vendor or a description.")

    @property
    def derived_event_key(self):
        """Stable posting seam reserved for M5-002 (never used by M5-001).

        Mirrors the M4 derived-key pattern (evt-receipt-{pk}); the capture
        pk is the stable identity behind it. M5-001 writes no journal entry.
        """
        return f"evt-expense-{self.pk}"

    @property
    def current_evidence(self):
        """The current (active) receipt file for this capture, or None."""
        return self.receipts.filter(is_current=True).first()

    @property
    def has_current_evidence(self):
        """Evidence for a capture, or for its linked purchase's receipt."""
        if self.current_evidence is not None:
            return True
        if self.linked_purchase_id is not None:
            return self.linked_purchase.receipts.filter(is_current=True).exists()
        return False

    @property
    def missing_review_items(self):
        """Plain-language list of what still needs review (derived view)."""
        items = []
        if not (self.business_purpose or "").strip():
            items.append("purpose")
        if self.category_id is None:
            items.append("category")
        if self.payment_source_id is None and self.funding_account_id is None:
            items.append("payment source")
        if not self.has_current_evidence:
            items.append("receipt")
        return items


class ExpenseReceiptFile(models.Model):
    """A stored receipt file for an ExpenseCapture (protected storage).

    Same protection rules as ReceiptDocument: SHA-256 hash and byte length
    recorded, bytes outside Git in protected app data, served only after
    owner authentication, multiple revisions preserved with is_current
    marking the active one.
    """

    capture = models.ForeignKey(
        ExpenseCapture, on_delete=models.CASCADE, related_name="receipts"
    )
    filename = models.CharField(max_length=300)
    content_type = models.CharField(max_length=100, default="application/octet-stream")
    byte_length = models.PositiveBigIntegerField()
    sha256_hex = models.CharField(max_length=64)
    storage_path = models.CharField(max_length=500)
    uploaded_at = models.DateTimeField(auto_now_add=True)
    is_current = models.BooleanField(default=True)

    class Meta:
        ordering = ["-uploaded_at"]

    def __str__(self):
        return f"Expense receipt for {self.capture_id}: {self.filename} ({self.byte_length}B)"


# --- M5-002: reviewed expense classification, split and posting link ----------
# Controlling documents: M5_002_TICKET.md, M0_SCOPE.md (Expenses, mileage, and
# banking: capture, classification, exact splits), M0_ACCOUNTING_CONTRACT.md
# ("Two scopes, one source event" and the posting examples), M0_POSTING_RULES.md
# (source preservation, human confirmation, balanced unique posting),
# M0_RETENTION.md and V1_PORTABILITY.md (durable original evidence, traceable
# reviewed facts).
#
# This row is the durable reviewed decision behind one capture: what the purchase
# was for, the exact business/personal cents, the actual funding account, the
# business expense category when one applies, who reviewed it, when, and the
# canonical posting it produced (or the audited decision that no business posting
# exists). The capture keeps the original facts untouched. The review service,
# routes and freshness recheck are later M5-002 steps; correction history is
# M5-004 and appends new rows instead of editing this one.

EXPENSE_CLASS_BUSINESS = "business"
EXPENSE_CLASS_PERSONAL = "personal"
EXPENSE_CLASS_MIXED = "mixed"
EXPENSE_CLASSIFICATION_CHOICES = [
    (EXPENSE_CLASS_BUSINESS, "Business"),
    (EXPENSE_CLASS_PERSONAL, "Personal"),
    (EXPENSE_CLASS_MIXED, "Business and personal (mixed)"),
]


class ExpenseReviewImmutableError(ValidationError):
    """An accepted expense review was edited or deleted through an ordinary
    application path. Reviewed posted facts change only through the M5-004
    correction workflow."""


class ExpenseReview(models.Model):
    """The durable, immutable owner review behind one expense capture.

    Written only by the accepted M5-002 review/confirm service together with the
    posting it reviewed. It freezes the capture amount and currency it was
    accepted against (source preservation), the approved classification, the
    exact business/personal cents, the actual funding account and its ownership
    at review time, the business expense ledger category when the business part
    is non-zero, and the canonical PostingRecord identity it produced.
    ``preview_digest`` is a SHA-256 over the persisted source, evidence and
    posting facts the owner's preview was built from; confirmation rechecks it so
    a stale preview cannot post, and an identical replay can be recognized.

    A wholly personal purchase on personal funding is an audited *no-post*
    decision: ``no_business_posting`` is true, the expense category is null, zero
    journal lines exist, and ``posting_record`` is the explicit no-post decision
    record. It is never recorded as a blank or guessed journal, and the review row
    is never saved without that canonical link.
    The absence of this row means "unreviewed": nothing here is inferred,
    defaulted or split proportionally.
    """

    capture = models.OneToOneField(
        ExpenseCapture, on_delete=models.PROTECT, related_name="expense_review",
        help_text="One review per capture; the capture's own facts stay unchanged.",
    )
    # Frozen capture facts the review was accepted against.
    capture_amount_cents = models.PositiveBigIntegerField()
    currency = models.CharField(max_length=3, choices=CURRENCY_CHOICES, default=CURRENCY_USD)
    # The approved decision itself.
    classification = models.CharField(max_length=16, choices=EXPENSE_CLASSIFICATION_CHOICES)
    business_cents = models.PositiveBigIntegerField(default=0)
    personal_cents = models.PositiveBigIntegerField(default=0)
    funding_account = models.ForeignKey(
        FinancialAccount, on_delete=models.PROTECT, related_name="expense_reviews",
        help_text="The actual funding account the owner confirmed, never a guess.",
    )
    funding_ownership = models.CharField(
        max_length=16, choices=ACCOUNT_OWNERSHIP_CHOICES,
        help_text="Ownership of that account at review time: business funding settles "
                  "in the account's own ledger, personal funding settles against "
                  "Owner Contribution.",
    )
    expense_ledger = models.ForeignKey(
        LedgerAccount, on_delete=models.PROTECT, null=True, blank=True,
        related_name="expense_reviews",
        help_text="Business expense ledger category for the business part; null only "
                  "when the purchase is wholly personal.",
    )
    no_business_posting = models.BooleanField(
        default=False,
        help_text="Audited decision that this reviewed purchase creates no business "
                  "journal lines: personal use of personal funds.",
    )
    # Preview binding and the canonical posting identity it confirmed.
    preview_digest = models.CharField(
        max_length=64,
        help_text="SHA-256 hex over the persisted source, evidence and posting facts "
                  "the confirmed preview was built from.",
    )
    event_key = models.CharField(max_length=120)
    revision = models.PositiveIntegerField(default=1)
    posting_record = models.ForeignKey(
        PostingRecord, on_delete=models.PROTECT,
        related_name="expense_reviews",
        help_text="Canonical posting (or explicit no-post) record produced from these "
                  "reviewed facts. The review row is written only once that record "
                  "exists, in the same transaction: a review is never stored half "
                  "linked, and this link is never rewritten.",
    )
    reviewed_by = models.CharField(max_length=150)
    reviewed_at = models.DateTimeField(auto_now_add=True)
    note = models.TextField(blank=True)

    class Meta:
        ordering = ["-reviewed_at", "capture_id"]
        db_table = "ledger_expense_review"
        constraints = [
            models.CheckConstraint(
                check=models.Q(capture_amount_cents__gt=0),
                name="expense_review_capture_amount_positive",
            ),
            models.CheckConstraint(
                check=models.Q(business_cents__gte=0, personal_cents__gte=0),
                name="expense_review_split_nonnegative",
            ),
            models.CheckConstraint(
                check=models.Q(
                    business_cents=models.F("capture_amount_cents")
                    - models.F("personal_cents")
                ),
                name="expense_review_split_equals_capture",
            ),
            models.CheckConstraint(
                check=(
                    models.Q(
                        classification=EXPENSE_CLASS_BUSINESS,
                        personal_cents=0,
                        business_cents=models.F("capture_amount_cents"),
                    )
                    | models.Q(
                        classification=EXPENSE_CLASS_PERSONAL,
                        business_cents=0,
                        personal_cents=models.F("capture_amount_cents"),
                    )
                    | models.Q(
                        classification=EXPENSE_CLASS_MIXED,
                        business_cents__gt=0,
                        personal_cents__gt=0,
                    )
                ),
                name="expense_review_classification_matches_split",
            ),
            models.CheckConstraint(
                check=(
                    models.Q(business_cents=0)
                    | models.Q(expense_ledger__isnull=False)
                ),
                name="expense_review_business_part_has_category",
            ),
            models.CheckConstraint(
                check=(
                    models.Q(
                        no_business_posting=True,
                        business_cents=0,
                        funding_ownership=OWNERSHIP_PERSONAL,
                    )
                    | models.Q(no_business_posting=False, business_cents__gt=0)
                    | models.Q(
                        no_business_posting=False,
                        business_cents=0,
                        funding_ownership=OWNERSHIP_BUSINESS,
                    )
                ),
                name="expense_review_no_post_is_personal_funded_personal_use",
            ),
        ]

    def __str__(self):
        return (
            f"Expense review {self.capture_id}: {self.classification} "
            f"business {self.business_cents} personal {self.personal_cents}"
        )

    def clean(self):
        super().clean()
        errors = {}
        if self.business_cents is not None and self.business_cents < 0:
            errors["business_cents"] = "Business cents cannot be negative."
        if self.personal_cents is not None and self.personal_cents < 0:
            errors["personal_cents"] = "Personal cents cannot be negative."
        if (
            self.capture_amount_cents is not None
            and self.business_cents is not None
            and self.personal_cents is not None
            and self.business_cents + self.personal_cents != self.capture_amount_cents
        ):
            raise ValidationError(
                "The reviewed business and personal cents must add up to the captured "
                "amount exactly; a one-cent difference means the split needs another "
                "look."
            )
        if self.classification == EXPENSE_CLASS_MIXED and not (
            self.business_cents and self.personal_cents
        ):
            errors["classification"] = (
                "A mixed purchase needs a positive business and a positive personal part."
            )
        if self.classification == EXPENSE_CLASS_BUSINESS and self.personal_cents:
            errors["classification"] = (
                "A business-classified purchase cannot carry personal cents."
            )
        if self.classification == EXPENSE_CLASS_PERSONAL and self.business_cents:
            errors["classification"] = (
                "A personal-classified purchase cannot carry business cents."
            )
        if self.business_cents and self.expense_ledger_id is None:
            errors["expense_ledger"] = (
                "Choose the business expense category before posting the business part."
            )
        if self.business_cents == 0 and self.expense_ledger_id is not None:
            errors["expense_ledger"] = (
                "A wholly personal purchase has no business expense category to record."
            )
        if (
            self.no_business_posting
            and (self.business_cents or self.funding_ownership != OWNERSHIP_PERSONAL)
        ):
            errors["no_business_posting"] = (
                "Only personal use of a personally funded purchase is a no-business-"
                "posting decision; a business-funded personal purchase is an Owner Draw."
            )
        if not self.no_business_posting and (
            self.business_cents == 0 and self.funding_ownership == OWNERSHIP_PERSONAL
        ):
            errors["no_business_posting"] = (
                "Personal use of personal funds records the audited no-business-posting "
                "decision."
            )
        if not (self.preview_digest or "").strip():
            errors["preview_digest"] = "The review must retain its posting preview digest."
        if not (self.reviewed_by or "").strip():
            errors["reviewed_by"] = "Record who reviewed this purchase."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.pk is not None:
            prior = ExpenseReview.objects.filter(pk=self.pk).first()
            if prior is not None and (
                prior.capture_id != self.capture_id
                or prior.capture_amount_cents != self.capture_amount_cents
                or prior.currency != self.currency
                or prior.classification != self.classification
                or prior.business_cents != self.business_cents
                or prior.personal_cents != self.personal_cents
                or prior.funding_account_id != self.funding_account_id
                or prior.funding_ownership != self.funding_ownership
                or prior.expense_ledger_id != self.expense_ledger_id
                or prior.no_business_posting != self.no_business_posting
                or prior.preview_digest != self.preview_digest
                or prior.event_key != self.event_key
                or prior.revision != self.revision
                or prior.reviewed_by != self.reviewed_by
                or prior.reviewed_at != self.reviewed_at
                # The canonical posting link is written with the row, from the
                # posting that committed in the same transaction. It is never
                # filled in later and never rewritten.
                or prior.posting_record_id != self.posting_record_id
            ):
                raise ExpenseReviewImmutableError(
                    f"Expense review for capture {self.capture_id} is immutable. "
                    f"Correct the reviewed facts through the correction workflow "
                    f"instead of editing them."
                )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ExpenseReviewImmutableError(
            "An expense review cannot be deleted; record a corrected review instead."
        )


def _block_expense_review_delete(sender, instance, **kwargs):
    raise ExpenseReviewImmutableError(
        "Expense reviews cannot be deleted through bulk, admin or cascading source "
        "deletion; record a corrected review instead."
    )


pre_delete.connect(_block_expense_review_delete, sender=ExpenseReview)


# --- M5-004 step 1: recorded vendor refunds and expense corrections ----------
# Controlling documents: M5_004_TICKET.md (vendor refunds and expense
# corrections), M0_POSTING_RULES.md (purchase refund rows: partial refunds and
# their offsets; source preservation, human confirmation, balanced unique
# posting), M0_ACCOUNTING_CONTRACT.md ("Posting examples" and "Corrections and
# closed periods": a vendor cash move is separate from a correction),
# M0_RETENTION.md and V1_PORTABILITY.md (original evidence, exact splits and
# correction history).
#
# These two rows are immutable posted-decision facts, written only by the M5-004
# confirm service together with the PostingRecord each produced, in the same
# transaction. This step is schema only: it records the durable refund/correction
# decision, its exact business/personal cents against the original reviewed
# charge, the destination or reversal/replacement posting, the actor, reason,
# preview digest and canonical posting link. It does not add the guided service,
# routes, remaining-cap enforcement or period-lock/reconciliation recheck (later
# M5-004 steps), which build on the frozen M4 posting and correction boundaries.
# Neither model is a journal line, and no ledger rows are created here.

class ExpenseRefundImmutableError(ValidationError):
    """A recorded vendor refund was edited or deleted through an ordinary
    application path. Refund facts change only through the M5-004 correction
    workflow."""


class ExpenseCorrectionImmutableError(ValidationError):
    """A recorded expense correction was edited or deleted through an ordinary
    application path. Corrected facts change only through a later correction,
    never by editing this row."""


class ExpenseRefund(models.Model):
    """A separate dated vendor refund against one reviewed expense purchase.

    The refund is its own economic event, linked to the reviewed expense
    (``review``) and the original posting it offsets (``original_posting``), and
    bound to the account the money actually landed in (``destination_account``:
    for a card charge, the card liability account). The exact business/personal
    cents must add up to the refund amount exactly, and the refund amount is
    positive; the split mirrors the original reviewed classification.
    ``billing_review_required`` marks a refund whose interaction with already
    issued client billing the frozen contracts cannot resolve: such a refund
    stays in Needs Review and never silently adjusts issued billing
    (M5_004_TICKET.md: an affected recoverable is an explicit review item). The
    canonical ``posting_record`` is written with this row in the same transaction
    and is never rewritten. ``request_id`` is the stable idempotency key for a
    replay-safe confirmation.
    """

    request_id = models.UUIDField(
        unique=True,
        help_text="Stable idempotency key: a retried confirmation with the same "
                  "request_id must not create a second refund.",
    )
    review = models.ForeignKey(
        ExpenseReview, on_delete=models.PROTECT, related_name="vendor_refunds",
        help_text="The reviewed expense purchase this vendor refund is against.",
    )
    original_posting = models.ForeignKey(
        PostingRecord, on_delete=models.PROTECT, related_name="+",
        help_text="The canonical posting of the original charge this refund offsets.",
    )
    received_on = models.DateField(
        help_text="The economic date the vendor money was actually received.",
    )
    destination_account = models.ForeignKey(
        FinancialAccount, on_delete=models.PROTECT, related_name="+",
        help_text="The account the refund money actually landed in (for a card "
                  "charge, the card liability account), never a guess.",
    )
    # Integer minor units; the exact refund split mirrors the reviewed purchase.
    amount_cents = models.PositiveBigIntegerField()
    business_cents = models.PositiveBigIntegerField(default=0)
    personal_cents = models.PositiveBigIntegerField(default=0)
    currency = models.CharField(max_length=3, choices=CURRENCY_CHOICES, default=CURRENCY_USD)
    billing_review_required = models.BooleanField(
        default=False,
        help_text="True when this refund touches already-issued client billing the "
                  "frozen contracts cannot resolve; such a refund stays in Needs "
                  "Review and never silently adjusts issued billing.",
    )
    evidence = models.TextField(
        blank=True,
        help_text="Where the refund evidence lives (vendor notice, statement line), "
                  "preserved with the original source.",
    )
    # Audit trail and preview binding.
    actor = models.CharField(max_length=150)
    reason = models.TextField()
    preview_digest = models.CharField(
        max_length=64,
        help_text="SHA-256 hex over the persisted source, split and posting facts the "
                  "confirmed preview was built from.",
    )
    posting_record = models.OneToOneField(
        PostingRecord, on_delete=models.PROTECT, related_name="+",
        help_text="The canonical posting this refund produced, written with this row "
                  "in the same transaction and never rewritten.",
    )
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-recorded_at"]
        db_table = "ledger_expense_refund"
        constraints = [
            models.CheckConstraint(
                check=models.Q(amount_cents__gt=0),
                name="expense_refund_amount_positive",
            ),
            models.CheckConstraint(
                check=models.Q(business_cents__gte=0, personal_cents__gte=0),
                name="expense_refund_split_nonnegative",
            ),
            models.CheckConstraint(
                check=models.Q(
                    amount_cents=models.F("business_cents") + models.F("personal_cents")
                ),
                name="expense_refund_split_equals_amount",
            ),
        ]

    def __str__(self):
        return (
            f"Vendor refund {self.request_id} for review {self.review_id}: "
            f"{self.amount_cents}c business {self.business_cents} personal "
            f"{self.personal_cents} on {self.received_on}"
        )

    def clean(self):
        super().clean()
        errors = {}
        if self.amount_cents is not None and self.amount_cents <= 0:
            errors["amount_cents"] = "A recorded vendor refund must be a positive amount."
        if self.business_cents is not None and self.business_cents < 0:
            errors["business_cents"] = "Refund business cents cannot be negative."
        if self.personal_cents is not None and self.personal_cents < 0:
            errors["personal_cents"] = "Refund personal cents cannot be negative."
        if (
            self.amount_cents is not None
            and self.business_cents is not None
            and self.personal_cents is not None
            and self.business_cents + self.personal_cents != self.amount_cents
        ):
            raise ValidationError(
                "The refund business and personal cents must add up to the refund "
                "amount exactly; a one-cent difference means the split needs another "
                "look."
            )
        if not (self.actor or "").strip():
            errors["actor"] = "Record who confirmed this refund."
        if not (self.reason or "").strip():
            errors["reason"] = "Record why this refund was recorded."
        if not (self.preview_digest or "").strip():
            errors["preview_digest"] = "The refund must retain its posting preview digest."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.pk is not None:
            prior = ExpenseRefund.objects.filter(pk=self.pk).first()
            if prior is not None and (
                prior.request_id != self.request_id
                or prior.review_id != self.review_id
                or prior.original_posting_id != self.original_posting_id
                or prior.received_on != self.received_on
                or prior.destination_account_id != self.destination_account_id
                or prior.amount_cents != self.amount_cents
                or prior.business_cents != self.business_cents
                or prior.personal_cents != self.personal_cents
                or prior.currency != self.currency
                or prior.billing_review_required != self.billing_review_required
                or prior.evidence != self.evidence
                or prior.actor != self.actor
                or prior.reason != self.reason
                or prior.preview_digest != self.preview_digest
                # The canonical posting link is written with the row and never
                # rewritten.
                or prior.posting_record_id != self.posting_record_id
            ):
                raise ExpenseRefundImmutableError(
                    f"Vendor refund {self.request_id} is immutable. Correct it "
                    f"through the correction workflow instead of editing it."
                )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ExpenseRefundImmutableError(
            "A recorded vendor refund cannot be deleted; record a corrected refund "
            "instead."
        )


def _block_expense_refund_delete(sender, instance, **kwargs):
    raise ExpenseRefundImmutableError(
        "Vendor refunds cannot be deleted through bulk, admin or cascading source "
        "deletion; record a corrected refund instead."
    )


pre_delete.connect(_block_expense_refund_delete, sender=ExpenseRefund)


class ExpenseCorrection(models.Model):
    """An auditable correction of a reviewed expense's recorded facts.

    Used when the original reviewed classification, split, funding account or
    category was wrong. The original source and its posting (``target_posting``)
    stay untouched; this row records the corrected decision (the new
    classification, exact business/personal cents, funding account and category,
    effective date) and links the reversal/replacement posting the M4 correction
    boundary produced (``posting_record``). Correcting the split keeps the total
    amount the same and only changes the business versus personal portion; the
    reviewed currency is inherited from the original review, so no new currency is
    recorded here. ``request_id`` makes the confirmation replay-safe. Stale or
    competing corrections respecting the current revision and remaining caps, and
    the period-lock/reconciliation recheck, are enforced by the later M5-004
    service on the frozen M4 correction boundary, not by this row.
    """

    request_id = models.UUIDField(
        unique=True,
        help_text="Stable idempotency key: a retried confirmation with the same "
                  "request_id must not create a second correction.",
    )
    review = models.ForeignKey(
        ExpenseReview, on_delete=models.PROTECT, related_name="expense_corrections",
        help_text="The reviewed expense whose recorded facts are being corrected.",
    )
    target_posting = models.OneToOneField(
        PostingRecord, on_delete=models.PROTECT, related_name="+",
        help_text="The posting being corrected; the original posting and its source "
                  "stay untouched.",
    )
    posting_record = models.OneToOneField(
        PostingRecord, on_delete=models.PROTECT, related_name="+",
        help_text="The reversal/replacement posting the M4 correction boundary produced, "
                  "written with this row in the same transaction and never rewritten.",
    )
    # The corrected decision.
    classification = models.CharField(max_length=16, choices=EXPENSE_CLASSIFICATION_CHOICES)
    effective_date = models.DateField(
        help_text="The economic period the corrected decision takes effect in.",
    )
    amount_cents = models.PositiveBigIntegerField()
    business_cents = models.PositiveBigIntegerField(default=0)
    personal_cents = models.PositiveBigIntegerField(default=0)
    funding_account = models.ForeignKey(
        FinancialAccount, on_delete=models.PROTECT, related_name="+",
        help_text="The corrected actual funding account, never a guess.",
    )
    funding_ownership = models.CharField(
        max_length=16, choices=ACCOUNT_OWNERSHIP_CHOICES,
        help_text="Ownership of that funding account at correction time.",
    )
    expense_ledger = models.ForeignKey(
        LedgerAccount, on_delete=models.PROTECT, null=True, blank=True,
        related_name="+",
        help_text="Business expense ledger category for the corrected business part; "
                  "null only when the corrected purchase is wholly personal.",
    )
    # Audit trail and preview binding.
    actor = models.CharField(max_length=150)
    reason = models.TextField()
    preview_digest = models.CharField(
        max_length=64,
        help_text="SHA-256 hex over the persisted current and proposed facts the "
                  "confirmed correction preview was built from.",
    )
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-recorded_at"]
        db_table = "ledger_expense_correction"
        constraints = [
            models.CheckConstraint(
                check=models.Q(amount_cents__gt=0),
                name="expense_correction_amount_positive",
            ),
            models.CheckConstraint(
                check=models.Q(business_cents__gte=0, personal_cents__gte=0),
                name="expense_correction_split_nonnegative",
            ),
            models.CheckConstraint(
                check=models.Q(
                    amount_cents=models.F("business_cents") + models.F("personal_cents")
                ),
                name="expense_correction_split_equals_amount",
            ),
        ]

    def __str__(self):
        return (
            f"Expense correction {self.request_id} for review {self.review_id}: "
            f"{self.classification} business {self.business_cents} personal "
            f"{self.personal_cents} effective {self.effective_date}"
        )

    def clean(self):
        super().clean()
        errors = {}
        if self.amount_cents is not None and self.amount_cents <= 0:
            errors["amount_cents"] = "A correction must retain a positive total amount."
        if self.business_cents is not None and self.business_cents < 0:
            errors["business_cents"] = "Corrected business cents cannot be negative."
        if self.personal_cents is not None and self.personal_cents < 0:
            errors["personal_cents"] = "Corrected personal cents cannot be negative."
        if (
            self.amount_cents is not None
            and self.business_cents is not None
            and self.personal_cents is not None
            and self.business_cents + self.personal_cents != self.amount_cents
        ):
            raise ValidationError(
                "The corrected business and personal cents must add up to the total "
                "amount exactly; a one-cent difference means the split needs another "
                "look."
            )
        if not (self.actor or "").strip():
            errors["actor"] = "Record who confirmed this correction."
        if not (self.reason or "").strip():
            errors["reason"] = "Record why this correction was made."
        if not (self.preview_digest or "").strip():
            errors["preview_digest"] = "The correction must retain its preview digest."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.pk is not None:
            prior = ExpenseCorrection.objects.filter(pk=self.pk).first()
            if prior is not None and (
                prior.request_id != self.request_id
                or prior.review_id != self.review_id
                or prior.target_posting_id != self.target_posting_id
                or prior.posting_record_id != self.posting_record_id
                or prior.classification != self.classification
                or prior.effective_date != self.effective_date
                or prior.amount_cents != self.amount_cents
                or prior.business_cents != self.business_cents
                or prior.personal_cents != self.personal_cents
                or prior.funding_account_id != self.funding_account_id
                or prior.funding_ownership != self.funding_ownership
                or prior.expense_ledger_id != self.expense_ledger_id
                or prior.actor != self.actor
                or prior.reason != self.reason
                or prior.preview_digest != self.preview_digest
            ):
                raise ExpenseCorrectionImmutableError(
                    f"Expense correction {self.request_id} is immutable. Record a "
                    f"later correction instead of editing this one."
                )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ExpenseCorrectionImmutableError(
            "A recorded expense correction cannot be deleted; record a later "
            "correction instead."
        )


def _block_expense_correction_delete(sender, instance, **kwargs):
    raise ExpenseCorrectionImmutableError(
        "Expense corrections cannot be deleted through bulk, admin or cascading "
        "source deletion; record a later correction instead."
    )


pre_delete.connect(_block_expense_correction_delete, sender=ExpenseCorrection)


class HistoricalExpenseCorrectionImmutableError(ValidationError):
    """A recorded historical-expense correction cannot be edited or deleted."""


# The reviewed decision and its durable identity: never editable after the
# confirmation wrote them. The posting links (revision/entry/posting_record/
# bridge_entry) are filled exactly once by the confirming transaction, guarded
# in ``save``.
_HISTORICAL_EXPENSE_CORRECTION_DECISION_FIELDS = (
    "request_id", "batch_id", "item_id", "expense_review_id", "target_posting_id",
    "event_key", "previous_revision", "economic_date", "currency", "amount_cents",
    "previous_classification", "classification", "previous_business_cents",
    "previous_personal_cents", "business_cents", "personal_cents", "funding_account_id",
    "funding_ownership", "previous_expense_ledger_id", "expense_ledger_id",
    "reviewed_facts", "correction_signature", "reviewer", "reason", "reviewed_on",
)


class HistoricalExpenseCorrection(models.Model):
    """A reviewed, auditable correction of one expense-sourced historical batch item
    (M6-004 correction slice).

    ``HistoricalBatchCorrection`` is keyed to a ``ClientPayment`` and cannot record an
    expense, so this row is its expense counterpart. It corrects only the reviewed
    category and the exact business/personal split of an already-posted backfill
    expense: the funding account, the economic date and the gross amount are the
    item's own recorded facts and never change here. The original batch item, its
    expense review, its capture and its original posting stay exactly as they were;
    this row records the corrected decision, the revision it superseded
    (``previous_revision``/``target_posting``) and the replacement posting the
    canonical ``ledger_cutover.correct_backfill_event`` command produced
    (``posting_record``/``entry``/``bridge_entry``), so the event's reversal and
    replacement chain and the account's opening bridge stay inspectable.
    ``reviewed_facts`` preserves the exact old and new journal and bridge lines,
    the verified anchor facts the correction had to keep balanced, and the refund
    and billing state that guarded it. ``request_id`` and ``correction_signature``
    make the confirmation replay-safe. The row is immutable once written.
    """

    request_id = models.UUIDField(
        unique=True,
        help_text="Stable idempotency key: a retried confirmation with the same "
                  "request_id must not create a second correction.",
    )
    batch = models.ForeignKey(
        HistoricalBackfillBatch, on_delete=models.PROTECT, related_name="expense_corrections",
        help_text="The reviewed batch that originally posted this expense.",
    )
    item = models.ForeignKey(
        HistoricalExpenseBatchItem, on_delete=models.PROTECT, related_name="corrections",
        help_text="The durable historical expense item being corrected; it is never "
                  "rewritten by this row.",
    )
    expense_review = models.ForeignKey(
        "ExpenseReview", on_delete=models.PROTECT,
        related_name="historical_expense_corrections",
        help_text="The durable review the batch confirmation produced; it stays as "
                  "originally reviewed, and the correction chain starts from it.",
    )
    target_posting = models.OneToOneField(
        PostingRecord, on_delete=models.PROTECT, related_name="+",
        help_text="The posting revision this correction superseded; it stays untouched.",
    )
    posting_record = models.ForeignKey(
        PostingRecord, on_delete=models.PROTECT, null=True, blank=True, related_name="+",
        help_text="The replacement posting the backfill correction command produced, "
                  "written with this row in the same transaction and never rewritten.",
    )
    event_key = models.CharField(max_length=120)
    previous_revision = models.PositiveIntegerField()
    revision = models.PositiveIntegerField(
        default=0,
        help_text="0 only until the posting command has allocated the revision; the "
                  "confirmation fills it in its own transaction and never changes it "
                  "afterwards.",
    )
    entry = models.ForeignKey(
        JournalEntry, on_delete=models.PROTECT, null=True, blank=True,
        related_name="expense_backfill_corrections",
        help_text="The replacement journal entry this correction's chain produced.",
    )
    bridge_entry = models.ForeignKey(
        JournalEntry, on_delete=models.PROTECT, null=True, blank=True,
        related_name="expense_backfill_bridge_corrections",
        help_text="The corrected opening bridge that keeps the verified anchor balanced.",
    )
    economic_date = models.DateField(
        help_text="The item's recorded economic date; a historical correction never "
                  "moves it.",
    )
    currency = models.CharField(max_length=3, choices=CURRENCY_CHOICES, default=CURRENCY_USD)
    amount_cents = models.PositiveBigIntegerField(
        help_text="The unchanged gross; a correction changes the split, never the total."
    )
    previous_classification = models.CharField(max_length=16, choices=EXPENSE_CLASSIFICATION_CHOICES)
    classification = models.CharField(max_length=16, choices=EXPENSE_CLASSIFICATION_CHOICES)
    previous_business_cents = models.PositiveBigIntegerField()
    previous_personal_cents = models.PositiveBigIntegerField()
    business_cents = models.PositiveBigIntegerField(default=0)
    personal_cents = models.PositiveBigIntegerField(default=0)
    funding_account = models.ForeignKey(
        FinancialAccount, on_delete=models.PROTECT, related_name="+",
        help_text="The item's recorded funding account; funding changes are not a "
                  "historical expense correction and are refused by the service.",
    )
    funding_ownership = models.CharField(max_length=16, choices=ACCOUNT_OWNERSHIP_CHOICES)
    previous_expense_ledger = models.ForeignKey(
        LedgerAccount, on_delete=models.PROTECT, null=True, blank=True,
        related_name="historical_expense_corrections_as_previous",
        help_text="The expense category recorded before this correction.",
    )
    expense_ledger = models.ForeignKey(
        LedgerAccount, on_delete=models.PROTECT, null=True, blank=True,
        related_name="historical_expense_corrections",
        help_text="The corrected expense category; null only when the corrected split "
                  "leaves no business part.",
    )
    reviewed_facts = models.JSONField(
        default=dict,
        help_text="The preserved old and new journal and bridge lines, the anchor facts "
                  "the correction kept balanced, the refund and billing state read, and "
                  "the reviewed decision.",
    )
    correction_signature = models.CharField(
        max_length=64,
        help_text="SHA-256 salted HMAC over the persisted current and proposed facts the "
                  "confirmed preview was built from.",
    )
    reviewer = models.CharField(max_length=150)
    reason = models.TextField()
    reviewed_on = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "pk"]
        db_table = "ledger_backfill_expense_correction"
        constraints = [
            models.CheckConstraint(
                check=models.Q(amount_cents__gt=0),
                name="hist_exp_correction_amount_positive",
            ),
            models.CheckConstraint(
                check=models.Q(business_cents__gte=0, personal_cents__gte=0),
                name="hist_exp_correction_split_nonnegative",
            ),
            models.CheckConstraint(
                check=models.Q(
                    amount_cents=models.F("business_cents") + models.F("personal_cents")
                ),
                name="hist_exp_correction_split_equals_amount",
            ),
            models.CheckConstraint(
                check=models.Q(
                    previous_business_cents=models.F("amount_cents")
                    - models.F("previous_personal_cents")
                ),
                name="hist_exp_correction_split_preserves_amount",
            ),
            models.UniqueConstraint(
                fields=["item", "correction_signature"],
                name="hist_exp_correction_item_signature_unique",
            ),
            models.UniqueConstraint(
                fields=["item", "request_id"],
                name="hist_exp_correction_item_request_unique",
            ),
        ]

    def __str__(self):
        return (
            f"Backfill expense correction {self.request_id}: {self.event_key} "
            f"rev{self.previous_revision} -> rev{self.revision} "
            f"{self.previous_classification} {self.previous_business_cents}/"
            f"{self.previous_personal_cents} -> {self.classification} "
            f"{self.business_cents}/{self.personal_cents}"
        )

    def clean(self):
        super().clean()
        errors = {}
        if self.amount_cents is not None and self.amount_cents <= 0:
            errors["amount_cents"] = "A correction must retain a positive total amount."
        if (
            self.business_cents is not None
            and self.personal_cents is not None
            and self.amount_cents is not None
            and self.business_cents + self.personal_cents != self.amount_cents
        ):
            raise ValidationError(
                "The corrected business and personal cents must add up to the recorded "
                "total exactly; a one-cent difference means the split needs another look."
            )
        if not (self.reviewer or "").strip():
            errors["reviewer"] = "Record who confirmed this correction."
        if not (self.reason or "").strip():
            errors["reason"] = "Record why this correction was made."
        if not (self.correction_signature or "").strip():
            errors["correction_signature"] = "The correction must retain its preview signature."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.pk is not None:
            prior = HistoricalExpenseCorrection.objects.filter(pk=self.pk).first()
            if prior is not None:
                for field in _HISTORICAL_EXPENSE_CORRECTION_DECISION_FIELDS:
                    if getattr(prior, field) != getattr(self, field):
                        raise HistoricalExpenseCorrectionImmutableError(
                            f"Historical expense correction {self.request_id} is "
                            f"immutable. Record a later correction instead of editing "
                            f"this one."
                        )
                # The posting links are filled exactly once, by the confirmation's own
                # transaction, from the placeholder the reviewed row was claimed with.
                if prior.revision != 0 and prior.revision != self.revision:
                    raise HistoricalExpenseCorrectionImmutableError(
                        f"Historical expense correction {self.request_id} already "
                        f"records revision {prior.revision}; the posting link is never "
                        f"rewritten."
                    )
                for field in ("entry_id", "posting_record_id", "bridge_entry_id"):
                    prior_value = getattr(prior, field)
                    if prior_value is not None and prior_value != getattr(self, field):
                        raise HistoricalExpenseCorrectionImmutableError(
                            f"Historical expense correction {self.request_id} already "
                            f"links {field}; the posting link is never rewritten."
                        )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise HistoricalExpenseCorrectionImmutableError(
            "A recorded historical-expense correction cannot be deleted; record a "
            "later correction instead."
        )


def _block_historical_expense_correction_delete(sender, instance, **kwargs):
    raise HistoricalExpenseCorrectionImmutableError(
        "Historical-expense corrections cannot be deleted through bulk, admin or "
        "cascading source deletion; record a later correction instead."
    )


pre_delete.connect(
    _block_historical_expense_correction_delete, sender=HistoricalExpenseCorrection
)


# ---------------------------------------------------------------------------
# M6-001 (schema only): statement import profiles, statement imports, and the
# previewed rows of one import. Nothing here parses a file, registers a
# bookkeeping source, or posts to the ledger: the parse/confirm service, the
# duplicate and transfer detection, and the row-reliability rules arrive with
# M6-002+. A stored row is a previewed fact, never a posted one.
# ---------------------------------------------------------------------------


def _is_sha256_hex(value) -> bool:
    """True when ``value`` is a 64-character lowercase SHA-256 hex digest."""
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(char in "0123456789abcdef" for char in value)
    )


class StatementImportProfile(models.Model):
    """An owner-declared statement-file mapping for one tracked account.

    The mapping is what ``core.statement_csv`` parses with: which header column
    holds the date, the description and the amount (or the debit/credit pair),
    the date format, the delimiter, and what the signs mean. ``mapping_hash`` is
    the SHA-256 hex digest of the canonical (sorted-key, compact) mapping JSON,
    so the same mapping on the same account resolves to one profile instead of a
    growing list of near-duplicates. The primary key is the immutable version:
    a changed mapping becomes a NEW profile row, and imports previewed under an
    older version keep pointing at that version. A profile alone never means
    anything was imported, and it is never shared between accounts.
    """

    account = models.ForeignKey(
        FinancialAccount, on_delete=models.PROTECT,
        related_name="statement_import_profiles",
        help_text="The tracked account this mapping belongs to. Mapping columns are "
                  "declared per account, because banks do not agree on one format.",
    )
    mapping = models.JSONField(
        default=dict,
        help_text="The column mapping exactly as the owner confirmed it.",
    )
    mapping_hash = models.CharField(
        max_length=64,
        help_text="SHA-256 hex digest of the canonical mapping JSON: how the same "
                  "mapping is recognised again instead of re-entered.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["account_id", "-created_at"]
        db_table = "ledger_statement_import_profile"
        constraints = [
            models.UniqueConstraint(
                fields=["account", "mapping_hash"],
                name="statement_profile_unique_account_mapping",
            ),
        ]

    def __str__(self):
        return (
            f"Statement mapping {self.mapping_hash[:12]} for account "
            f"{self.account_id} (version {self.pk})"
        )

    def clean(self):
        super().clean()
        errors = {}
        if not isinstance(self.mapping, dict) or not self.mapping:
            errors["mapping"] = (
                "Record the mapping the owner confirmed: which columns hold the date, "
                "the description and the amount, the date format, the delimiter, and "
                "what the signs mean."
            )
        if not _is_sha256_hex(self.mapping_hash):
            errors["mapping_hash"] = (
                "The mapping must carry its SHA-256 fingerprint so the same mapping is "
                "recognised instead of recreated."
            )
        if errors:
            raise ValidationError(errors)


class StatementImport(models.Model):
    """One statement file kept in protected storage, with its preview facts.

    The bytes themselves live in protected document storage under
    ``storage_key``; this row records the immutable identity of the upload: the
    mapping version it was previewed with, the safe original filename, the
    SHA-256 of the stored bytes and their byte length, who requested the import,
    and the preview the confirmation decision was made from (the header cells
    and the file-level parse errors). ``request_id`` makes a retried confirmation
    replay-safe. A re-upload is a new import, never an overwrite of this row. A
    file with file-level errors, or with no data rows at all, is recorded but can
    never count as statement coverage; nothing is registered or posted here.
    """

    request_id = models.UUIDField(
        unique=True,
        help_text="Stable idempotency key: a retried confirm request with the same "
                  "request_id must not create a second import.",
    )
    profile = models.ForeignKey(
        StatementImportProfile, on_delete=models.PROTECT,
        related_name="statement_imports",
        help_text="The mapping version this file was parsed with. It is never "
                  "re-pointed to a newer version, so the preview stays explainable.",
    )
    storage_key = models.CharField(
        max_length=200,
        help_text="Protected document-storage key of the preserved original bytes.",
    )
    original_filename = models.CharField(
        max_length=255,
        help_text="The owner-visible filename, kept safe for display: the file's own "
                  "name, with no folder path in it.",
    )
    file_sha256 = models.CharField(
        max_length=64,
        help_text="SHA-256 hex digest of the stored bytes: how the same upload is "
                  "recognised as already imported.",
    )
    byte_length = models.PositiveIntegerField(
        help_text="Byte length of the stored bytes, as an exact count rather than an "
                  "estimate.",
    )
    header = models.JSONField(
        default=list,
        help_text="The header cells exactly as the file wrote them.",
    )
    file_errors = models.JSONField(
        default=list,
        help_text="File-level parse errors, if any. They stay visible so a rejected "
                  "file is explained instead of silently dropped.",
    )
    actor = models.CharField(max_length=150)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        db_table = "ledger_statement_import"
        constraints = [
            models.CheckConstraint(
                check=models.Q(byte_length__gt=0),
                name="statement_import_bytes_positive",
            ),
        ]

    def __str__(self):
        return (
            f"Statement import {self.request_id} of '{self.original_filename}' "
            f"({self.byte_length} bytes) for profile {self.profile_id}"
        )

    def clean(self):
        super().clean()
        errors = {}
        if not (self.actor or "").strip():
            errors["actor"] = "Record who requested this statement import."
        if not (self.storage_key or "").strip():
            errors["storage_key"] = (
                "The statement file must be stored under its protected key."
            )
        filename = (self.original_filename or "").strip()
        if not filename or any(part in filename for part in ("/", "\\", "..")):
            errors["original_filename"] = (
                "Keep a safe display filename: the file's own name, with no folder "
                "path in it."
            )
        if not _is_sha256_hex(self.file_sha256):
            errors["file_sha256"] = (
                "The stored file must carry its SHA-256 fingerprint so a re-upload is "
                "recognised instead of imported twice."
            )
        if self.byte_length is not None and self.byte_length <= 0:
            errors["byte_length"] = "A stored statement file must have at least one byte."
        if not isinstance(self.header, list):
            errors["header"] = "Keep the header cells exactly as the file wrote them."
        if not isinstance(self.file_errors, list):
            errors["file_errors"] = (
                "Keep the file-level parse errors so a rejected file stays explained."
            )
        if errors:
            raise ValidationError(errors)


class StatementImportRow(models.Model):
    """One previewed data row of a stored statement import.

    The row keeps what the file actually said (``raw_fields`` and the physical
    file lines the record spans) beside the values the parser derived from it. A
    derived value is null when that part of the row could not be validated, and
    the parser's own per-row messages are preserved in ``errors`` so a reviewer
    can see why a row is waiting in Needs Review. ``amount_cents`` is the signed
    balance delta in integer cents, never a float: positive means the account's
    own balance increased, negative means it decreased, following the
    card/checking convention documented in ``core.statement_csv``. Registering a
    row as a bookkeeping source, judging its reliability, and posting anything
    from it is M6-002+ work; a stored row is a previewed fact, not a posting.
    """

    statement_import = models.ForeignKey(
        StatementImport, on_delete=models.PROTECT, related_name="rows",
        help_text="The import this row was previewed from.",
    )
    ordinal = models.PositiveIntegerField(
        help_text="The parser's 1-based row number within this import, in file order.",
    )
    line_start = models.PositiveIntegerField(
        help_text="First physical file line the record occupies (1-based).",
    )
    line_end = models.PositiveIntegerField(
        help_text="Last physical file line the record occupies; a quoted multi-line "
                  "note spans more than one line.",
    )
    raw_fields = models.JSONField(
        default=list,
        help_text="Every field of the record exactly as the file wrote it, including "
                  "fields the mapping does not use.",
    )
    statement_date = models.DateField(
        null=True, blank=True,
        help_text="The validated transaction date; null when the file's date did not "
                  "match the mapping's format.",
    )
    amount_cents = models.BigIntegerField(
        null=True, blank=True,
        help_text="Signed balance delta in integer cents: positive means the account's "
                  "own balance increased. Null when the amount could not be parsed.",
    )
    description = models.TextField(
        null=True, blank=True,
        help_text="The description exactly as the file wrote it.",
    )
    external_id = models.TextField(
        null=True, blank=True,
        help_text="The file's own row id when the mapping declares one. Whether it is "
                  "trustworthy enough to deduplicate by is decided in M6-002.",
    )
    currency = models.CharField(
        max_length=3, null=True, blank=True,
        help_text="The row's currency when the file stated one; V1 statements are USD.",
    )
    errors = models.JSONField(
        default=list,
        help_text="The parser's own messages about this row, kept even when they are "
                  "hard to read.",
    )

    class Meta:
        ordering = ["statement_import_id", "ordinal"]
        db_table = "ledger_statement_import_row"
        constraints = [
            models.UniqueConstraint(
                fields=["statement_import", "ordinal"],
                name="statement_import_row_unique_ordinal",
            ),
            models.CheckConstraint(
                check=models.Q(ordinal__gte=1, line_start__gte=1,
                               line_end__gte=models.F("line_start")),
                name="statement_import_row_line_order",
            ),
        ]

    def __str__(self):
        return (
            f"Statement row {self.ordinal} (lines {self.line_start}-{self.line_end}) "
            f"of import {self.statement_import_id}: "
            f"{self.statement_date} {self.amount_cents}"
        )

    def clean(self):
        super().clean()
        errors = {}
        if self.ordinal is not None and self.ordinal < 1:
            errors["ordinal"] = "Statement rows are numbered from 1, in file order."
        if (
            self.line_start is not None
            and self.line_end is not None
            and self.line_end < self.line_start
        ):
            errors["line_end"] = (
                "A statement row cannot end on a line before the line it starts on."
            )
        if not isinstance(self.raw_fields, list):
            errors["raw_fields"] = (
                "Keep the raw fields exactly as the file wrote them, so the row can "
                "always be read again."
            )
        if not isinstance(self.errors, list):
            errors["errors"] = (
                "Keep the parser's own messages for this row, even when they are hard "
                "to read."
            )
        if errors:
            raise ValidationError(errors)


# ---------------------------------------------------------------------------
# M6-002: the canonical account-scoped register movement, and the append-only
# provenance rows that bind every accepted import occurrence to it. The
# read-only identity preview lives in ``core.statement_register`` and writes
# nothing: it never registers a movement, decides a duplicate, or posts to the
# ledger. The atomic confirmation that binds these rows to an exact reviewed
# preview writes both rows in one transaction, and arrives later in M6-002.
# ---------------------------------------------------------------------------

MOVEMENT_SOURCE_ORIGINAL = "original"
MOVEMENT_SOURCE_REIMPORT = "reimport"
MOVEMENT_SOURCE_TRUSTED_ID = "trusted_id"
MOVEMENT_SOURCE_OWNER_DUPLICATE = "owner_duplicate"
MOVEMENT_SOURCE_CHOICES = [
    (MOVEMENT_SOURCE_ORIGINAL, "Original accepted row"),
    (MOVEMENT_SOURCE_REIMPORT, "Exact reimport occurrence"),
    (MOVEMENT_SOURCE_TRUSTED_ID, "Trusted existing external id"),
    (MOVEMENT_SOURCE_OWNER_DUPLICATE, "Explicit owner duplicate decision"),
]


class StatementMovement(models.Model):
    """One canonical movement of one tracked account in the register.

    The date and signed cents are an immutable snapshot of the accepted economic
    event, copied at registration: later reimports and corrections add provenance
    rows rather than editing these fields. ``original_row`` is the canonical
    previewed row the movement was registered from, kept protected so the
    movement always explains itself. ``external_namespace`` and ``external_id``
    are filled only when the account's profile explicitly declares a verified or
    owner-asserted stable id namespace: without that namespace an id is carried
    for display and never trusted, and it is never used as a global key.
    """

    account = models.ForeignKey(
        FinancialAccount, on_delete=models.PROTECT, related_name="statement_movements",
        help_text="The account whose register this movement belongs to.",
    )
    original_row = models.OneToOneField(
        StatementImportRow, on_delete=models.PROTECT, related_name="movement",
        help_text="The canonical previewed row this movement was registered from.",
    )
    statement_date = models.DateField(
        help_text="Immutable transaction date snapshot taken at registration.",
    )
    amount_cents = models.BigIntegerField(
        help_text="Signed balance delta in integer cents: positive means the account's "
                  "own balance increased. A validated zero is a real no-balance-change "
                  "record and is preserved, never dropped.",
    )
    currency = models.CharField(max_length=3, choices=CURRENCY_CHOICES, default=CURRENCY_USD)
    description = models.TextField(blank=True)
    external_namespace = models.CharField(
        max_length=64, null=True, blank=True,
        help_text="The profile-declared id namespace that makes ``external_id`` "
                  "trustworthy for this account. Null means no trusted namespace.",
    )
    external_id = models.TextField(
        null=True, blank=True,
        help_text="The institution's row id, kept only when the profile declares its "
                  "namespace; an id without a namespace is never trusted.",
    )
    actor = models.CharField(max_length=150)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["account", "statement_date", "id"]
        db_table = "ledger_statement_movement"
        constraints = [
            models.UniqueConstraint(
                fields=["account", "external_namespace", "external_id"],
                condition=models.Q(
                    external_namespace__isnull=False, external_id__isnull=False
                ),
                name="statement_movement_unique_trusted_identity",
            ),
        ]
        indexes = [
            models.Index(fields=["account", "statement_date"],
                         name="stmt_movement_account_date"),
        ]

    def __str__(self):
        return (
            f"Movement {self.pk} on account {self.account_id} {self.statement_date}: "
            f"{self.amount_cents} {self.currency}"
        )

    def clean(self):
        super().clean()
        errors = {}
        if not (self.actor or "").strip():
            errors["actor"] = "Record who registered this movement."
        if (self.external_namespace or "").strip() and not (self.external_id or "").strip():
            errors["external_id"] = (
                "An id namespace must name the external id it namespaces."
            )
        if errors:
            raise ValidationError(errors)


class StatementMovementSource(models.Model):
    """Append-only provenance binding one previewed import row to one movement.

    Every accepted occurrence of the same economic event gets its own row here —
    the original, an exact reimport under the same effective mapping/account link,
    a row matched through a trusted external id, or a row an owner explicitly
    decided was a duplicate of this movement. The import rows and their byte
    originals are never edited, merged or deleted by this link, and one source
    row can serve only one movement, so a reimport cannot quietly satisfy two.
    """

    movement = models.ForeignKey(
        StatementMovement, on_delete=models.PROTECT, related_name="sources",
        help_text="The movement this occurrence was accepted against.",
    )
    source_row = models.OneToOneField(
        StatementImportRow, on_delete=models.PROTECT, related_name="movement_source",
        help_text="The previewed row kept as this occurrence's source.",
    )
    kind = models.CharField(max_length=24, choices=MOVEMENT_SOURCE_CHOICES)
    actor = models.CharField(max_length=150)
    reason = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["movement_id", "created_at", "id"]
        db_table = "ledger_statement_movement_source"

    def __str__(self):
        return (
            f"{self.kind} source row {self.source_row_id} for movement "
            f"{self.movement_id}"
        )

    def clean(self):
        super().clean()
        errors = {}
        if not (self.actor or "").strip():
            errors["actor"] = "Record who accepted this source row."
        if self.kind == MOVEMENT_SOURCE_OWNER_DUPLICATE and not (self.reason or "").strip():
            errors["reason"] = "An owner duplicate decision must record its reason."
        if errors:
            raise ValidationError(errors)


class StatementRegisterConfirmation(models.Model):
    """The durable receipt of one confirmed register import, kept for replay.

    One row per confirmation request: the actual actor, the request UUID, the
    exact preview signature the confirmation bound to, the canonical input
    signature (actor + request + preview signature + reviewed namespace + the
    owner's explicit overlap resolutions), and the outcome — which movements
    were created, which occurrences were added as provenance to movements that
    already existed, and which rows were deliberately left untouched. A retried
    request with the same request_id and the same input signature returns this
    recorded outcome instead of applying anything a second time; the same
    request_id with a different input signature is refused, because one request
    cannot mean two different things. This row records a decision, not a
    posting: it never touches the ledger.
    """

    request_id = models.UUIDField(
        unique=True,
        help_text="The confirmation request this receipt answers. A retry with "
                  "the same id and the same input returns this outcome; a retry "
                  "with different input is refused.",
    )
    statement_import = models.ForeignKey(
        StatementImport, on_delete=models.PROTECT, related_name="register_confirmations",
        help_text="The staged import whose rows this confirmation resolved.",
    )
    account = models.ForeignKey(
        FinancialAccount, on_delete=models.PROTECT, related_name="register_confirmations",
        help_text="The account whose register was written to. Movements are never "
                  "shared between accounts.",
    )
    actor = models.CharField(max_length=150)
    preview_signature = models.CharField(
        max_length=64,
        help_text="The preview signature this confirmation bound to: the exact "
                  "candidate state the owner reviewed.",
    )
    input_signature = models.CharField(
        max_length=64,
        help_text="SHA-256 of the whole request (actor, request id, preview "
                  "signature, reviewed namespace, resolutions): what a replay is "
                  "allowed to repeat and what a changed payload is refused for.",
    )
    trusted_namespace = models.CharField(
        max_length=64, null=True, blank=True,
        help_text="The reviewed id namespace this confirmation used, if any.",
    )
    resolutions = models.JSONField(
        default=dict,
        help_text="The owner's explicit overlap decisions exactly as accepted: "
                  "which candidate movement each resolved row duplicates, or that "
                  "it is a distinct new movement, with the stated reason.",
    )
    outcome = models.JSONField(
        default=dict,
        help_text="What this confirmation actually did: movements created, "
                  "provenance added to existing movements, and the rows left "
                  "untouched with the reason each was left.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "id"]
        db_table = "ledger_statement_register_confirmation"

    def __str__(self):
        return (
            f"Register confirmation {self.request_id} for import "
            f"{self.statement_import_id} by {self.actor}"
        )

    def clean(self):
        super().clean()
        errors = {}
        if not (self.actor or "").strip():
            errors["actor"] = "Record who confirmed this register import."
        if not _is_sha256_hex(self.preview_signature):
            errors["preview_signature"] = (
                "A confirmation must record the exact preview signature it bound "
                "to, so a stale confirmation can be detected."
            )
        if not _is_sha256_hex(self.input_signature):
            errors["input_signature"] = (
                "A confirmation must record the fingerprint of its whole request "
                "so a replay can be recognised and a changed payload refused."
            )
        if not isinstance(self.resolutions, dict):
            errors["resolutions"] = (
                "Keep the owner's explicit overlap decisions as recorded facts."
            )
        if not isinstance(self.outcome, dict):
            errors["outcome"] = (
                "Keep what this confirmation did, so a replay can return the "
                "same result."
            )
        if errors:
            raise ValidationError(errors)


class StatementInterpretationDecision(models.Model):
    """The owner's explicit, append-only choice of which mapping reads one exact
    statement file for one account.

    The same preserved bytes can be staged twice under two different
    account-scoped mappings, and the two readings can disagree about what each
    row means. That is a conflict only the owner can settle, so the choice is
    recorded here once per (account, file bytes): one selected immutable mapping
    version, the staged import the choice was made from, the exact preview
    signature the owner reviewed, the actual actor, the owner's reason, and the
    time. The row arbitrates reading only — it registers no movement, links no
    provenance and posts nothing to the ledger. A later different choice is not
    an edit: the unique identity refuses it, and changing a settled reading is
    correction work, not a second row for the same file.
    """

    account = models.ForeignKey(
        FinancialAccount, on_delete=models.PROTECT,
        related_name="interpretation_decisions",
        help_text="The account whose register this file is read for. Mappings are "
                  "never shared between accounts.",
    )
    file_sha256 = models.CharField(
        max_length=64,
        help_text="SHA-256 hex digest of the exact bytes this decision settles.",
    )
    byte_length = models.PositiveIntegerField(
        help_text="Byte length of those exact bytes, as an exact count rather than "
                  "an estimate.",
    )
    profile = models.ForeignKey(
        StatementImportProfile, on_delete=models.PROTECT,
        related_name="interpretation_decisions",
        help_text="The immutable mapping version chosen for these bytes. A changed "
                  "mapping is a new profile, so the decision always names the exact "
                  "reading it approved.",
    )
    statement_import = models.ForeignKey(
        StatementImport, on_delete=models.PROTECT,
        related_name="interpretation_decisions",
        help_text="The staged import whose review carried this choice.",
    )
    mapping_hash = models.CharField(
        max_length=64,
        help_text="The selected mapping's own SHA-256 fingerprint, copied here so "
                  "the decision explains itself without following the profile link.",
    )
    preview_signature = models.CharField(
        max_length=64,
        help_text="The register preview signature this choice was bound to: the "
                  "exact plan the owner was looking at when they chose.",
    )
    actor = models.CharField(max_length=150)
    reason = models.TextField(
        help_text="Why the owner chose this mapping for these bytes, in their own "
                  "words.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["account", "-created_at", "id"]
        db_table = "ledger_statement_interpretation_decision"
        constraints = [
            models.UniqueConstraint(
                fields=["account", "file_sha256", "byte_length"],
                name="statement_interpretation_unique_account_file",
            ),
            models.CheckConstraint(
                check=models.Q(byte_length__gt=0),
                name="statement_interpretation_bytes_positive",
            ),
        ]

    def __str__(self):
        return (
            f"Interpretation decision {self.pk}: mapping {self.mapping_hash[:12]} "
            f"chosen for {self.byte_length} bytes (sha256 {self.file_sha256[:12]}) "
            f"on account {self.account_id} by {self.actor}"
        )

    def clean(self):
        super().clean()
        errors = {}
        if not _is_sha256_hex(self.file_sha256):
            errors["file_sha256"] = (
                "An interpretation decision must name the exact bytes it settles by "
                "their SHA-256 fingerprint."
            )
        if self.byte_length is not None and self.byte_length <= 0:
            errors["byte_length"] = "An interpretation decision settles real bytes."
        if not _is_sha256_hex(self.mapping_hash):
            errors["mapping_hash"] = (
                "Record the selected mapping's own fingerprint, not a paraphrase of it."
            )
        if not _is_sha256_hex(self.preview_signature):
            errors["preview_signature"] = (
                "An interpretation decision must record the exact preview the owner "
                "reviewed, so a stale choice can be detected."
            )
        if not (self.actor or "").strip():
            errors["actor"] = "Record who chose this mapping."
        if not (self.reason or "").strip():
            errors["reason"] = (
                "A conflicting interpretation is settled by an owner-stated reason, "
                "so the register can explain itself later."
            )
        if (self.profile_id is not None and self.account_id is not None
                and self.profile.account_id != self.account_id):
            errors["profile"] = (
                "A mapping belongs to one account: it cannot settle how another "
                "account reads the same bytes."
            )
        if (self.profile_id is not None and self.mapping_hash
                and self.profile.mapping_hash != self.mapping_hash):
            errors["mapping_hash"] = (
                "The recorded fingerprint must be the fingerprint of the mapping "
                "version actually chosen."
            )
        if (self.statement_import_id is not None and self.account_id is not None
                and self.statement_import.profile.account_id != self.account_id):
            errors["statement_import"] = (
                "The import this choice was made from belongs to another account."
            )
        if errors:
            raise ValidationError(errors)


# ---------------------------------------------------------------------------
# M6-003 (evidence-only slice): the durable claim that one register movement is
# one already-recorded economic event. The claim names the exact reviewed posting
# revision it was confirmed against, the settlement side it claims, and the
# digests of the facts the owner reviewed. The confirmation command lives in
# ``core.statement_match`` and writes no journal, posting, receipt, expense,
# refund or period row: it only attaches statement-row evidence through
# ``posting.link_evidence``. One movement holds one claim and one settlement side
# holds one claim, so two register movements can never both claim the same event.
# ``transfer``/``out``/``in`` are schema-ready for the later paired-transfer
# command and are refused by that command until it exists. M6-004 adds
# ``classified``: the claim for a new expense event its own confirmation posted,
# so the table never holds two different meanings under one kind name.
# ---------------------------------------------------------------------------

MOVEMENT_RESOLUTION_EXISTING = "existing"
MOVEMENT_RESOLUTION_TRANSFER = "transfer"
# M6-004 (forward classification): a claim for an economic event this confirmation
# recorded for the first time. It is deliberately its own kind: the same table says
# either "this register row is that already-recorded event" ('existing', M6-003) or
# "this register row is the source evidence for the new event just posted"
# ('classified', M6-004). Only the kind tells those two claims apart, and a command
# that replays or refuses a reused request id reads the kind to do it.
MOVEMENT_RESOLUTION_CLASSIFIED = "classified"
MOVEMENT_RESOLUTION_KIND_CHOICES = [
    (MOVEMENT_RESOLUTION_EXISTING, "Existing recorded event"),
    (MOVEMENT_RESOLUTION_CLASSIFIED, "New classified expense event"),
    (MOVEMENT_RESOLUTION_TRANSFER, "Paired transfer settlement (later M6-003 slice)"),
]
#: Kinds that claim one whole register movement, never one side of a pairing.
SINGLE_SIDE_RESOLUTION_KINDS = (MOVEMENT_RESOLUTION_EXISTING, MOVEMENT_RESOLUTION_CLASSIFIED)

RESOLUTION_SIDE_SINGLE = "single"
RESOLUTION_SIDE_OUT = "out"
RESOLUTION_SIDE_IN = "in"
RESOLUTION_SIDE_CHOICES = [
    (RESOLUTION_SIDE_SINGLE, "One register side (existing match or new classified event)"),
    (RESOLUTION_SIDE_OUT, "Outgoing register side (paired transfer)"),
    (RESOLUTION_SIDE_IN, "Incoming register side (paired transfer)"),
]


class StatementMovementResolution(models.Model):
    """One owner-confirmed claim binding one register movement to one event.

    ``movement`` is protected one-to-one: a movement has at most one current
    claim, so a second confirmation of the same movement is a refusal, not an
    overwrite. ``posting`` is the exact ``PostingRecord`` revision the claim was
    confirmed against, and ``event_key``/``revision`` copy that identity so the
    claim explains itself even if a later correction adds a newer revision to the
    same event. ``request_id`` makes a retried confirmation replay-safe. The three
    digests are audit facts, not convenience: ``preview_digest`` is the reviewed
    candidate state the confirmation bound to, ``request_digest`` is the whole
    request (what a replay may repeat and what a changed payload is refused for),
    and ``facts_digest`` is the canonical signed facts actually claimed (the
    movement's signed cents against the event's revision, account, currency and
    dates). A claim records a decision; it is never a posting.
    """

    movement = models.OneToOneField(
        StatementMovement, on_delete=models.PROTECT, related_name="resolution",
        help_text="The register movement this claim resolves. A movement has one "
                  "current claim, so a competing claim is refused rather than "
                  "replacing it.",
    )
    kind = models.CharField(max_length=16, choices=MOVEMENT_RESOLUTION_KIND_CHOICES,
                            help_text="What kind of resolution this is. M6-003's "
                                      "existing-event confirmation writes 'existing'; "
                                      "M6-004's new-expense confirmation writes "
                                      "'classified'; 'transfer' belongs to the paired-"
                                      "transfer command.")
    side = models.CharField(max_length=8, choices=RESOLUTION_SIDE_CHOICES,
                            help_text="Which settlement side of this event this "
                                      "movement claims. An existing match or a new "
                                      "classified expense claims the whole movement "
                                      "('single'); a paired transfer claims one "
                                      "register side.")
    event_key = models.CharField(
        max_length=120,
        help_text="The stable event identity this movement was confirmed as, copied "
                  "from the reviewed posting.",
    )
    revision = models.PositiveIntegerField(
        help_text="The exact posting revision the claim was confirmed against.",
    )
    posting = models.ForeignKey(
        PostingRecord, on_delete=models.PROTECT, related_name="movement_resolutions",
        help_text="The reviewed posting record this evidence was attached to. It is "
                  "protected: a claim can never be erased by removing the posting it "
                  "names, and the posting can never be edited by this claim.",
    )
    request_id = models.UUIDField(
        help_text="The confirmation request that wrote this claim. A retry with the "
                  "same id and payload returns this recorded claim.",
    )
    actor = models.CharField(max_length=150)
    reason = models.TextField(
        help_text="Why the owner confirmed this movement as this event, in their own "
                  "words. A deliberate choice among several agreeing candidates, or a "
                  "confirmed date difference, is explained here.",
    )
    preview_digest = models.CharField(
        max_length=64,
        help_text="SHA-256 of the reviewed candidate state this claim bound to: the "
                  "movement, the chosen candidate's normalized facts, the posting "
                  "identity and lineage, the current claims, and this movement's "
                  "accepted source rows.",
    )
    request_digest = models.CharField(
        max_length=64,
        help_text="SHA-256 of the whole request (actor, request id, movement, chosen "
                  "source, preview digest, reason): what a replay may repeat and what "
                  "a changed payload is refused for.",
    )
    facts_digest = models.CharField(
        max_length=64,
        help_text="SHA-256 of the canonical signed facts claimed: the movement's "
                  "signed cents and statement date against the event's account, "
                  "currency, gross, economic date, revision and side.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["movement_id", "id"]
        db_table = "ledger_statement_movement_resolution"
        constraints = [
            models.UniqueConstraint(
                fields=["event_key", "side"],
                name="movement_resolution_unique_event_side",
            ),
            models.UniqueConstraint(
                fields=["request_id", "side"],
                name="movement_resolution_unique_request_side",
            ),
            models.CheckConstraint(
                check=models.Q(revision__gte=1),
                name="movement_resolution_revision_positive",
            ),
            models.CheckConstraint(
                check=(models.Q(kind=MOVEMENT_RESOLUTION_EXISTING,
                                side=RESOLUTION_SIDE_SINGLE)
                       | ~models.Q(kind=MOVEMENT_RESOLUTION_EXISTING)),
                name="movement_resolution_existing_side_single",
            ),
            models.CheckConstraint(
                check=(models.Q(kind=MOVEMENT_RESOLUTION_CLASSIFIED,
                                side=RESOLUTION_SIDE_SINGLE)
                       | ~models.Q(kind=MOVEMENT_RESOLUTION_CLASSIFIED)),
                name="movement_resolution_classified_side_single",
            ),
        ]

    def __str__(self):
        return (
            f"Movement {self.movement_id} resolved as {self.event_key} "
            f"rev{self.revision} ({self.kind}/{self.side})"
        )

    def clean(self):
        super().clean()
        errors = {}
        if not (self.actor or "").strip():
            errors["actor"] = "Record who confirmed this movement as this event."
        if not (self.reason or "").strip():
            errors["reason"] = (
                "A movement is matched to a recorded event by an owner-stated reason, "
                "so the claim can explain itself later."
            )
        if not (self.event_key or "").strip():
            errors["event_key"] = "A resolution names the event identity it claims."
        if self.revision is not None and self.revision < 1:
            errors["revision"] = "A resolution names a real posting revision."
        if self.kind in SINGLE_SIDE_RESOLUTION_KINDS and self.side != RESOLUTION_SIDE_SINGLE:
            errors["side"] = (
                f"A {self.kind} resolution claims one whole register movement, so it "
                "claims the 'single' side. The paired 'out'/'in' sides belong to a "
                "transfer resolution only."
            )
        for field in ("preview_digest", "request_digest", "facts_digest"):
            if not _is_sha256_hex(getattr(self, field)):
                errors[field] = (
                    "A resolution records the SHA-256 fingerprint of the facts it was "
                    "confirmed from."
                )
        if self.posting_id is not None:
            if (self.posting.event_key != self.event_key
                    or self.posting.revision != self.revision):
                errors["posting"] = (
                    "The claim must name the exact posting record it was confirmed "
                    "against: its event key and revision are copied from it."
                )
        if errors:
            raise ValidationError(errors)


# ---------------------------------------------------------------------------
# M6-005 (checkpoint 2a): protected original statement evidence.
# Controlling documents: M6_005_TICKET.md (checkpoint 2 binds confirmation to
# "the account, bounds, exact amounts, protected evidence"), M0_CUTOVER_CONTRACT
# §Registers and Coverage (a valid zero-activity month still needs reviewed
# evidence: an empty CSV import is expressly not coverage), M0_RETENTION.md and
# V1_PORTABILITY.md (preserve originals with stable IDs and content hashes).
#
# One row is the immutable identity of one protected original statement file for
# one account. The bytes live in private document storage under a dedicated
# DATA_DIR prefix (never media); this row records the stable UUID, content hash,
# exact byte size, sanitized display filename, owner and time. A later
# reconciliation preview/confirmation cites this row. Nothing here confirms a
# reconciliation, registers a source or posts to the ledger.
# ---------------------------------------------------------------------------


class StatementEvidenceImmutableError(ValidationError):
    """Stored statement evidence was edited or deleted through an ordinary
    application path. Evidence is superseded by capturing new evidence, never
    by rewriting or erasing this row."""


class StatementReconciliationEvidence(models.Model):
    """One protected original statement file preserved for one account.

    The row is the durable identity of the preserved bytes: ``evidence_id`` is
    the stable id a later confirmation cites, ``file_sha256`` and
    ``byte_length`` pin the exact content, ``storage_key`` names the private
    file (generated by the capture service, never derived from the uploaded
    name), and ``original_filename`` keeps the owner-visible name safe for
    display. ``request_id`` makes a retried capture replay this row instead of
    storing the file twice. The unique (account, file hash, byte length) identity
    means the same statement is never captured twice as two different pieces of
    evidence for one account, while distinct accounts each keep their own copy.
    A valid zero-activity month is evidenced by its statement file, not by
    import rows: an import with no data rows can never count as coverage.
    """

    evidence_id = models.UUIDField(
        unique=True, default=uuid.uuid4, editable=False,
        help_text="Stable identity of this evidence. It never changes, so a "
                  "confirmation can cite the exact protected file it reviewed.",
    )
    request_id = models.UUIDField(
        unique=True,
        help_text="Idempotency key of the capture request: a retried capture "
                  "with the same request id replays this row instead of "
                  "storing a second copy.",
    )
    account = models.ForeignKey(
        FinancialAccount, on_delete=models.PROTECT,
        related_name="reconciliation_evidence",
        help_text="The account this statement belongs to. Evidence is never "
                  "shared between accounts, even when the same file is "
                  "reviewed for each one.",
    )
    storage_key = models.CharField(
        max_length=200,
        help_text="Protected document-storage key of the preserved original "
                  "bytes, generated by the capture service and never derived "
                  "from the uploaded filename.",
    )
    original_filename = models.CharField(
        max_length=255,
        help_text="The owner-visible filename, kept safe for display: the "
                  "file's own name, with no folder path in it.",
    )
    file_sha256 = models.CharField(
        max_length=64,
        help_text="SHA-256 hex digest of the stored bytes: the exact file "
                  "this row stands for.",
    )
    byte_length = models.PositiveIntegerField(
        help_text="Byte length of the stored bytes, as an exact count rather "
                  "than an estimate.",
    )
    actor = models.CharField(max_length=150)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["account", "-created_at", "id"]
        db_table = "ledger_statement_reconciliation_evidence"
        constraints = [
            models.UniqueConstraint(
                fields=["account", "file_sha256", "byte_length"],
                name="reconciliation_evidence_unique_account_file",
            ),
            models.CheckConstraint(
                check=models.Q(byte_length__gt=0),
                name="reconciliation_evidence_bytes_positive",
            ),
        ]

    def __str__(self):
        return (
            f"Statement evidence {self.evidence_id} of "
            f"'{self.original_filename}' ({self.byte_length} bytes) for "
            f"account {self.account_id}"
        )

    def clean(self):
        super().clean()
        errors = {}
        if not (self.actor or "").strip():
            errors["actor"] = "Record who preserved this statement evidence."
        if not (self.storage_key or "").strip():
            errors["storage_key"] = (
                "The evidence file must be stored under its protected key."
            )
        filename = (self.original_filename or "").strip()
        if not filename or any(part in filename for part in ("/", "\\", "..")):
            errors["original_filename"] = (
                "Keep a safe display filename: the file's own name, with no "
                "folder path in it."
            )
        if not _is_sha256_hex(self.file_sha256):
            errors["file_sha256"] = (
                "Preserved evidence must carry its SHA-256 fingerprint so the "
                "exact file is identifiable."
            )
        if self.byte_length is not None and self.byte_length <= 0:
            errors["byte_length"] = (
                "Preserved statement evidence must have at least one byte: an "
                "empty file is never coverage."
            )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.pk is not None:
            prior = StatementReconciliationEvidence.objects.filter(
                pk=self.pk).first()
            if prior is not None and (
                prior.evidence_id != self.evidence_id
                or prior.request_id != self.request_id
                or prior.account_id != self.account_id
                or prior.storage_key != self.storage_key
                or prior.original_filename != self.original_filename
                or prior.file_sha256 != self.file_sha256
                or prior.byte_length != self.byte_length
                or prior.actor != self.actor
            ):
                raise StatementEvidenceImmutableError(
                    f"Statement evidence {self.evidence_id} is immutable. "
                    "Capture corrected evidence as a new row instead of "
                    "editing this one."
                )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise StatementEvidenceImmutableError(
            "Preserved statement evidence cannot be deleted; capture the "
            "corrected statement as new evidence instead."
        )


def _block_reconciliation_evidence_delete(sender, instance, **kwargs):
    raise StatementEvidenceImmutableError(
        "Statement reconciliation evidence cannot be deleted through bulk, "
        "admin or cascading source deletion; preserved originals outlive the "
        "review that captured them."
    )


pre_delete.connect(
    _block_reconciliation_evidence_delete,
    sender=StatementReconciliationEvidence)


# ---------------------------------------------------------------------------
# M6-005 (checkpoint 2b): the durable statement reconciliation review.
# Controlling documents: M6_005_TICKET.md checkpoint 2 (confirm an eligible
# preview atomically with an immutable review snapshot and the existing
# StatementReconciliation status; bind the confirmation to the account, bounds,
# exact amounts, protected evidence, source coverage, row lineage and upstream
# revision; keep each accepted snapshot available for inspection),
# M0_CUTOVER_CONTRACT §Registers and Coverage, DEC-CLOSE-001, M0_RETENTION.md
# and V1_PORTABILITY.md (stable IDs, exact reviewed facts, source links).
#
# One row is one accepted review of one statement period, appended to that
# period's StatementReconciliation checkpoint. It is append-only: a later
# recheck appends the next revision instead of editing this snapshot, so an
# older review stays inspectable (M4-PERIOD-001 stays OPEN). The row records
# no posting, changes no movement and touches no ledger: the ledger posting
# side of a period is M4's, and this slice confirms only the first forward
# statement period after a verified opening checkpoint.
#
# Review-reason audit gap (owner review of commit 229b749): the typed
# confirmation reason used to survive only as the checkpoint's mutable ``note``
# and inside the request fingerprint hash, so a recheck overwrote the earlier
# text and a hash cannot be read back as words. ``review_reason`` closes the
# gap inside the immutable review itself: each accepted revision stores its own
# already-validated reason. Migration 0058 adds the column as nullable with no
# backfill — a review accepted before it existed stays NULL/unknown, and its
# words are never inferred from a checkpoint note, a retained prior review or a
# hash. The snapshot and request-fingerprint shapes are unchanged, so every
# review and replay recorded before this field existed behaves exactly as before.
# ---------------------------------------------------------------------------


class StatementReviewImmutableError(ValidationError):
    """A stored reconciliation review was edited or deleted through an ordinary
    application path. A review is superseded by appending the next revision,
    never by rewriting or erasing this snapshot."""


class StatementReconciliationReview(models.Model):
    """One accepted statement reconciliation review, kept as an immutable
    snapshot beside its ``StatementReconciliation`` checkpoint.

    ``review_id`` is the stable identity a later view cites; ``request_id`` is
    the confirmation request this review answers, so an exact retry returns
    this recorded review instead of confirming twice. ``reconciliation`` places
    the review on the account/period checkpoint (the account is reached through
    it, never duplicated here) and ``evidence`` names the protected statement
    file the review read. ``revision`` numbers the accepted reviews of that
    checkpoint: one review per revision, so a recheck appends rather than
    amends. ``snapshot`` is the exact reviewed preview snapshot the
    confirmation bound to, byte-identical to what ``preview_digest`` hashes;
    ``request_fingerprint`` covers the whole request (bounds, amounts, evidence
    identity, coverage, reviewer, digest) so a replay is recognised and a
    changed payload under the same request id is refused. ``review_reason``
    stores, inside this immutable review, the owner's typed confirmation words
    this revision was confirmed with — so a later recheck records its own words
    without overwriting an earlier revision's. It is nullable on purpose: a
    review accepted before this field existed keeps NULL (unknown), because its
    words survive only as a hash and as the checkpoint's mutable note, and
    neither may be read back as this review's reason. ``evidence_lineage``
    records what each cited coverage range actually resolved to: protected
    same-account evidence or a registered statement import.
    """

    review_id = models.UUIDField(
        unique=True, default=uuid.uuid4, editable=False,
        help_text="Stable identity of this accepted review. It never changes, so "
                  "a later recheck or report can cite the exact review it means.",
    )
    request_id = models.UUIDField(
        unique=True,
        help_text="Idempotency key of the confirmation request: a retried request "
                  "with the same id and the same facts returns this review instead "
                  "of confirming a second time.",
    )
    reconciliation = models.ForeignKey(
        StatementReconciliation, on_delete=models.PROTECT,
        related_name="reconciliation_reviews",
        help_text="The account/period checkpoint this review accepted. The account "
                  "is read through it, so a review can never name a different "
                  "account than its checkpoint.",
    )
    evidence = models.ForeignKey(
        StatementReconciliationEvidence, on_delete=models.PROTECT,
        related_name="reconciliation_reviews",
        help_text="The protected statement file whose closing balance this review "
                  "read. Evidence is never rewritten to fit a later review.",
    )
    reviewer = models.CharField(max_length=150)
    reviewed_at = models.DateTimeField()
    review_reason = models.TextField(
        null=True, blank=True,
        help_text="The owner's confirmation words for this statement period, exactly "
                  "as this revision saved them. A recheck records its own words in "
                  "its own review. NULL means the reason was not recorded: reviews "
                  "accepted before this field existed keep NULL, and their words are "
                  "never inferred from the checkpoint note or a hash.",
    )
    revision = models.PositiveIntegerField(
        help_text="Which accepted review of this checkpoint this is, counting from "
                  "one. A recheck appends the next revision; it never edits one.",
    )
    snapshot = models.JSONField(
        default=dict,
        help_text="The exact reviewed preview snapshot this confirmation bound to: "
                  "checkpoint lineage, bounds, statement balance, every canonical "
                  "movement with its source rows, coverage ranges and the upstream "
                  "reviewed periods, as the preview wrote them.",
    )
    evidence_lineage = models.JSONField(
        default=list,
        help_text="What each cited coverage range actually resolved to: the "
                  "protected same-account evidence row it named, or the registered "
                  "statement import behind it, with its file identity.",
    )
    preview_digest = models.CharField(
        max_length=64,
        help_text="SHA-256 of the snapshot above: the preview the owner reviewed. "
                  "A confirmation whose live preview no longer hashes to this is "
                  "stale and is refused.",
    )
    request_fingerprint = models.CharField(
        max_length=64,
        help_text="SHA-256 of the whole request (bounds, amounts, evidence "
                  "identity, coverage, reviewer, preview digest, reason): what a "
                  "replay may repeat and what a changed payload is refused for.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["reconciliation", "revision"]
        db_table = "ledger_statement_reconciliation_review"
        constraints = [
            models.UniqueConstraint(
                fields=["reconciliation", "revision"],
                name="reconciliation_review_unique_revision",
            ),
            models.CheckConstraint(
                check=models.Q(revision__gt=0),
                name="reconciliation_review_revision_positive",
            ),
        ]

    def __str__(self):
        return (
            f"Reconciliation review {self.review_id} revision {self.revision} of "
            f"checkpoint {self.reconciliation_id} by {self.reviewer}"
        )

    def clean(self):
        super().clean()
        errors = {}
        if not (self.reviewer or "").strip():
            errors["reviewer"] = "Record who reviewed this statement period."
        if self.reviewed_at is None:
            errors["reviewed_at"] = "Record when this statement period was reviewed."
        if self.review_reason is not None and (
                not isinstance(self.review_reason, str)
                or not self.review_reason.strip()):
            errors["review_reason"] = (
                "Record the owner's confirmation words for this review, or leave it "
                "NULL as a review accepted before reasons were recorded; a stored "
                "reason is never blank."
            )
        if self.revision is not None and self.revision <= 0:
            errors["revision"] = "An accepted review is numbered from one."
        if not isinstance(self.snapshot, dict) or not self.snapshot:
            errors["snapshot"] = (
                "Keep the exact reviewed snapshot, so the arithmetic and lineage "
                "this review accepted remain inspectable."
            )
        if not isinstance(self.evidence_lineage, list) or not self.evidence_lineage:
            errors["evidence_lineage"] = (
                "Keep what each cited coverage range resolved to: a review must "
                "explain its own source coverage."
            )
        for field in ("preview_digest", "request_fingerprint"):
            if not _is_sha256_hex(getattr(self, field)):
                errors[field] = (
                    "A review records the SHA-256 fingerprint of the facts it was "
                    "confirmed from."
                )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.pk is not None:
            prior = StatementReconciliationReview.objects.filter(pk=self.pk).first()
            if prior is not None and (
                prior.review_id != self.review_id
                or prior.request_id != self.request_id
                or prior.reconciliation_id != self.reconciliation_id
                or prior.evidence_id != self.evidence_id
                or prior.reviewer != self.reviewer
                or prior.reviewed_at != self.reviewed_at
                or prior.review_reason != self.review_reason
                or prior.revision != self.revision
                or prior.snapshot != self.snapshot
                or prior.evidence_lineage != self.evidence_lineage
                or prior.preview_digest != self.preview_digest
                or prior.request_fingerprint != self.request_fingerprint
            ):
                raise StatementReviewImmutableError(
                    f"Reconciliation review {self.review_id} is immutable. Append "
                    "the next revision of this checkpoint instead of editing this "
                    "accepted snapshot."
                )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise StatementReviewImmutableError(
            "An accepted reconciliation review cannot be deleted; record the "
            "recheck as the next revision instead."
        )


def _block_reconciliation_review_delete(sender, instance, **kwargs):
    raise StatementReviewImmutableError(
        "Statement reconciliation reviews cannot be deleted through bulk, admin or "
        "cascading source deletion; accepted snapshots outlive the review that "
        "wrote them."
    )


pre_delete.connect(
    _block_reconciliation_review_delete,
    sender=StatementReconciliationReview)


# --- M7-003: owner-only durable month review (Mark month reviewed) -------------
# Controlling documents: M7_003_TICKET.md (owner-only Mark month reviewed with
# immutable successive decisions; readiness revalidated on submit; Needs Recheck
# derived from relevant later corrections or backfill), M7_ROADMAP.md accepted
# month-end signoff, M0_REPORTS.md §Common controls and close behavior, and
# M0_ACCOUNTING_CONTRACT.md §Corrections and closed periods.
#
# This record stores the owner's operational review decision for one calendar
# month. It is not a journal record and posts nothing: the month's effective
# reviewed/Needs-Recheck state is derived from these rows plus the accepted
# correction-impact and reconciliation flip facts, never written here.

class MonthReviewImmutableError(ValidationError):
    pass


def month_end_for(month_start) -> datetime.date:
    """The last day of the calendar month beginning on ``month_start``."""
    if month_start.month == 12:
        return datetime.date(month_start.year, 12, 31)
    return (datetime.date(month_start.year, month_start.month + 1, 1)
            - datetime.timedelta(days=1))


class MonthReview(models.Model):
    """One accepted owner month review, kept immutable so successive decisions
    append instead of replacing.

    ``review_id`` is the stable identity a later view cites. ``request_id`` is
    the signoff request's idempotency key: an exact retry returns this recorded
    review instead of signing off twice, and a changed payload under the same
    request id is refused. ``month_start``/``month_end`` name the reviewed
    calendar month; ``revision`` numbers that month's accepted reviews: one row
    per revision, so a re-review after a Needs Recheck appends the next
    revision and every prior decision stays inspectable. ``reviewer`` and
    ``reviewed_at`` record who reviewed and when; ``review_reason`` stores the
    owner's own words for this revision. ``readiness_snapshot`` is the exact
    close-readiness facts (blockers empty, disclosed follow-up items, coverage
    echo) the confirmation was bound to, byte-identical to what
    ``preview_digest`` hashes; ``followups_disclosed`` keeps the disclosed
    items — unpaid invoices, unbilled work, missing optional receipts — as the
    review recorded them. ``request_fingerprint`` covers the whole request
    (month, reviewer, reason words, digest) so a replay is recognised and a
    changed payload under the same request id is refused.
    """

    review_id = models.UUIDField(
        unique=True, default=uuid.uuid4, editable=False,
        help_text="Stable identity of this accepted month review. It never "
                  "changes, so a later view can cite the exact decision it means.",
    )
    request_id = models.UUIDField(
        unique=True,
        help_text="Idempotency key of the signoff request: a retried request "
                  "with the same id and the same facts returns this review "
                  "instead of signing the month off a second time.",
    )
    month_start = models.DateField(
        help_text="First day of the reviewed calendar month.",
    )
    month_end = models.DateField(
        help_text="Last day of the reviewed calendar month.",
    )
    revision = models.PositiveIntegerField(
        help_text="Which accepted review of this month this is, counting from "
                  "one. A re-review appends the next revision; it never edits one.",
    )
    reviewer = models.CharField(max_length=150)
    reviewed_at = models.DateTimeField()
    review_reason = models.TextField(
        help_text="The owner's confirmation words for this month, exactly as "
                  "this revision saved them. A re-review records its own "
                  "words without overwriting an earlier revision's.",
    )
    readiness_snapshot = models.JSONField(
        default=dict, blank=True,
        help_text="The exact close-readiness facts this review was confirmed "
                  "against: the month window, coverage echo, and the empty "
                  "blocker list the submit revalidated.",
    )
    followups_disclosed = models.JSONField(
        default=list, blank=True,
        help_text="The follow-up items this review disclosed — unpaid "
                  "invoices, unbilled work, missing optional receipts — as "
                  "recorded at signoff. Disclosure never blocks a review.",
    )
    preview_digest = models.CharField(max_length=64)
    request_fingerprint = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["month_start", "revision"]
        db_table = "ledger_month_review"
        constraints = [
            models.UniqueConstraint(
                fields=["month_start", "revision"],
                name="month_review_unique_revision",
            ),
            models.CheckConstraint(
                check=models.Q(revision__gt=0),
                name="month_review_revision_positive",
            ),
            models.CheckConstraint(
                check=models.Q(month_start__lte=models.F("month_end")),
                name="month_review_month_ordered",
            ),
        ]

    def __str__(self):
        return (
            f"Month review {self.review_id} revision {self.revision} of "
            f"{self.month_start}..{self.month_end} by {self.reviewer}"
        )

    def clean(self):
        super().clean()
        errors = {}
        if self.month_start is not None and self.month_start.day != 1:
            errors["month_start"] = (
                "A month review names a calendar month: month_start must be "
                "the first day of that month."
            )
        if self.month_start is not None and self.month_end is not None:
            expected_end = month_end_for(self.month_start)
            if self.month_end != expected_end:
                errors["month_end"] = (
                    f"month_end must be the last day of the month beginning "
                    f"{self.month_start.isoformat()} ({expected_end.isoformat()})."
                )
        if not (self.reviewer or "").strip():
            errors["reviewer"] = "Record who reviewed this month."
        if self.reviewed_at is None:
            errors["reviewed_at"] = "Record when this month was reviewed."
        if not (self.review_reason or "").strip():
            errors["review_reason"] = (
                "Record the owner's confirmation words for this month review."
            )
        if not isinstance(self.readiness_snapshot, dict) or not self.readiness_snapshot:
            errors["readiness_snapshot"] = (
                "Keep the exact close-readiness facts this review was "
                "confirmed against, so the decision remains inspectable."
            )
        if not isinstance(self.followups_disclosed, list):
            errors["followups_disclosed"] = (
                "Keep the disclosed follow-up items as a list, even when the "
                "month had none."
            )
        for field in ("preview_digest", "request_fingerprint"):
            if not _is_sha256_hex(getattr(self, field)):
                errors[field] = (
                    "A month review records the SHA-256 fingerprint of the "
                    "readiness facts it was confirmed from."
                )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.pk is not None:
            prior = MonthReview.objects.filter(pk=self.pk).first()
            if prior is not None and (
                prior.review_id != self.review_id
                or prior.request_id != self.request_id
                or prior.month_start != self.month_start
                or prior.month_end != self.month_end
                or prior.revision != self.revision
                or prior.reviewer != self.reviewer
                or prior.reviewed_at != self.reviewed_at
                or prior.review_reason != self.review_reason
                or prior.readiness_snapshot != self.readiness_snapshot
                or prior.followups_disclosed != self.followups_disclosed
                or prior.preview_digest != self.preview_digest
                or prior.request_fingerprint != self.request_fingerprint
            ):
                raise MonthReviewImmutableError(
                    f"Month review {self.review_id} is immutable. Append the "
                    "next revision of this month instead of editing an "
                    "accepted decision."
                )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise MonthReviewImmutableError(
            "An accepted month review cannot be deleted; a later review "
            "appends the next revision instead."
        )


def _block_month_review_delete(sender, instance, **kwargs):
    raise MonthReviewImmutableError(
        "Month reviews cannot be deleted through bulk, admin or cascading "
        "source deletion; accepted decisions outlive the review that wrote "
        "them."
    )


pre_delete.connect(
    _block_month_review_delete,
    sender=MonthReview)


# Local reminder metadata only. No FK can retain a deleted business source.
class ReminderOccurrence(models.Model):
    source = models.CharField(max_length=120)
    cycle = models.DateField()
    due = models.DateTimeField()
    version = models.CharField(max_length=64)
    checked = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["source", "cycle"],
                                                name="unique_reminder_cycle")]


class ReminderDecision(models.Model):
    request_id = models.UUIDField(unique=True)
    source = models.CharField(max_length=120, db_index=True)
    version = models.CharField(max_length=64)
    until = models.DateTimeField(null=True)
    recorded = models.DateTimeField(auto_now_add=True)


class ReminderRun(models.Model):
    started = models.DateTimeField()
    finished = models.DateTimeField(null=True)
    failed = models.BooleanField(default=False)
    scanned = models.PositiveIntegerField(default=0)


# ---------------------------------------------------------------------------
# M10-001: transactional week edits and audit foundation.
# Controlling documents: M10_001_TICKET.md, M10_ROADMAP.md (owner decisions on
# revision checks, duplicate-submission protection and attribution),
# PERMISSIONS.md (Change event and Submission logical schema; enforcement
# rules 1-2), M2_TICKET.md D-1 to D-7, AGENTS.md rule 5 (correct through an
# auditable action, never silent overwrite).
#
# One append-only receipt records one accepted week-change command that ran
# through core.week_changes.execute_week_change: the stable actor id and the
# username at the time, source, optional independent login audit reference and
# browser label, timestamp, action, reason, old/new state and hours, old/new
# revision, the canonical payload digest that makes an exact replay
# recognisable and a changed reuse refused, and links to the created
# adjustments and events. Attribution lives here; historic WorkAdjustment rows
# are never retro-fitted with a guessed author (M10_001_TICKET: retain historic
# adjustments without fabricated attribution). No credential, raw session id
# or request body is stored (PERMISSIONS.md: keep credentials and raw requests
# out).
# ---------------------------------------------------------------------------


class WeekChangeReceiptImmutableError(ValidationError):
    """An accepted week-change receipt was edited or deleted through an
    ordinary application path. Receipts are append-only: a later change
    appends the next week revision with its own receipt, never rewrites
    this one (AGENTS.md rule 5)."""


class WeekChangeReceipt(models.Model):
    """The append-only audit receipt of one accepted work-week change command.

    ``submission_id`` is the unique request id PERMISSIONS.md binds to the
    submitted content digest and outcome: an exact retry of an accepted
    command (same submission id, same canonical payload digest, same principal
    id) returns this recorded outcome instead of writing again; different
    content or a different principal under the same id is refused.
    ``actor_user_id`` is the stable principal id and ``actor_username`` the
    name at the time, kept as plain values (no FK) so past attribution
    survives a renamed or retired account. An invoice-originated command that
    reached the week through a service seam with no signed-in account at
    application records no id: it keeps the actor text that seam already
    recorded in ``actor_username`` and names the staged actor in
    ``staged_by``, so the two identities are never merged or guessed.
    ``login_reference`` is the optional
    independent random audit reference for one login (stored as a canonical
    UUID, never a session key or secret) and ``browser_label`` the optional
    friendly context label. ``payload_digest`` is the SHA-256 of the canonical
    request (week id, expected revision, operation, submitted fields).
    ``old_revision``/``new_revision`` record the exact one-step claim;
    ``adjustment_ids``/``event_ids`` link the domain rows this command
    created.
    """

    submission_id = models.UUIDField(
        unique=True,
        help_text="Unique id of the accepted command. A retry with the same "
                  "id and the same canonical payload returns this receipt "
                  "instead of applying the change a second time.",
    )
    work_week = models.ForeignKey(
        WorkWeek, on_delete=models.PROTECT, related_name="change_receipts",
        help_text="The saved week this command changed. A receipt can never "
                  "be erased by removing the week it records.",
    )
    actor_user_id = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="Stable id of the authenticated account that ran the "
                  "command. Stored without a foreign key so attribution "
                  "survives a retired account. Empty means the command entered "
                  "through a service seam with no authenticated account at "
                  "application: the evidence recorded is then actor_username "
                  "and staged_by, never a guessed account.",
    )
    actor_username = models.CharField(
        max_length=150,
        help_text="The account's username at the time of the change.",
    )
    staged_by = models.CharField(
        max_length=150, blank=True,
        help_text="For an invoice-originated week change, the actor recorded "
                  "when that invoice correction was staged. Kept separate from "
                  "the account that applied it; empty for an ordinary week edit.",
    )
    source = models.CharField(
        max_length=60, default="service",
        help_text="Where the command entered (for example the service "
                  "itself, or later the browser form).",
    )
    login_reference = models.CharField(
        max_length=36, blank=True,
        help_text="Optional independent random audit reference (a canonical "
                  "UUID) for the login this command came from. Never a "
                  "session id, cookie or secret.",
    )
    browser_label = models.CharField(
        max_length=120, blank=True,
        help_text="Optional friendly browser name the owner chose. Context "
                  "only: it never grants or denies access.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    operation = models.CharField(max_length=32)
    reason = models.TextField(blank=True)
    old_status = models.CharField(max_length=20)
    new_status = models.CharField(max_length=20)
    old_effective_hours = models.DecimalField(max_digits=8, decimal_places=2)
    new_effective_hours = models.DecimalField(max_digits=8, decimal_places=2)
    old_revision = models.PositiveIntegerField()
    new_revision = models.PositiveIntegerField()
    payload_digest = models.CharField(
        max_length=64,
        help_text="SHA-256 of the canonical request (week id, expected "
                  "revision, operation, submitted fields): what an exact "
                  "replay repeats and what a changed payload is refused for.",
    )
    adjustment_ids = models.JSONField(
        default=list, blank=True,
        help_text="Ids of the WorkAdjustment rows this command created, in "
                  "creation order. An empty list means it created none.",
    )
    event_ids = models.JSONField(
        default=list, blank=True,
        help_text="Ids of the WorkWeekEvent rows this command created, in "
                  "creation order. An empty list means it created none.",
    )

    class Meta:
        ordering = ["work_week", "id"]
        db_table = "core_week_change_receipt"
        constraints = [
            models.CheckConstraint(
                check=models.Q(old_revision__gt=0),
                name="week_change_receipt_old_revision_positive",
            ),
            models.CheckConstraint(
                check=models.Q(new_revision=models.F("old_revision") + 1),
                name="week_change_receipt_one_step",
            ),
            # M10-003 B: every receipt names who did it. Either a signed-in
            # account id or the actor text the entering seam already recorded
            # (never both empty, and never a guessed account).
            models.CheckConstraint(
                check=(models.Q(actor_user_id__isnull=False)
                       | models.Q(actor_username__gt="")),
                name="week_change_receipt_actor_recorded",
            ),
        ]

    def __str__(self):
        return (
            f"Week change {self.submission_id} {self.operation} rev"
            f"{self.old_revision}->{self.new_revision} by {self.actor_username}"
        )

    def clean(self):
        super().clean()
        errors = {}
        if not _is_sha256_hex(self.payload_digest):
            errors["payload_digest"] = (
                "A week-change receipt records the SHA-256 fingerprint of the "
                "canonical request it accepted."
            )
        if not (self.actor_username or "").strip():
            errors["actor_username"] = (
                "Record who made this week change: the signed-in account, or "
                "the actor text the entering service seam already recorded."
            )
        if self.staged_by is not None and not isinstance(self.staged_by, str):
            errors["staged_by"] = "The staged actor must be text."
        if not isinstance(self.adjustment_ids, list) or not isinstance(
                self.event_ids, list):
            errors["adjustment_ids"] = (
                "Keep the links to created adjustments and events as lists."
            )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.pk is not None:
            prior = WeekChangeReceipt.objects.filter(pk=self.pk).first()
            if prior is not None and (
                prior.submission_id != self.submission_id
                or prior.work_week_id != self.work_week_id
                or prior.actor_user_id != self.actor_user_id
                or prior.actor_username != self.actor_username
                or prior.staged_by != self.staged_by
                or prior.source != self.source
                or prior.login_reference != self.login_reference
                or prior.browser_label != self.browser_label
                or prior.operation != self.operation
                or prior.reason != self.reason
                or prior.old_status != self.old_status
                or prior.new_status != self.new_status
                or prior.old_effective_hours != self.old_effective_hours
                or prior.new_effective_hours != self.new_effective_hours
                or prior.old_revision != self.old_revision
                or prior.new_revision != self.new_revision
                or prior.payload_digest != self.payload_digest
                or prior.adjustment_ids != self.adjustment_ids
                or prior.event_ids != self.event_ids
            ):
                raise WeekChangeReceiptImmutableError(
                    f"Week change receipt {self.submission_id} is immutable. "
                    "A later change appends the next week revision with its "
                    "own receipt instead of editing an accepted one."
                )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise WeekChangeReceiptImmutableError(
            "An accepted week-change receipt cannot be deleted; it is the "
            "audit trail of the edit it recorded."
        )


def _block_week_change_receipt_delete(sender, instance, **kwargs):
    raise WeekChangeReceiptImmutableError(
        "Week change receipts cannot be deleted through bulk, admin or "
        "cascading source deletion; accepted audit evidence outlives the "
        "command that wrote it."
    )


pre_delete.connect(
    _block_week_change_receipt_delete, sender=WeekChangeReceipt)


class BookSetup(Timestamped):
    """M13-001: one durable guided-setup progress record per book (DEC-ONBOARD-002).

    A fresh native pairing creates this row in the same transaction as the
    owner and the business, so the first sign-in carries the setup invitation
    without a background job or a later reset. Books paired before this
    feature hold no row: nothing invites or resets them, and an existing
    owner opts in on demand, which creates exactly one row. ``stage`` records
    where the owner chose to go (invited, exploring first, setup in progress,
    or completed by a later slice); ``current_step`` names the step the owner
    resumes at; ``revision`` is the claim every guide submission must match,
    so a stale tab or a double click cannot write twice (PERMISSIONS.md
    submission rule). Progress marks only: no financial fact, posting,
    network setting or credential is stored here.
    """

    STAGE_INVITED = "invited"
    STAGE_EXPLORING = "exploring"
    STAGE_IN_PROGRESS = "in_progress"
    STAGE_COMPLETED = "completed"
    STAGE_CHOICES = [
        (STAGE_INVITED, "Invited"),
        (STAGE_EXPLORING, "Exploring first"),
        (STAGE_IN_PROGRESS, "Setup in progress"),
        (STAGE_COMPLETED, "Setup complete"),
    ]

    business = models.OneToOneField(
        Business, on_delete=models.PROTECT, related_name="setup",
        help_text="The book this progress belongs to. Progress is per book, "
                  "and the guide trail cannot be erased by removing the "
                  "business record.",
    )
    stage = models.CharField(max_length=12, choices=STAGE_CHOICES, default=STAGE_INVITED)
    current_step = models.CharField(
        max_length=32, blank=True,
        help_text="Stable key of the step the owner resumes at. Empty means "
                  "the guide picks the first step that is not saved yet, or "
                  "reports that every step available so far is saved.",
    )
    revision = models.PositiveIntegerField(
        default=0, editable=False,
        help_text="Progress revision every guide submission must match. A "
                  "stale or repeated submission cannot advance it twice.",
    )
    first_choice_at = models.DateTimeField(
        null=True, blank=True, editable=False,
        help_text="When the owner first chose Set up your books or Explore "
                  "Books first. Empty means no choice recorded yet.",
    )
    completed_at = models.DateTimeField(
        null=True, blank=True, editable=False,
        help_text="Reserved for the later setup-completion step (M13-005). "
                  "No path in M13-001 writes it.",
    )

    class Meta:
        ordering = ["business"]

    def __str__(self):
        return f"Book setup {self.business_id} · {self.get_stage_display()}"


class BookSetupStep(models.Model):
    """M13-001: one durable saved-step marker for a book's guided setup.

    The unique (setup, key) pair is the duplicate guard: a retried, doubled
    or stale submission cannot record the same step twice, and the marker
    carries stable record references (which book, which step) the Overview
    checklist rechecks on resume. ``status`` distinguishes a saved step from
    an explicitly skipped one; skips arrive with the later steps. The marker
    records progress only: it posts nothing and creates no business, client,
    rate, numbering, invoice or document record.
    """

    STATUS_SAVED = "saved"
    STATUS_SKIPPED = "skipped"
    STATUS_CHOICES = [
        (STATUS_SAVED, "Saved"),
        (STATUS_SKIPPED, "Skipped"),
    ]

    setup = models.ForeignKey(
        BookSetup, on_delete=models.PROTECT, related_name="steps",
        help_text="The book progress this marker belongs to.",
    )
    key = models.CharField(
        max_length=32,
        help_text="Stable step key the guide registry names. It never changes "
                  "meaning between releases.",
    )
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=STATUS_SAVED)
    recorded_at = models.DateTimeField(auto_now_add=True)
    data = models.JSONField(
        default=dict, blank=True,
        help_text="Validated non-secret reference data for this step: saved "
                  "choices and stable record references only. No credentials, "
                  "secrets or financial fact is stored here.",
    )

    class Meta:
        ordering = ["setup", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=("setup", "key"),
                name="booksetupstep_one_marker_per_book_step",
            ),
        ]

    def __str__(self):
        return f"Book setup step {self.key} · {self.get_status_display()}"
