"""Manual day-by-day hours for one selected work week (M10-006).

Controlling documents: M10_006_TICKET.md, M10_ROADMAP §Daily hours and
§Acceptance examples, DECISIONS.md DEC-WORK-MANUAL-009 and DEC-WORK-REVIEW-002,
M2_TICKET.md D-1 to D-7, AGENTS.md rules 2 and 5.

Manual entry describes **one** week. It never changes the engagement's expected
weekly hours, the week's stored baseline, or the default for any other week
(DEC-WORK-MANUAL-009): the next normal 40-hour week still offers one-click
confirmation of eight hours Monday through Friday.

An entered day is recorded as the signed difference between the hours entered
and the hours already known for that day, so switching from the standard
allocation to manual entry can never add both totals (M10_ROADMAP: "Changing
entry method must never add both totals"). A 32-hour weekday total plus 4 hours
on Saturday is 36 hours for that week, not 76. The stored baseline and every
existing signed adjustment stay exactly as they are; a manual entry only ever
appends new dated adjustments.

Daily entry is offered only where a day-by-day expectation is actually known: a
Monday–Sunday week whose stored baseline is exactly the standard total
(`core.workweeks.standard_basis`). A weekly-only total, a nonstandard baseline,
a legacy Monday–Friday span or a week with an undated correction remainder keeps
the existing weekly flows, and no service date is ever invented for it.

No migration, no new model, no ledger posting, no historical backfill. The write
path is the existing audited command boundary
`core.week_changes.execute_week_change` (conditional revision claim, one
append-only receipt, exact replay, full rollback) through its `daily_entry`
operation.

M10-007 reuses this plan for the calendar's quick week editor: the narrower
`quick_edit_block_reason` / `build_quick_edit_plan` at the end of this module
describe the same week without ever confirming it.
"""

import datetime
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError

from .models import (
    EVENT_CONFIRM,
    EVENT_RECONFIRM,
    WORK_WEEK_CONFIRMED,
    WORK_WEEK_NEEDS_CONFIRMATION,
    WORK_WEEK_SKIPPED,
    WorkWeek,
)
from .workweeks import (
    STANDARD_WORKDAYS,
    standard_basis,
    week_activity,
)

MAX_DAY_HOURS = Decimal("9999.99")
MAX_CATEGORY_LENGTH = 200
MAX_NOTE_LENGTH = 2000
MAX_SUMMARY_LENGTH = 2000


class DailyEntryError(ValidationError):
    """Manual day entry cannot be applied to this week as submitted."""


def week_days(week: WorkWeek) -> list[datetime.date]:
    """Every service day this week's stored span covers."""
    return [week.service_start_date + datetime.timedelta(days=offset)
            for offset in range((week.service_end_date - week.service_start_date).days + 1)]


def day_label(day: datetime.date) -> str:
    return f"{day.strftime('%A')} {day.isoformat()}"


def known_day_hours(week: WorkWeek) -> dict[datetime.date, Decimal] | None:
    """Each service day's current known hours, or None when the week only has a weekly total.

    None is the honest answer whenever a daily comparison would be a guess: a
    nonstandard or legacy-span baseline (no derived allocation), a skipped week,
    or a week whose hours are not fully explained by its days (an undated
    correction remainder). Those weeks keep the ordinary weekly adjustment flow.
    """
    basis = standard_basis(week)
    if basis is None:
        return None
    activity = week_activity(week)
    if activity.undated != 0:
        return None
    hours = {day: activity.daily.get(day) for day in basis}
    if any(value is None for value in hours.values()):
        return None
    return hours


def entry_block_reason(week: WorkWeek) -> str | None:
    """Plain-language reason manual day entry is not available here, or None.

    Confirmed, skipped, invoice-held and reviewed-legacy work keep their existing
    controls (M2_TICKET D-3/D-6, M10_006_TICKET: "Protect confirmed, reopened,
    skipped, held, invoiced and legacy work").
    """
    if week.legacy_coverage.filter(is_reviewed=True).exists():
        return ("This week is covered by a reviewed legacy invoice. Review that "
                "coverage before changing billed work.")
    if week.allocations.exists():
        return ("This week is held by an invoice. Open the invoice to change it; "
                "day entry stays closed while it is held.")
    if week.status == WORK_WEEK_CONFIRMED:
        return ("This week is already confirmed. Use 'Change confirmed hours' to "
                "open it, enter the days, then confirm it again.")
    if week.status == WORK_WEEK_SKIPPED:
        return "This week is skipped. Reopen it with a reason before entering days."
    if week.status != WORK_WEEK_NEEDS_CONFIRMATION:
        return f"This week is '{week.status}', which is not open for day entry."
    if known_day_hours(week) is None:
        return ("This week's hours are only known as a weekly total, so its days "
                "cannot be entered without guessing. Add a dated adjustment for "
                "the difference instead.")
    return None


def daily_entry_eligible(week: WorkWeek) -> bool:
    return entry_block_reason(week) is None


@dataclass(frozen=True)
class DayPlan:
    """One service day as saved now, as entered, and the signed difference."""

    date: datetime.date
    label: str
    before: Decimal
    after: Decimal
    delta: Decimal
    category: str
    note: str

    @property
    def changed(self) -> bool:
        return self.delta != 0


@dataclass(frozen=True)
class DailyEntryPlan:
    """The whole-week outcome of one manual entry, ready to apply atomically."""

    week: WorkWeek
    days: list[DayPlan]
    total_before: Decimal
    total_after: Decimal

    @property
    def changes(self) -> list[DayPlan]:
        return [day for day in self.days if day.changed]

    @property
    def reason_summary(self) -> str:
        """Audit text naming every dated difference this entry records."""
        parts = [f"{day.date.isoformat()} {day.delta:+.2f} ({day.category})"
                 for day in self.changes]
        summary = ("Manual day entry: " + "; ".join(parts)) if parts else \
            "Manual day entry: no change to saved hours."
        return summary[:MAX_SUMMARY_LENGTH]


def _clean_day_hours(value, day: datetime.date) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float):
        raise DailyEntryError(f"{day_label(day)} needs an exact decimal hour value.")
    try:
        hours = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation:
        raise DailyEntryError(f"{day_label(day)} needs a decimal hour value.") from None
    if not hours.is_finite() or hours < 0 or hours > MAX_DAY_HOURS:
        raise DailyEntryError(
            f"{day_label(day)} needs 0 or more hours, at most {MAX_DAY_HOURS}.")
    if -hours.as_tuple().exponent > 2:
        raise DailyEntryError(
            f"{day_label(day)} is stored to hundredths; give at most two decimal places.")
    return hours.quantize(Decimal("0.01"))


def _clean_day_date(value, seen: set) -> datetime.date:
    if isinstance(value, datetime.datetime):
        value = value.date()
    if not isinstance(value, datetime.date):
        try:
            value = datetime.date.fromisoformat(str(value))
        except ValueError:
            raise DailyEntryError("Each day entry needs a real calendar date.") from None
    if value in seen:
        raise DailyEntryError("Each service day is entered once.")
    seen.add(value)
    return value


def build_daily_plan(week: WorkWeek, entries) -> DailyEntryPlan:
    """Compare entered day hours with the week's known days and plan the signed changes.

    `entries` is a list of ``{"service_date", "hours", "category", "note"}`` mappings.
    A weekday (Monday–Friday) must be entered explicitly: a blank is not a zero
    (M10_ROADMAP: "In manual entry distinguish blanks from explicit zeros"). A
    Saturday or Sunday left out defaults to zero. Raises DailyEntryError, without
    planning anything, when the week is not open for day entry, a day falls
    outside the stored span, a changed day has no category, or the entered values
    cannot describe this week. Nothing here writes: the caller applies the plan
    inside one audited command.
    """
    blocked = entry_block_reason(week)
    if blocked:
        raise DailyEntryError(blocked)
    known = known_day_hours(week)
    days = week_days(week)
    if known is None or set(known) != set(days):
        raise DailyEntryError(
            "This week's hours are only known as a weekly total, so its days "
            "cannot be entered without guessing. Add a dated adjustment instead.")

    if not isinstance(entries, (list, tuple)):
        raise DailyEntryError("Day entry submits one entry per service day.")
    entered: dict[datetime.date, dict] = {}
    seen: set[datetime.date] = set()
    for item in entries:
        if not isinstance(item, dict):
            raise DailyEntryError("Each day entry must be given as fields.")
        unknown = set(item) - {"service_date", "hours", "category", "note"}
        if unknown:
            raise DailyEntryError(
                f"Unknown day-entry field(s): {', '.join(sorted(unknown))}.")
        day = _clean_day_date(item.get("service_date"), seen)
        if day not in known:
            raise DailyEntryError(
                f"{day_label(day)} is outside this week "
                f"{week.service_start_date}–{week.service_end_date}.")
        hours = _clean_day_hours(item.get("hours"), day)
        category = str(item.get("category") or "").strip()
        if len(category) > MAX_CATEGORY_LENGTH:
            raise DailyEntryError(
                f"The category for {day_label(day)} is too long "
                f"(max {MAX_CATEGORY_LENGTH}).")
        note = str(item.get("note") or "").strip()
        if len(note) > MAX_NOTE_LENGTH:
            raise DailyEntryError(
                f"The note for {day_label(day)} is too long (max {MAX_NOTE_LENGTH}).")
        entered[day] = {"hours": hours, "category": category, "note": note}

    # Monday–Friday must be stated. Weekend hours default to zero.
    for offset, day in enumerate(days):
        if offset < STANDARD_WORKDAYS and day not in entered:
            raise DailyEntryError(
                f"Enter hours for {day_label(day)}, or 0 if you did not work "
                "that day. A blank day is not a zero.")

    plans: list[DayPlan] = []
    for day in days:
        before = known[day]
        entry = entered.get(day)
        if entry is None:
            # A weekday is always entered (checked above), so an omitted day is
            # a weekend. It defaults to zero only when it currently records
            # zero. A missing weekend day never erases hours already saved on
            # it: dropping them is a change, and a change needs a reason.
            if before != 0:
                raise DailyEntryError(
                    f"{day_label(day)} already records {before} hours. Enter it "
                    "explicitly with a reason to change it; a missing day does "
                    "not erase saved hours.")
            after = Decimal("0.00")
            category = ""
            note = ""
        else:
            after = entry["hours"]
            category = entry["category"]
            note = entry["note"]
        delta = (after - before).quantize(Decimal("0.01"))
        if delta != 0 and not category:
            raise DailyEntryError(
                f"Give a category for the change you entered on {day_label(day)}.")
        plans.append(DayPlan(
            date=day, label=day_label(day), before=before, after=after,
            delta=delta, category=category, note=note,
        ))

    total_before = week.effective_hours
    # The known days must account for the saved total exactly, or a day-by-day
    # comparison would silently add or lose hours (no double counting).
    if sum((plan.before for plan in plans), Decimal("0")) != total_before:
        raise DailyEntryError(
            "This week's saved days no longer add up to its saved total. Reload "
            "the week and enter the days again.")
    total_after = total_before + sum((plan.delta for plan in plans), Decimal("0"))
    if total_after < 0:
        raise DailyEntryError("The day hours entered would make this week negative.")
    return DailyEntryPlan(week=week, days=plans,
                          total_before=total_before, total_after=total_after)


# --- quick week edit from the calendar (M10-007) --------------------------------

def prior_confirmation(week: WorkWeek) -> bool:
    """True once this week has ever been confirmed, including while in a correction.

    A correction returns a confirmed week to 'needs_confirmation' and keeps both
    the confirmation timestamp and the immutable confirmation event (M2 D-6). The
    calendar's week editor is a shortcut for work that has **never** been
    confirmed; previously confirmed work keeps the audited correction flow even
    after the correction starts (M10_007_TICKET.md, M10_ROADMAP §Edit week).
    """
    return week.confirmed_at is not None or week.events.filter(
        action__in=(EVENT_CONFIRM, EVENT_RECONFIRM)).exists()


def quick_edit_block_reason(week: WorkWeek) -> str | None:
    """Plain-language reason the quick week editor is not available here, or None.

    Narrower than manual day entry: only a never-confirmed, currently
    unconfirmed week whose every service day is known may use the shortcut.
    Confirmed work, a week already in a correction, skipped, invoice-held,
    issued, draft-held and reviewed-legacy work, and a weekly-only total keep
    the controls that already protect them.
    """
    if week.legacy_coverage.filter(is_reviewed=True).exists():
        return ("This week is covered by a reviewed legacy invoice. Review that "
                "coverage before changing billed work.")
    if week.allocations.exists():
        return ("This week is held by an invoice. Open the invoice to change it; "
                "the week editor stays closed while it is held.")
    if week.status == WORK_WEEK_CONFIRMED or prior_confirmation(week):
        return ("This week was confirmed before. Use 'Change confirmed hours' to "
                "open it, change the days, then confirm it again.")
    if week.status == WORK_WEEK_SKIPPED:
        return "This week is skipped. Reopen it with a reason before editing days."
    if week.status != WORK_WEEK_NEEDS_CONFIRMATION:
        return f"This week is '{week.status}', which is not open for the week editor."
    if known_day_hours(week) is None:
        return ("This week's hours are only known as a weekly total, so its days "
                "cannot be edited without guessing. Add a dated adjustment for "
                "the difference instead.")
    return None


def quick_edit_eligible(week: WorkWeek) -> bool:
    return quick_edit_block_reason(week) is None


def build_quick_edit_plan(week: WorkWeek, entries) -> DailyEntryPlan:
    """Plan a quick week edit, rechecking eligibility against the saved week.

    The comparison is 006's: entered hours are absolute per service day, each
    difference becomes a signed dated adjustment, a weekday blank is refused, a
    weekend blank defaults to zero only when nothing is saved on that day, and
    every changed day needs a category with an optional note. Nothing here
    confirms the week, and nothing here writes: the caller applies the plan
    inside one audited command, after that command has claimed the revision.
    """
    blocked = quick_edit_block_reason(week)
    if blocked:
        raise DailyEntryError(blocked)
    return build_daily_plan(week, entries)
