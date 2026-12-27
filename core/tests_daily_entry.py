"""M10-006 acceptance tests — daily entry for one selected work week.

Controlling documents: M10_006_TICKET.md, M10_ROADMAP §Daily hours and
§Acceptance examples, DECISIONS.md DEC-WORK-MANUAL-009 and DEC-WORK-REVIEW-002,
M2_TICKET.md D-1 to D-7, AGENTS.md rules 2 and 5.

Synthetic books only, isolated storage, no owner data, no migration, no ledger
posting and no historical backfill. Covers: the one replaceable standard
schedule; one-click confirmation of a normal 40-hour week; manual entry of the
selected week alone; blanks versus explicit zeros; weekend hours replacing the
standard allocation instead of adding to it; dated category and note per changed
day; exact decimals; the audited revision/replay boundary (exact replay, changed
reuse, stale revision, full rollback); confirmed, reopened, skipped, held,
invoiced and reviewed-legacy protection; nonstandard and legacy weekly-only
baselines keeping the weekly flow; and next-week defaults staying untouched.
"""

import datetime as dt
import uuid
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from .daily_entry import (
    DailyEntryError,
    build_daily_plan,
    daily_entry_eligible,
    entry_block_reason,
    known_day_hours,
)
from .invoices import add_allocation, create_draft
from .models import (
    EffectiveRate,
    LegacyCoverage,
    LegacyInvoice,
    WeekChangeReceipt,
    WorkAdjustment,
    WorkWeek,
    WORK_WEEK_CONFIRMED,
    WORK_WEEK_NEEDS_CONFIRMATION,
    WORK_WEEK_SKIPPED,
)
from .tests_m2_001 import _make_base, _make_owner
from .week_changes import (
    OP_ADD_ADJUSTMENT,
    OP_CONFIRM,
    OP_DAILY_ENTRY,
    OP_START_CORRECTION,
    WeekChangeConflict,
    WeekSubmissionReuse,
    execute_week_change,
)
from .workweeks import (
    confirm_week,
    skip_week,
    standard_daily_allocation,
    standard_weekly_hours,
    week_activity,
)

MONDAY = dt.date(2026, 12, 7)          # a Monday
SUNDAY = MONDAY + dt.timedelta(days=6)
OWNER_PASSWORD = "test-password-12345"


def _day(offset):
    return MONDAY + dt.timedelta(days=offset)


def _week(engagement, baseline="40", start=MONDAY, span=6):
    """A stored week: span 6 is the M10-004 Monday–Sunday shape, 4 the legacy one."""
    return WorkWeek.objects.create(
        engagement=engagement,
        service_start_date=start,
        service_end_date=start + dt.timedelta(days=span),
        baseline_hours=Decimal(baseline),
    )


def _entry(day, hours, category="", note=""):
    return {"service_date": day, "hours": Decimal(hours),
            "category": category, "note": note}


def _standard_entries(changes=None):
    """The whole week as the standard schedule, with the given day overrides.

    A day mapped to None is left out of the submission entirely (a blank).
    """
    changes = changes or {}
    entries = []
    for offset in range(7):
        day = _day(offset)
        if day in changes:
            value = changes[day]
            if value is None:
                continue
            entries.append(value if isinstance(value, dict) else _entry(day, value))
        else:
            entries.append(_entry(day, "8" if offset < 5 else "0"))
    return entries


def _command(week, user, payload, submission_id=None, expected_revision=None):
    return execute_week_change(
        week_id=week.pk,
        expected_revision=(week.revision if expected_revision is None
                           else expected_revision),
        user=user,
        submission_id=submission_id or uuid.uuid4(),
        operation=OP_DAILY_ENTRY,
        payload=payload,
        source="service",
    )


class StandardScheduleIsOneFunctionTest(TestCase):
    """M10_ROADMAP §Daily hours: the standard schedule lives in one replaceable
    function, and a weekly-only total never acquires invented days."""

    def setUp(self):
        _, _, _, self.engagement = _make_base()

    def test_allocation_is_eight_hours_monday_through_friday(self):
        self.assertEqual(MONDAY.weekday(), 0)
        allocation = standard_daily_allocation(MONDAY)
        self.assertEqual(list(allocation), [_day(offset) for offset in range(7)])
        self.assertEqual([allocation[_day(o)] for o in range(7)],
                         [Decimal(8)] * 5 + [Decimal(0), Decimal(0)])
        self.assertEqual(standard_weekly_hours(), Decimal("40"))

    def test_allocation_is_a_fresh_mapping_each_time(self):
        first = standard_daily_allocation(MONDAY)
        first[MONDAY] = Decimal(0)
        self.assertEqual(standard_daily_allocation(MONDAY)[MONDAY], Decimal(8))

    def test_standard_schedule_needs_a_monday(self):
        with self.assertRaises(ValueError):
            standard_daily_allocation(MONDAY + dt.timedelta(days=1))

    def test_new_standard_week_has_known_days(self):
        week = _week(self.engagement)
        activity = week_activity(week)
        self.assertEqual(activity.undated, Decimal(0))
        self.assertEqual([activity.daily[_day(o)] for o in range(7)],
                         [Decimal(8)] * 5 + [Decimal(0), Decimal(0)])
        self.assertEqual(activity.total, Decimal("40"))

    def test_nonstandard_baseline_stays_a_weekly_total(self):
        week = _week(self.engagement, baseline="32")
        activity = week_activity(week)
        self.assertEqual(activity.daily, {})
        self.assertEqual(activity.undated, Decimal("32"))
        self.assertIsNone(known_day_hours(week))

    def test_legacy_monday_friday_week_stays_a_weekly_total(self):
        week = _week(self.engagement, span=4)
        activity = week_activity(week)
        self.assertEqual(activity.daily, {})
        self.assertEqual(activity.undated, Decimal("40"))
        self.assertIsNone(known_day_hours(week))


class DailyEntryCommandTest(TestCase):
    """The audited command boundary applied to one manual week."""

    def setUp(self):
        _, _, _, self.engagement = _make_base()
        self.owner = _make_owner()
        self.week = _week(self.engagement)

    def test_one_click_confirmation_of_a_normal_week_still_works(self):
        result = execute_week_change(
            week_id=self.week.pk, expected_revision=self.week.revision,
            user=self.owner, submission_id=uuid.uuid4(), operation=OP_CONFIRM,
            payload=None, source="browser")
        self.week.refresh_from_db()
        self.assertEqual(self.week.status, WORK_WEEK_CONFIRMED)
        self.assertEqual(self.week.effective_hours, Decimal("40"))
        self.assertEqual(self.week.revision, 2)
        self.assertEqual(WorkAdjustment.objects.filter(work_week=self.week).count(), 0)
        self.assertEqual(result.receipt.operation, OP_CONFIRM)

    def test_manual_entry_records_each_day_difference_and_confirms(self):
        entries = _standard_entries(
            {_day(1): _entry(_day(1), "6", "Vacation", "Family morning"),
             _day(3): _entry(_day(3), "10", "Extra work", "Server migration")})
        result = _command(self.week, self.owner,
                          {"days": entries, "confirm": True})
        self.week.refresh_from_db()
        adjustments = list(WorkAdjustment.objects.filter(
            work_week=self.week).order_by("service_date"))
        self.assertEqual([(a.service_date, a.hours, a.category) for a in adjustments],
                         [(_day(1), Decimal("-2.00"), "Vacation"),
                          (_day(3), Decimal("2.00"), "Extra work")])
        self.assertEqual(self.week.effective_hours, Decimal("40"))
        self.assertEqual(self.week.status, WORK_WEEK_CONFIRMED)
        self.assertEqual(self.week.baseline_hours, Decimal("40"))
        self.assertEqual(self.week.revision, 2)
        self.assertEqual(len(result.receipt.adjustment_ids), 2)
        self.assertIn("Vacation", result.receipt.reason)
        self.assertIn("Extra work", result.receipt.reason)

    def test_a_blank_weekday_is_not_a_zero(self):
        with self.assertRaises(DailyEntryError) as caught:
            build_daily_plan(self.week, _standard_entries({_day(4): None}))
        self.assertIn("Friday", str(caught.exception))
        self.assertIn("blank", str(caught.exception))
        self.assertEqual(WorkAdjustment.objects.filter(work_week=self.week).count(), 0)

    def test_an_explicit_zero_day_succeeds(self):
        entries = _standard_entries({_day(4): _entry(_day(4), "0", "Vacation")})
        _command(self.week, self.owner, {"days": entries, "confirm": True})
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("32"))
        self.assertEqual(self.week.status, WORK_WEEK_CONFIRMED)
        adjustment = WorkAdjustment.objects.get(work_week=self.week)
        self.assertEqual((adjustment.service_date, adjustment.hours),
                         (_day(4), Decimal("-8.00")))

    def test_weekend_hours_replace_the_standard_days_never_add(self):
        """32 weekday hours plus 4 Saturday hours is 36 for this week, not 76."""
        entries = _standard_entries({
            _day(4): _entry(_day(4), "0", "Vacation"),
            _day(5): _entry(_day(5), "4", "Extra work", "Weekend outage"),
        })
        _command(self.week, self.owner, {"days": entries, "confirm": True})
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("36"))
        self.assertEqual(self.week.adjustment_total, Decimal("-4.00"))
        activity = week_activity(self.week)
        self.assertEqual(activity.total, Decimal("36"))
        self.assertEqual([activity.daily[_day(o)] for o in range(7)],
                         [Decimal(8)] * 4 + [Decimal(0), Decimal(4), Decimal(0)])

    def test_a_changed_day_without_a_reason_blocks_the_whole_batch(self):
        entries = _standard_entries({
            _day(1): _entry(_day(1), "6"),                      # no category
            _day(3): _entry(_day(3), "10", "Extra work"),
        })
        with self.assertRaises(DailyEntryError) as caught:
            _command(self.week, self.owner, {"days": entries, "confirm": True})
        self.assertIn("Tuesday", str(caught.exception))
        self.week.refresh_from_db()
        self.assertEqual(self.week.revision, 1)
        self.assertEqual(self.week.status, WORK_WEEK_NEEDS_CONFIRMATION)
        self.assertEqual(WorkAdjustment.objects.filter(work_week=self.week).count(), 0)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)

    def test_unchanged_save_only_cannot_leave_a_confirmation_receipt(self):
        result = _command(self.week, self.owner, {"days": _standard_entries(), "confirm": False})
        self.week.refresh_from_db()
        self.assertEqual(self.week.status, WORK_WEEK_NEEDS_CONFIRMATION)
        self.assertNotIn("confirm", result.receipt.reason.lower())
        self.assertFalse(self.week.adjustments.exists())
        self.assertFalse(self.week.events.exists())

    def test_an_unchanged_day_needs_no_reason(self):
        entries = _standard_entries()
        _command(self.week, self.owner, {"days": entries, "confirm": True})
        self.week.refresh_from_db()
        self.assertEqual(WorkAdjustment.objects.filter(work_week=self.week).count(), 0)
        self.assertEqual(self.week.status, WORK_WEEK_CONFIRMED)
        self.assertEqual(self.week.effective_hours, Decimal("40"))

    def test_existing_adjustments_survive_and_stay_separate(self):
        execute_week_change(
            week_id=self.week.pk, expected_revision=self.week.revision,
            user=self.owner, submission_id=uuid.uuid4(), operation=OP_ADD_ADJUSTMENT,
            payload={"service_date": _day(2), "category": "Sick / Personal",
                     "hours": Decimal("-4"), "note": "Doctor"},
            source="service")
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("36"))
        self.assertEqual(self.week.status, WORK_WEEK_NEEDS_CONFIRMATION)
        entries = _standard_entries({_day(2): _entry(_day(2), "4", "Sick / Personal")})
        _command(self.week, self.owner, {"days": entries, "confirm": False})
        self.week.refresh_from_db()
        adjustments = list(WorkAdjustment.objects.filter(
            work_week=self.week).order_by("created_at", "pk"))
        self.assertEqual(len(adjustments), 1)          # the earlier −4 is untouched
        self.assertEqual(adjustments[0].hours, Decimal("-4.00"))
        self.assertEqual(self.week.effective_hours, Decimal("36"))

    def test_exact_decimals_are_stored(self):
        entries = _standard_entries({_day(0): _entry(_day(0), "7.25", "Extra work")})
        _command(self.week, self.owner, {"days": entries, "confirm": False})
        self.week.refresh_from_db()
        adjustment = WorkAdjustment.objects.get(work_week=self.week)
        self.assertEqual(adjustment.hours, Decimal("-0.75"))
        self.assertEqual(self.week.effective_hours, Decimal("39.25"))

    def test_more_than_hundredths_is_refused(self):
        with self.assertRaises(ValidationError):
            _command(self.week, self.owner, {"days": _standard_entries({
                _day(0): _entry(_day(0), "7.254", "Extra work")}), "confirm": False})
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)
        self.assertEqual(WorkAdjustment.objects.filter(work_week=self.week).count(), 0)

    def test_a_day_outside_the_week_rolls_the_whole_entry_back(self):
        entries = _standard_entries({_day(3): _entry(_day(3), "10", "Extra work")})
        entries.append(_entry(SUNDAY + dt.timedelta(days=1), "2", "Extra work"))
        with self.assertRaises(DailyEntryError):
            _command(self.week, self.owner, {"days": entries, "confirm": True})
        self.week.refresh_from_db()
        self.assertEqual(self.week.revision, 1)
        self.assertEqual(WorkAdjustment.objects.filter(work_week=self.week).count(), 0)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)

    def test_an_exact_replay_returns_the_original_outcome(self):
        entries = _standard_entries({_day(1): _entry(_day(1), "6", "Vacation")})
        submission_id = uuid.uuid4()
        first = _command(self.week, self.owner,
                         {"days": entries, "confirm": True}, submission_id=submission_id)
        again = _command(self.week, self.owner,
                         {"days": entries, "confirm": True}, submission_id=submission_id)
        self.assertTrue(again.replayed)
        self.assertEqual(again.receipt.pk, first.receipt.pk)
        self.week.refresh_from_db()
        self.assertEqual(self.week.revision, 2)
        self.assertEqual(WorkAdjustment.objects.filter(work_week=self.week).count(), 1)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)

    def test_entry_order_does_not_change_the_request_identity(self):
        entries = _standard_entries({_day(1): _entry(_day(1), "6", "Vacation")})
        submission_id = uuid.uuid4()
        _command(self.week, self.owner,
                 {"days": entries, "confirm": True}, submission_id=submission_id)
        reversed_entries = list(reversed(entries))
        again = _command(self.week, self.owner,
                         {"days": reversed_entries, "confirm": True},
                         submission_id=submission_id)
        self.assertTrue(again.replayed)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)

    def test_changed_reuse_of_a_submission_is_refused(self):
        entries = _standard_entries({_day(1): _entry(_day(1), "6", "Vacation")})
        submission_id = uuid.uuid4()
        _command(self.week, self.owner,
                 {"days": entries, "confirm": True}, submission_id=submission_id)
        changed = _standard_entries({_day(1): _entry(_day(1), "7", "Vacation")})
        with self.assertRaises(WeekSubmissionReuse):
            _command(self.week, self.owner,
                     {"days": changed, "confirm": True}, submission_id=submission_id)
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("38"))
        self.assertEqual(self.week.revision, 2)

    def test_a_stale_revision_is_a_distinct_conflict(self):
        execute_week_change(
            week_id=self.week.pk, expected_revision=self.week.revision,
            user=self.owner, submission_id=uuid.uuid4(), operation=OP_ADD_ADJUSTMENT,
            payload={"service_date": _day(1), "category": "Vacation",
                     "hours": Decimal("-2"), "note": ""},
            source="service")
        self.week.refresh_from_db()
        stale = _standard_entries({_day(3): _entry(_day(3), "10", "Extra work")})
        with self.assertRaises(WeekChangeConflict):
            _command(self.week, self.owner, {"days": stale, "confirm": True},
                     expected_revision=1)
        self.assertEqual(self.week.effective_hours, Decimal("38"))
        self.assertEqual(self.week.revision, 2)
        self.assertEqual(WorkAdjustment.objects.filter(
            work_week=self.week).count(), 1)

    def test_an_unauthenticated_actor_is_refused(self):
        from django.contrib.auth.models import AnonymousUser
        with self.assertRaises(ValidationError):
            _command(self.week, AnonymousUser(),
                     {"days": _standard_entries(), "confirm": True})
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)

    def test_a_missing_weekend_day_with_saved_hours_is_not_erased(self):
        """A weekend day that already records hours is never dropped by omission."""
        execute_week_change(
            week_id=self.week.pk, expected_revision=self.week.revision,
            user=self.owner, submission_id=uuid.uuid4(), operation=OP_ADD_ADJUSTMENT,
            payload={"service_date": _day(5), "category": "Extra work",
                     "hours": Decimal("4"), "note": "Weekend outage"}, source="service")
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("44"))
        known = known_day_hours(self.week)
        self.assertEqual(known[_day(5)], Decimal("4.00"))
        # Enter the five weekdays only, leaving Saturday out. That must neither
        # crash nor silently remove the saved Saturday hours: removing them is a
        # change and a change needs a reason.
        entries = [_entry(_day(offset), "8") for offset in range(5)]
        with self.assertRaises(DailyEntryError) as caught:
            build_daily_plan(self.week, entries)
        self.assertIn("Saturday", str(caught.exception))
        self.assertIn("reason", str(caught.exception))
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("44"))
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)   # only the earlier change
        self.assertEqual(WorkAdjustment.objects.filter(work_week=self.week).count(), 1)

    def test_a_weekend_day_entered_with_a_reason_may_still_be_removed(self):
        """The same Saturday can be removed when the change is explicit and reasoned."""
        execute_week_change(
            week_id=self.week.pk, expected_revision=self.week.revision,
            user=self.owner, submission_id=uuid.uuid4(), operation=OP_ADD_ADJUSTMENT,
            payload={"service_date": _day(5), "category": "Extra work",
                     "hours": Decimal("4"), "note": "Weekend outage"}, source="service")
        self.week.refresh_from_db()
        entries = [_entry(_day(offset), "8") for offset in range(5)]
        entries.append(_entry(_day(5), "0", "PTO / Other"))
        _command(self.week, self.owner, {"days": entries, "confirm": False})
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("40"))
        # The earlier +4 stays as history; the explicit removal appends a −4, so
        # the week returns to 40 through two separate dated adjustments.
        saturday = sorted(a.hours for a in self.week.adjustments.filter(service_date=_day(5)))
        self.assertEqual(saturday, [Decimal("-4.00"), Decimal("4.00")])
        newest = self.week.adjustments.order_by("-pk").first()
        self.assertEqual((newest.hours, newest.category), (Decimal("-4.00"), "PTO / Other"))

    def test_confirm_must_be_a_real_boolean_not_text(self):
        """bool('false') is True, so a text flag must not silently confirm a week."""
        with self.assertRaises(ValidationError):
            _command(self.week, self.owner,
                     {"days": _standard_entries(), "confirm": "false"})
        self.week.refresh_from_db()
        self.assertEqual(self.week.revision, 1)
        self.assertEqual(self.week.status, WORK_WEEK_NEEDS_CONFIRMATION)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)
        # A genuine boolean still behaves: False leaves the week open for review.
        _command(self.week, self.owner,
                 {"days": _standard_entries(), "confirm": False})
        self.week.refresh_from_db()
        self.assertEqual(self.week.revision, 2)
        self.assertEqual(self.week.status, WORK_WEEK_NEEDS_CONFIRMATION)


class DailyEntryProtectionTest(TestCase):
    """Confirmed, reopened, skipped, held, invoiced and legacy work keep the
    controls they already have; weekly-only totals keep the weekly flow."""

    def setUp(self):
        _, self.customer, _, self.engagement = _make_base()
        self.owner = _make_owner()

    def test_a_confirmed_week_needs_the_correction_path_first(self):
        week = _week(self.engagement)
        confirm_week(week, actor="owner")
        self.assertFalse(daily_entry_eligible(week))
        self.assertIn("Change confirmed hours", entry_block_reason(week))
        with self.assertRaises(DailyEntryError):
            build_daily_plan(week, _standard_entries({
                _day(1): _entry(_day(1), "6", "Vacation")}))
        week.refresh_from_db()
        self.assertEqual(week.status, WORK_WEEK_CONFIRMED)
        self.assertEqual(week.revision, 1)

    def test_a_reopened_correction_can_enter_days_and_must_reconfirm(self):
        week = _week(self.engagement)
        confirm_week(week, actor="owner")
        execute_week_change(
            week_id=week.pk, expected_revision=week.revision, user=self.owner,
            submission_id=uuid.uuid4(), operation=OP_START_CORRECTION,
            payload={"reason": "Tuesday was entered wrong"}, source="browser")
        week.refresh_from_db()
        self.assertTrue(daily_entry_eligible(week))
        _command(week, self.owner, {"days": _standard_entries({
            _day(1): _entry(_day(1), "7", "Vacation", "Left early")}),
            "confirm": True})
        week.refresh_from_db()
        self.assertEqual(week.effective_hours, Decimal("39"))
        self.assertEqual(week.status, WORK_WEEK_CONFIRMED)
        actions = [event.action for event in week.events.order_by("pk")]
        self.assertEqual(actions.count("confirm"), 2)      # original + reconfirmation
        self.assertIn("correction_start", actions)
        self.assertEqual(week.adjustments.count(), 1)

    def test_a_skipped_week_stays_closed_until_reopened(self):
        week = _week(self.engagement)
        skip_week(week, actor="owner", reason="Away")
        self.assertFalse(daily_entry_eligible(week))
        self.assertIn("skipped", entry_block_reason(week))
        self.assertEqual(week.status, WORK_WEEK_SKIPPED)

    def test_an_invoice_held_week_cannot_be_entered(self):
        week = _week(self.engagement)
        confirm_week(week, actor="owner")
        EffectiveRate.objects.create(engagement=self.engagement,
                                     effective_from=MONDAY - dt.timedelta(days=7),
                                     hourly_cents=10000)
        add_allocation(create_draft(self.customer), week)
        self.assertFalse(daily_entry_eligible(week))
        self.assertIn("held by an invoice", entry_block_reason(week))
        with self.assertRaises(DailyEntryError):
            build_daily_plan(week, _standard_entries({
                _day(1): _entry(_day(1), "6", "Vacation")}))
        week.refresh_from_db()
        self.assertEqual(week.status, WORK_WEEK_CONFIRMED)
        self.assertEqual(week.adjustments.count(), 0)

    def test_reviewed_legacy_coverage_stays_protected(self):
        week = _week(self.engagement)
        legacy = LegacyInvoice.objects.create(
            client=self.customer, original_id="OLD-1", number="OLD-1",
            evidence_source="prior book")
        LegacyCoverage.objects.create(
            legacy_invoice=legacy, week=week, is_reviewed=True)
        self.assertFalse(daily_entry_eligible(week))
        self.assertIn("legacy invoice", entry_block_reason(week))

    def test_a_weekly_only_total_keeps_the_weekly_flow(self):
        week = _week(self.engagement, baseline="32")
        self.assertFalse(daily_entry_eligible(week))
        self.assertIn("only known as a weekly total", entry_block_reason(week))
        # The ordinary weekly adjustment path still works unchanged.
        result = execute_week_change(
            week_id=week.pk, expected_revision=week.revision, user=self.owner,
            submission_id=uuid.uuid4(), operation=OP_CONFIRM,
            payload={"adjustment": {"service_date": _day(2), "category": "Vacation",
                                    "hours": Decimal("-2"), "note": "Half day"}},
            source="service")
        week.refresh_from_db()
        self.assertEqual(week.effective_hours, Decimal("30"))
        self.assertEqual(result.adjustments[0].service_date, _day(2))
        self.assertEqual(week.adjustments.count(), 1)

    def test_a_legacy_monday_friday_week_is_not_entered_day_by_day(self):
        week = _week(self.engagement, span=4)
        self.assertFalse(daily_entry_eligible(week))
        self.assertEqual(week.service_end_date, MONDAY + dt.timedelta(days=4))

    def test_manual_entry_leaves_the_engagement_and_next_week_alone(self):
        """DEC-WORK-MANUAL-009: this week only. The next normal week still
        materializes at the standard 40 and confirms in one click."""
        self.engagement.first_expected_week_start = MONDAY
        self.engagement.save(update_fields=["first_expected_week_start"])
        week = _week(self.engagement)
        _command(week, self.owner, {"days": _standard_entries({
            _day(1): _entry(_day(1), "6", "Vacation")}), "confirm": True})
        self.engagement.refresh_from_db()
        self.assertEqual(self.engagement.expected_weekly_hours, Decimal("40"))
        week.refresh_from_db()
        self.assertEqual(week.baseline_hours, Decimal("40"))
        self.assertEqual(week.effective_hours, Decimal("38"))

        from django.utils import timezone
        from .workweeks import materialize_eligible_weeks
        later = timezone.make_aware(dt.datetime(2026, 12, 20, 12, 0),
                                    dt.timezone(dt.timedelta(hours=-8)))
        created = materialize_eligible_weeks(self.engagement, now_pacific=later)
        self.assertEqual([ww.service_start_date for ww in created],
                         [MONDAY + dt.timedelta(days=7)])
        next_week = created[0]
        self.assertEqual(next_week.baseline_hours, Decimal("40"))
        self.assertEqual(next_week.service_end_date,
                         MONDAY + dt.timedelta(days=13))
        execute_week_change(
            week_id=next_week.pk, expected_revision=next_week.revision,
            user=self.owner, submission_id=uuid.uuid4(), operation=OP_CONFIRM,
            payload=None, source="browser")
        next_week.refresh_from_db()
        self.assertEqual(next_week.effective_hours, Decimal("40"))
        self.assertEqual(next_week.status, WORK_WEEK_CONFIRMED)
        self.assertEqual(next_week.adjustments.count(), 0)


def _post_data(meta, hours, categories=None, notes=None, intent="confirm"):
    """The day-entry form exactly as a browser returns it: the rendered write
    credentials, the chosen button and one field per service day."""
    data = dict(meta)
    data["intent"] = intent
    for offset in range(7):
        data[f"hours_{offset}"] = hours.get(offset, "")
        data[f"category_{offset}"] = (categories or {}).get(offset, "")
        data[f"note_{offset}"] = (notes or {}).get(offset, "")
    return data


class DailyEntryBrowserTest(TestCase):
    """The 006 page and its guarded POST path (no JavaScript needed to save)."""

    def setUp(self):
        _, self.customer, _, self.engagement = _make_base()
        self.owner = _make_owner()
        self.client.force_login(self.owner)
        self.week = _week(self.engagement)

    def url(self):
        return reverse("workweek_daily_entry", args=[self.week.pk])

    def html(self, url=None):
        return self.client.get(url or self.url()).content.decode()

    def meta(self, url=None):
        from .tests_workweek_navigation import _meta_from_html
        return _meta_from_html(self.html(url), 'name="intent" value="confirm"')

    def post(self, hours, categories=None, notes=None, intent="confirm", meta=None):
        return self.client.post(
            self.url(),
            _post_data(meta or self.meta(), hours, categories, notes, intent))

    def test_page_shows_actual_dates_saved_hours_cancel_and_confirm(self):
        html = self.html()
        for offset in range(7):
            self.assertIn(_day(offset).isoformat(), html)
        self.assertIn("saved 8.00 h", html)
        self.assertIn("this week only", html)
        self.assertIn("Save these day hours and confirm this week", html)
        self.assertIn("Save day changes only", html)
        self.assertIn(reverse("workweek_detail", args=[self.week.pk]), html)
        self.assertIn("Cancel", html)

    def test_detail_page_offers_day_entry_only_where_days_are_known(self):
        self.assertIn("day by day", self.html(
            reverse("workweek_detail", args=[self.week.pk])))
        weekly_only = _week(self.engagement, baseline="32",
                            start=MONDAY + dt.timedelta(days=7))
        self.assertNotIn("day by day", self.html(
            reverse("workweek_detail", args=[weekly_only.pk])))

    def test_blank_friday_blocks_the_save_and_writes_nothing(self):
        response = self.post({0: "8", 1: "8", 2: "8", 3: "8", 4: "", 5: "", 6: ""})
        self.assertEqual(response.status_code, 200)
        self.assertIn("A blank day is not a zero", response.content.decode())
        self.week.refresh_from_db()
        self.assertEqual(self.week.status, WORK_WEEK_NEEDS_CONFIRMATION)
        self.assertEqual(self.week.revision, 1)
        self.assertEqual(self.week.adjustments.count(), 0)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)

    def test_explicit_zero_friday_confirms_the_week_at_32(self):
        hours = {offset: "8" for offset in range(4)} | {4: "0", 5: "", 6: ""}
        response = self.post(hours, categories={4: "Vacation"},
                             notes={4: "Family day"})
        self.assertRedirects(response, reverse("workweek_detail", args=[self.week.pk]))
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("32"))
        self.assertEqual(self.week.status, WORK_WEEK_CONFIRMED)
        adjustment = self.week.adjustments.get()
        self.assertEqual((adjustment.service_date, adjustment.hours, adjustment.note),
                         (_day(4), Decimal("-8.00"), "Family day"))

    def test_weekend_hours_are_recorded_on_their_actual_date(self):
        hours = {0: "8", 1: "8", 2: "8", 3: "8", 4: "0", 5: "4", 6: ""}
        self.post(hours, categories={4: "Vacation", 5: "Extra work"},
                  intent="confirm")
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("36"))
        dated = {a.service_date: a.hours for a in self.week.adjustments.all()}
        self.assertEqual(dated, {_day(4): Decimal("-8.00"), _day(5): Decimal("4.00")})

    def test_a_changed_day_without_a_reason_is_refused_on_the_page(self):
        response = self.post({0: "8", 1: "6", 2: "8", 3: "8", 4: "8", 5: "", 6: ""})
        self.assertEqual(response.status_code, 200)
        self.assertIn("Give a reason for the change", response.content.decode())
        self.week.refresh_from_db()
        self.assertEqual(self.week.revision, 1)
        self.assertEqual(self.week.adjustments.count(), 0)

    def test_more_than_hundredths_is_refused_instead_of_rounded(self):
        response = self.post({0: "7.254", 1: "8", 2: "8", 3: "8", 4: "8", 5: "", 6: ""},
                             categories={0: "Extra work"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("at most two decimal places", response.content.decode())
        self.assertEqual(self.week.adjustments.count(), 0)

    def test_save_only_keeps_the_week_in_needs_confirmation(self):
        response = self.post({0: "6", 1: "8", 2: "8", 3: "8", 4: "8", 5: "", 6: ""},
                             categories={0: "Sick / Personal"}, intent="save")
        self.assertRedirects(response, self.url())
        self.week.refresh_from_db()
        self.assertEqual(self.week.status, WORK_WEEK_NEEDS_CONFIRMATION)
        self.assertEqual(self.week.effective_hours, Decimal("38"))
        self.assertEqual(self.week.revision, 2)

    def test_missing_write_credentials_fail_closed(self):
        data = _post_data({}, {offset: "8" for offset in range(5)}, intent="confirm")
        response = self.client.post(self.url(), data)
        self.assertRedirects(response, reverse("workweek_detail", args=[self.week.pk]))
        self.week.refresh_from_db()
        self.assertEqual(self.week.revision, 1)
        self.assertEqual(self.week.adjustments.count(), 0)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)

    def test_a_stale_page_shows_the_conflict_instead_of_overwriting(self):
        meta = self.meta()
        execute_week_change(
            week_id=self.week.pk, expected_revision=self.week.revision,
            user=self.owner, submission_id=uuid.uuid4(), operation=OP_ADD_ADJUSTMENT,
            payload={"service_date": _day(1), "category": "Vacation",
                     "hours": Decimal("-2"), "note": "Saved first"},
            source="service")
        response = self.client.post(self.url(), _post_data(
            meta, {0: "8", 1: "6", 2: "8", 3: "10", 4: "8", 5: "", 6: ""},
            categories={1: "Vacation", 3: "Extra work"}, intent="confirm"))
        self.assertEqual(response.status_code, 409)
        body = response.content.decode()
        self.assertIn("This week changed before your submission was saved", body)
        self.assertIn(_day(3).isoformat(), body)
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("38"))
        self.assertEqual(self.week.revision, 2)
        self.assertEqual(self.week.status, WORK_WEEK_NEEDS_CONFIRMATION)

    def test_a_stale_post_that_no_longer_validates_shows_the_conflict(self):
        """A stale submission whose values now fail validation shows 409 first."""
        meta = self.meta()                       # revision-1 write credentials
        execute_week_change(                     # another tab: Tuesday 8 -> 6, with a reason
            week_id=self.week.pk, expected_revision=self.week.revision,
            user=self.owner, submission_id=uuid.uuid4(), operation=OP_ADD_ADJUSTMENT,
            payload={"service_date": _day(1), "category": "Vacation",
                     "hours": Decimal("-2"), "note": "Saved first"},
            source="service")
        # The stale page still holds Tuesday 8 with no reason. Against the saved
        # Tuesday 6 that is now an unreasoned change, so the form no longer
        # validates. It must show the conflict, not rebase the stale value on the
        # newer revision with freshly issued credentials.
        response = self.client.post(self.url(), _post_data(
            meta, {0: "8", 1: "8", 2: "8", 3: "8", 4: "8", 5: "", 6: ""}, intent="confirm"))
        self.assertEqual(response.status_code, 409)
        body = response.content.decode()
        self.assertIn("This week changed before your submission was saved", body)
        self.assertIn(_day(1).isoformat(), body)          # the proposed day is shown
        self.assertIn("8", body)                          # exactly the stale value entered
        # No fresh write credentials are issued on the conflict page.
        self.assertNotIn('name="submission_id"', body)
        self.assertNotIn('name="form_proof"', body)
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("38"))
        self.assertEqual(self.week.revision, 2)
        self.assertEqual(self.week.status, WORK_WEEK_NEEDS_CONFIRMATION)
        self.assertEqual(self.week.adjustments.count(), 1)   # only the other tab's change
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)

    def test_a_second_identical_submit_records_one_change(self):
        hours = {0: "8", 1: "6", 2: "8", 3: "8", 4: "8", 5: "", 6: ""}
        meta = self.meta()
        self.client.post(self.url(), _post_data(meta, hours, categories={1: "Vacation"},
                                                intent="confirm"))
        response = self.client.post(self.url(), _post_data(meta, hours,
                                                           categories={1: "Vacation"},
                                                           intent="confirm"))
        self.assertRedirects(response, reverse("workweek_detail", args=[self.week.pk]))
        self.week.refresh_from_db()
        self.assertEqual(self.week.revision, 2)
        self.assertEqual(self.week.effective_hours, Decimal("38"))
        self.assertEqual(self.week.adjustments.count(), 1)
        self.assertEqual(WeekChangeReceipt.objects.count(), 1)

    def test_a_weekly_only_week_cannot_open_day_entry(self):
        weekly_only = _week(self.engagement, baseline="32",
                            start=MONDAY + dt.timedelta(days=7))
        response = self.client.get(
            reverse("workweek_daily_entry", args=[weekly_only.pk]), follow=True)
        self.assertRedirects(response, reverse("workweek_detail", args=[weekly_only.pk]))
        self.assertIn("only known as a weekly total",
                      response.content.decode())
        self.assertEqual(weekly_only.adjustments.count(), 0)

    def test_a_confirmed_week_is_sent_to_the_correction_flow(self):
        confirm_week(self.week, actor="owner")
        response = self.client.get(self.url(), follow=True)
        self.assertRedirects(response, reverse("workweek_detail", args=[self.week.pk]))
        self.assertIn("Change confirmed hours", response.content.decode())
        self.assertEqual(self.week.adjustments.count(), 0)

    def test_browsing_the_page_writes_nothing(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as queries:
            self.html()
            self.html()
        self.assertFalse(any(q["sql"].startswith(("UPDATE", "INSERT", "DELETE"))
                             for q in queries))
        self.week.refresh_from_db()
        self.assertEqual(self.week.revision, 1)
        self.assertEqual(self.week.status, WORK_WEEK_NEEDS_CONFIRMATION)
        self.assertEqual(WeekChangeReceipt.objects.count(), 0)


class DailyEntryHolidayTest(TestCase):
    """Holidays stay advisory: they are shown, never deducted (M2 D-8)."""

    def setUp(self):
        _, _, _, self.engagement = _make_base()
        self.owner = _make_owner()
        self.client.force_login(self.owner)
        self.monday = dt.date(2026, 12, 21)          # Christmas Friday 2026-12-25
        self.week = _week(self.engagement, start=self.monday)

    def test_the_holiday_is_shown_and_hours_are_not_reduced(self):
        html = self.client.get(reverse("workweek_daily_entry",
                                       args=[self.week.pk])).content.decode()
        self.assertIn("Holiday reminder", html)
        self.assertIn("Christmas Day", html)
        self.assertIn("2026-12-25", html)
        from .tests_workweek_navigation import _meta_from_html
        meta = _meta_from_html(html, 'name="intent" value="confirm"')
        response = self.client.post(
            reverse("workweek_daily_entry", args=[self.week.pk]),
            _post_data(meta, {offset: "8" for offset in range(5)}, intent="confirm"))
        self.assertRedirects(response, reverse("workweek_detail", args=[self.week.pk]))
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("40"))
        self.assertEqual(self.week.adjustments.count(), 0)
