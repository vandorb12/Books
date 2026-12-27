"""Work-week domain service (M2-001).

Controlling documents: M2_TICKET.md, M0_SCOPE.md (Work and billing — LOCKED),
DEC-WORK-CALENDAR-001, DEC-WORK-STATE-001.

Provides idempotent eligible-week materialization and state transitions
(confirm, skip, reopen, correction) with immutable audit events.
No invoice, PDF, purchase, trip, or posting code.
"""

import datetime
from dataclasses import dataclass
from decimal import Decimal
from itertools import batched
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from .db_conflicts import retry_conflicts
from .holidays import holidays_in_week, year_has_holidays
from .models import (
    Business, Engagement, WEEKDAY_CHOICES,
    EVENT_CONFIRM,
    EVENT_CORRECTION_START,
    EVENT_REOPEN,
    EVENT_SKIP,
    WorkAdjustment,
    WorkWeek,
    WorkWeekEvent,
    WORK_WEEK_CONFIRMED,
    WORK_WEEK_NEEDS_CONFIRMATION,
    WORK_WEEK_SKIPPED,
)

STANDARD_WORKDAYS = 5
# M10-006 (M10_ROADMAP §Daily hours, DEC-WORK-REVIEW-002): the standard
# schedule is eight hours Monday through Friday with zero weekend hours. It is
# kept in these two constants and `standard_daily_allocation` alone so a later
# schedule is one replaceable function, not a rule repeated across modules.
STANDARD_DAILY_HOURS = Decimal("8")


def standard_daily_allocation(monday: datetime.date) -> dict[datetime.date, Decimal]:
    """The one standard Monday–Sunday schedule: 8 h Mon–Fri, 0 h Sat and Sun.

    Returns a fresh mapping the caller may modify. It is the expected schedule,
    never a claim about what actually happened: a week whose stored baseline is
    not this standard total has no daily facts (M10_ROADMAP: never infer daily
    actuals from historical weekly totals).
    """
    if not is_monday(monday):
        raise ValueError("The standard schedule starts on a Monday.")
    return {
        monday + datetime.timedelta(days=offset):
            STANDARD_DAILY_HOURS if offset < STANDARD_WORKDAYS else Decimal(0)
        for offset in range(7)
    }


def standard_weekly_hours() -> Decimal:
    """The total a standard week holds: 8 h x 5 weekdays."""
    return STANDARD_DAILY_HOURS * STANDARD_WORKDAYS


class WorkWeekServiceError(ValidationError):
    """Domain-level error for work-week operations."""


def _friday(monday: datetime.date) -> datetime.date:
    return monday + datetime.timedelta(days=STANDARD_WORKDAYS - 1)


def billing_month(monday: datetime.date) -> datetime.date:
    """Wednesday determines which month contains three standard weekdays."""
    if not is_monday(monday):
        raise ValueError("A billing week must start on Monday.")
    return (monday + datetime.timedelta(days=2)).replace(day=1)


@dataclass(frozen=True)
class WeekActivity:
    """Service days and monthly billing are independent views of one week."""

    daily: dict[datetime.date, Decimal]
    undated: Decimal
    billing_month: datetime.date

    @property
    def total(self):
        return sum(self.daily.values(), self.undated)

    def worked_in(self, month):
        return sum((hours for day, hours in self.daily.items()
                    if day.replace(day=1) == month.replace(day=1)), Decimal(0))


def standard_basis(week: WorkWeek) -> dict[datetime.date, Decimal] | None:
    """The week's known standard schedule, or None when only a weekly total is known.

    A Monday–Sunday week whose stored baseline is exactly the standard total
    (M10-004 new weeks) has a known day-by-day expectation. A legacy
    Monday–Friday week, or any week with a nonstandard baseline, keeps its hours
    as one weekly total: nothing here guesses a distribution (M10_ROADMAP
    §Daily hours, DEC-WORK-MANUAL-009).
    """
    monday = week.service_start_date
    if week.service_end_date != monday + datetime.timedelta(days=6):
        return None
    if week.baseline_hours != standard_weekly_hours():
        return None
    return standard_daily_allocation(monday)


def week_activity(week: WorkWeek) -> WeekActivity:
    """Apply dated changes to a known standard schedule without dating old totals."""
    from .week_identity import attach_week_attribution

    monday = week.service_start_date
    month = billing_month(monday)
    if week.status == WORK_WEEK_SKIPPED:
        return WeekActivity({}, Decimal(0), month)
    daily = {}
    undated = week.baseline_hours
    basis = standard_basis(week)
    if basis is not None:
        daily = dict(basis)
        undated = Decimal(0)
    adjustments = list(week.adjustments.all())
    if adjustments:
        attach_week_attribution(week, adjustments, [])
    for change in adjustments:
        day = change.activity_day
        if day is None:
            undated += change.hours
        else:
            daily[day] = daily.get(day, Decimal(0)) + change.hours
    # A weekly deduction can exceed the hours known for its reference day.
    # Never show a negative day or spread its remainder across other dates.
    for day, hours in daily.items():
        if hours < 0:
            undated += hours
            daily[day] = Decimal(0)
    return WeekActivity(daily, undated, month)


def is_monday(d: datetime.date) -> bool:
    return d.weekday() == 0  # 0 = Monday


PACIFIC = ZoneInfo("America/Los_Angeles")
WEEK = datetime.timedelta(days=7)


def pacific_instant(day, clock):
    """First occurrence in a fold, first real minute after a gap."""
    local = datetime.datetime.combine(day, clock)
    while True:
        instant = local.replace(tzinfo=PACIFIC, fold=0).astimezone(datetime.timezone.utc)
        if instant.astimezone(PACIFIC).replace(tzinfo=None) == local:
            return instant
        local = local.replace(second=0, microsecond=0) + datetime.timedelta(minutes=1)


def confirmation_due(business, monday):
    weekday = list(dict(WEEKDAY_CHOICES)).index(business.confirmation_weekday)
    day = _friday(monday) + datetime.timedelta(days=(weekday - 4) % 7)
    return pacific_instant(day, business.confirmation_time)


def followup_due(business, monday):
    """First configured follow-up strictly after the initial review."""
    first = confirmation_due(business, monday)
    local_day = first.astimezone(PACIFIC).date()
    weekday = list(dict(WEEKDAY_CHOICES)).index(business.followup_weekday)
    day = local_day + datetime.timedelta(days=(weekday - local_day.weekday()) % 7)
    followup = pacific_instant(day, business.followup_time)
    if followup <= first:
        followup = pacific_instant(day + WEEK, business.followup_time)
    return followup


def latest_due_week(business, now):
    if timezone.is_naive(now):
        raise ValueError("Confirmation requires an aware instant.")
    today = now.astimezone(PACIFIC).date()
    monday = today - datetime.timedelta(days=today.weekday())
    while confirmation_due(business, monday) > now.astimezone(datetime.timezone.utc):
        monday -= WEEK
    return max(monday, business.confirmation_due_through or monday)


def next_confirmation(business, now):
    """Earliest upcoming hours prompt: this week's follow-up or the next review.

    The follow-up belongs to the week already due, so it can arrive before the
    next week's review. Reporting only the next review would promise a later
    check than the app actually performs.
    """
    current = latest_due_week(business, now)
    upcoming = [confirmation_due(business, current + WEEK)]
    followup = followup_due(business, current)
    if followup > now.astimezone(datetime.timezone.utc):
        upcoming.append(followup)
    return min(upcoming).astimezone(PACIFIC)


def eligible_weeks_for_engagement(engagement, now_pacific=None, *, business=None):
    first = engagement.first_expected_week_start
    if not engagement.is_active or not first or not is_monday(first):
        return []
    business = business or Business.objects.first()
    if not business:
        return []
    last = latest_due_week(business, now_pacific or timezone.now())
    existing = set(WorkWeek.objects.filter(engagement=engagement)
                   .values_list("service_start_date", flat=True))
    return [day for n in range((last - first).days // 7 + 1)
            if (day := first + n * WEEK) not in existing]


def pending_sources(now):
    """Yield engagement, service Monday and optional existing row without writes."""
    pending = (WorkWeek.objects.filter(status=WORK_WEEK_NEEDS_CONFIRMATION)
               .exclude(legacy_coverage__is_reviewed=True)
               .annotate(last_event=Max("events__pk"), last_change=Max("adjustments__pk"))
               .select_related("engagement__client"))
    for row in pending.iterator(chunk_size=200):
        yield row.engagement, row.service_start_date, row
    business = Business.objects.first()
    if business:
        for eng in Engagement.objects.filter(is_active=True).select_related("client"):
            for monday in eligible_weeks_for_engagement(eng, now, business=business):
                yield eng, monday, None


def materialize_eligible_weeks(
    engagement,
    now_pacific: datetime.datetime | None = None,
) -> list[WorkWeek]:
    """Idempotently create WorkWeek records for eligible weeks.

    Never confirms hours (M0: materialization must never confirm).
    Returns the newly created weeks.

    `now_pacific` allows tests to control the clock; defaults to real now.
    """
    eligible = eligible_weeks_for_engagement(engagement, now_pacific=now_pacific)
    created = []
    for batch in batched(eligible, 100):
        created.extend(retry_conflicts(lambda: _create_batch(engagement, batch)))
    return created


@transaction.atomic
def _create_batch(engagement, batch):
    created = []
    for monday in batch:
        ww, was_created = WorkWeek.objects.get_or_create(
            engagement=engagement,
            service_start_date=monday,
            defaults={
                "service_end_date": monday + datetime.timedelta(days=6),
                "baseline_hours": engagement.expected_weekly_hours,
                "status": WORK_WEEK_NEEDS_CONFIRMATION,
            },
        )
        if was_created:
            created.append(ww)
    return created


@transaction.atomic
def confirm_week(ww: WorkWeek, actor: str) -> WorkWeekEvent:
    """Confirm a work week. Rejects if effective hours are negative."""
    if ww.legacy_coverage.filter(is_reviewed=True).exists():
        raise WorkWeekServiceError("This week is covered by a reviewed legacy invoice.")
    if ww.status != WORK_WEEK_NEEDS_CONFIRMATION:
        raise WorkWeekServiceError(
            f"Cannot confirm: week is '{ww.status}', not 'needs_confirmation'."
        )
    effective = ww.effective_hours
    if effective < 0:
        raise WorkWeekServiceError(
            f"Cannot confirm: effective hours are negative ({effective})."
        )
    old_status = ww.status
    old_hours = effective
    ww.status = WORK_WEEK_CONFIRMED
    ww.confirmed_at = timezone.now()
    ww.save(update_fields=["status", "confirmed_at", "updated_at"])
    event = WorkWeekEvent.objects.create(
        work_week=ww,
        action=EVENT_CONFIRM,
        actor=actor,
        old_status=old_status,
        new_status=WORK_WEEK_CONFIRMED,
        old_effective_hours=old_hours,
        new_effective_hours=effective,
    )
    return event


@transaction.atomic
def skip_week(ww: WorkWeek, actor: str, reason: str = "") -> WorkWeekEvent:
    """Skip a work week. Preserves the transition in audit history."""
    if ww.legacy_coverage.filter(is_reviewed=True).exists():
        raise WorkWeekServiceError("This week is covered by a reviewed legacy invoice.")
    if ww.status != WORK_WEEK_NEEDS_CONFIRMATION:
        raise WorkWeekServiceError(
            f"Cannot skip: week is '{ww.status}', not 'needs_confirmation'."
        )
    old_status = ww.status
    old_hours = ww.effective_hours
    ww.status = WORK_WEEK_SKIPPED
    ww.save(update_fields=["status", "updated_at"])
    event = WorkWeekEvent.objects.create(
        work_week=ww,
        action=EVENT_SKIP,
        actor=actor,
        old_status=old_status,
        new_status=WORK_WEEK_SKIPPED,
        old_effective_hours=old_hours,
        new_effective_hours=old_hours,
        reason=reason,
    )
    return event


@transaction.atomic
def reopen_week(ww: WorkWeek, actor: str, reason: str) -> WorkWeekEvent:
    """Reopen a skipped week. Reason is required (DEC-WORK-STATE-001)."""
    if ww.status != WORK_WEEK_SKIPPED:
        raise WorkWeekServiceError(
            f"Cannot reopen: week is '{ww.status}', not 'skipped'."
        )
    if not reason.strip():
        raise WorkWeekServiceError("A reason is required to reopen a skipped week.")
    old_status = ww.status
    old_hours = ww.effective_hours
    ww.status = WORK_WEEK_NEEDS_CONFIRMATION
    ww.save(update_fields=["status", "updated_at"])
    event = WorkWeekEvent.objects.create(
        work_week=ww,
        action=EVENT_REOPEN,
        actor=actor,
        old_status=old_status,
        new_status=WORK_WEEK_NEEDS_CONFIRMATION,
        old_effective_hours=old_hours,
        new_effective_hours=old_hours,
        reason=reason,
    )
    return event


def in_correction(week):
    if week.status != WORK_WEEK_NEEDS_CONFIRMATION:
        return False
    latest = week.events.order_by("-timestamp", "-pk").first()
    return bool(latest and latest.action == EVENT_CORRECTION_START and latest.reason.strip())


@transaction.atomic
def add_adjustment(
    ww: WorkWeek,
    service_date: datetime.date | None,
    category: str,
    hours: Decimal,
    note: str = "",
    *,
    invoice_correction_reason: str | None = None,
    undated_rate: str | None = None,
    allow_allocated: bool = False,
) -> WorkAdjustment:
    """Add a signed adjustment to a needs_confirmation week.

    Rejects if the week is not in needs_confirmation state.
    Rejects if a service date is given and it falls outside the week.

    A null date requires a reviewed correction that names the price chosen for
    the change. `allow_allocated` is only for the invoice-held correction seam,
    which has already re-enforced its own pending-revision and payment guards.
    A weekend price is never offered for undated hours: DEC-WORK-RATE-004 prices
    an actual service date, and DEC-WORK-RATE-007 refuses weekend-priced hours
    the recorded service days do not support.
    """
    if ww.legacy_coverage.filter(is_reviewed=True).exists():
        raise WorkWeekServiceError("This week is covered by a reviewed legacy invoice.")
    if ww.status != WORK_WEEK_NEEDS_CONFIRMATION:
        raise WorkWeekServiceError(
            "Adjustments can only be added to a week in 'needs_confirmation' state. "
            "Use the correction path for confirmed weeks."
        )
    reviewed_rate = None
    reviewed_weekend = False
    if undated_rate:
        from .invoices import InvoiceServiceError, rate_options_for_week
        if (service_date is not None or not hours or not in_correction(ww)
                or (ww.allocations.exists() and not allow_allocated)):
            raise WorkWeekServiceError(
                "Day unknown is only available during a correction that can still change this week.")
        key = str(undated_rate)
        weekend_key = key.endswith("_weekend")
        rate_id = key[:-len("_weekend")] if weekend_key else key
        if not rate_id.isdigit():
            raise WorkWeekServiceError("Check the current rates and select a price for the undated hours.")
        if weekend_key:
            raise WorkWeekServiceError(
                "Day unknown cannot use the weekend price. Choose the Saturday or Sunday "
                "the work actually happened on.")
        if allow_allocated:
            # The invoice seam names the price its own frozen service line already
            # used, which may be a version a later rate correction superseded.
            from .models import EffectiveRate
            reviewed_rate = EffectiveRate.objects.filter(
                pk=int(rate_id), engagement_id=ww.engagement_id,
                effective_from__lte=ww.service_end_date).first()
            if reviewed_rate is None:
                raise WorkWeekServiceError(
                    "This correction names a price that does not apply to this week. "
                    "Review the invoice rates and try again.")
        else:
            try:
                option = next((o for o in rate_options_for_week(ww) if o.key == undated_rate), None)
            except InvoiceServiceError:
                option = None
            if option is None:
                raise WorkWeekServiceError(
                    "Check the current rates and select a price for the undated hours.")
            reviewed_rate = option.rate
    elif service_date is None:
        from .week_changes import INVOICE_WORK_CATEGORY
        if (category != INVOICE_WORK_CATEGORY or not invoice_correction_reason
                or not invoice_correction_reason.strip() or note != invoice_correction_reason
                or not hours):
            raise WorkWeekServiceError(
                "An adjustment needs a service date unless you explicitly choose an undated correction."
            )
    else:
        if not isinstance(service_date, datetime.date) or isinstance(service_date, datetime.datetime):
            raise WorkWeekServiceError("A service date must be a real calendar date.")
        if service_date < ww.service_start_date or service_date > ww.service_end_date:
            raise WorkWeekServiceError(
                f"Service date {service_date} is outside the week "
                f"{ww.service_start_date}–{ww.service_end_date}."
            )
    if not category.strip():
        raise WorkWeekServiceError("A category is required.")
    adj = WorkAdjustment.objects.create(
        work_week=ww,
        service_date=service_date,
        reviewed_rate=reviewed_rate,
        reviewed_weekend=reviewed_weekend,
        category=category,
        hours=hours,
        note=note,
    )
    return adj


@transaction.atomic
def start_correction(
    ww: WorkWeek, actor: str, reason: str
) -> WorkWeekEvent:
    """Start an auditable correction of a confirmed work week (D-6).

    - Requires the week to be in 'confirmed' status.
    - Requires a non-empty reason.
    - Records an immutable correction_start event with old/new hours.
    - Returns the week to 'needs_confirmation' so the owner can append
      signed correction adjustments and then reconfirm.
    - The prior confirmation event is preserved (immutable history).

    Allocated or reviewed legacy-covered work must use its invoice's
    correction path; ordinary reopening cannot change invoice sources.
    """
    if ww.allocations.exists():
        raise WorkWeekServiceError(
            "This week is already held by an invoice. Open that invoice to change it. "
            "For an ordinary draft, remove the week first; issued invoices use Correct invoice."
        )
    return _record_correction_start(ww, actor, reason)


@transaction.atomic
def start_invoice_work_correction(ww: WorkWeek, revision, require_unpaid: bool = True) -> WorkWeekEvent:
    """Reopen an allocated source only inside its pending invoice revision.

    `require_unpaid` stays True for the ordinary revision flow. The funded
    correction seam passes False for its one authorized, reviewed path only; the
    payment guard is never disabled globally (M3_004_TICKET integration design 1).
    """
    from .invoice_revisions import allowed

    revision.refresh_from_db()
    if revision.status != "pending":
        raise WorkWeekServiceError("The invoice correction is no longer pending.")
    # Reuse the lifecycle/payment guard; a revision is not a generic bypass.
    allowed(revision.invoice, require_unpaid=require_unpaid)
    if not ww.allocations.filter(invoice_id=revision.invoice_id, is_active=True).exists():
        raise WorkWeekServiceError("This week is not an active source of this invoice correction.")
    return _record_correction_start(ww, revision.actor, revision.reason)


def _record_correction_start(ww: WorkWeek, actor: str, reason: str) -> WorkWeekEvent:
    """Append the common audit transition inside a validated atomic action."""
    if ww.status != WORK_WEEK_CONFIRMED:
        raise WorkWeekServiceError(
            f"Cannot start correction: week is '{ww.status}', not 'confirmed'."
        )
    if not reason.strip():
        raise WorkWeekServiceError(
            "A reason is required to start a correction on a confirmed week."
        )
    if ww.legacy_coverage.filter(is_reviewed=True).exists():
        raise WorkWeekServiceError("This week is covered by a reviewed legacy invoice.")
    old_status = ww.status
    old_hours = ww.effective_hours
    ww.status = WORK_WEEK_NEEDS_CONFIRMATION
    ww.save(update_fields=["status", "updated_at"])
    event = WorkWeekEvent.objects.create(
        work_week=ww,
        action=EVENT_CORRECTION_START,
        actor=actor,
        old_status=old_status,
        new_status=WORK_WEEK_NEEDS_CONFIRMATION,
        old_effective_hours=old_hours,
        new_effective_hours=old_hours,
        reason=reason,
    )
    return event


def get_holiday_suggestions(ww: WorkWeek) -> list[tuple[datetime.date, str]]:
    """Return advisory holiday suggestions for a work week."""
    return holidays_in_week(ww.service_start_date, ww.service_end_date)


def calendar_year_covered(year: int) -> bool:
    """Return True if the holiday calendar has data for the given year."""
    return year_has_holidays(year)


def missing_holiday_years(ww: WorkWeek) -> list[int]:
    return [year for year in range(ww.service_start_date.year, ww.service_end_date.year + 1)
            if not calendar_year_covered(year)]
