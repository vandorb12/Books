from datetime import date, datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import TestCase

from .models import AcceptedHolidayCalendar, ReminderDecision, ReminderOccurrence, WorkWeek
from .reminders import dashboard, decide, scan
from .tests_m2_001 import _make_base
from .workweeks import (
    PACIFIC, WorkWeekServiceError, add_adjustment, billing_month, confirm_week,
    followup_due, get_holiday_suggestions, materialize_eligible_weeks, missing_holiday_years,
    next_confirmation, week_activity,
)


def hours_at(when):
    """The Hours group the overview would show at this instant."""
    return dict(dashboard(when)["groups"]).get("Hours", [])


class ServiceWeekTests(TestCase):
    monday = date(2026, 3, 30)
    due = datetime(2026, 4, 3, 18, tzinfo=PACIFIC)

    def setUp(self):
        self.business, _, _, self.engagement = _make_base()
        self.engagement.first_expected_week_start = self.monday
        self.engagement.save()

    def materialize(self, when=None):
        return materialize_eligible_weeks(self.engagement, now_pacific=when or self.due)

    def test_followup_reuses_one_week_and_stops_on_confirmation(self):
        def hours(at):
            return dict(dashboard(at)["groups"])["Hours"]

        followup = datetime(2026, 4, 6, 9, tzinfo=PACIFIC)
        self.assertFalse(hours(self.due - timedelta(seconds=1)))
        first, = hours(self.due)
        self.assertEqual(first["followup_at"], followup)
        self.assertFalse(hours(followup - timedelta(seconds=1))[0].get("followup_due"))
        scan(self.due)
        scan(followup)
        scan(followup)
        self.assertFalse(WorkWeek.objects.exists())
        # One task row for the week, and its due stays the first prompt: the
        # follow-up re-prompts the same task instead of rewriting the earlier date.
        self.assertEqual(ReminderOccurrence.objects.count(), 1)
        occurrence = ReminderOccurrence.objects.get(source=first["key"])
        self.assertEqual(occurrence.cycle, self.monday)
        self.assertEqual(occurrence.due, self.due)
        second, = hours(followup)
        self.assertTrue(second["followup_due"])
        self.assertEqual(first["key"], second["key"])
        self.assertTrue(decide(second["token"], followup))
        self.assertFalse(hours(followup)[0].get("followup_due"))
        week, = self.materialize()
        confirm_week(week, actor="tester")
        self.assertFalse(hours(followup))

    def test_next_prompt_is_the_earlier_of_followup_and_next_review(self):
        # Before the review, the next prompt is that review.
        self.assertEqual(next_confirmation(self.business, datetime(2026, 4, 3, 17, tzinfo=PACIFIC)),
                         datetime(2026, 4, 3, 18, tzinfo=PACIFIC))
        # Once the due week's review has passed, its Monday follow-up comes first:
        # promising the next Friday instead would overstate when the app next checks.
        self.assertEqual(next_confirmation(self.business, self.due),
                         datetime(2026, 4, 6, 9, tzinfo=PACIFIC))
        self.assertEqual(next_confirmation(self.business, datetime(2026, 4, 6, 9, 1, tzinfo=PACIFIC)),
                         datetime(2026, 4, 10, 18, tzinfo=PACIFIC))

    def test_first_scan_after_dst_and_custom_followup(self):
        self.assertEqual(followup_due(self.business, date(2026, 3, 2)),
                         datetime(2026, 3, 9, 9, tzinfo=PACIFIC))
        self.business.followup_weekday = "sun"
        self.business.followup_time = time(2, 30)
        self.business.save()
        self.assertEqual(followup_due(self.business, date(2026, 3, 2)),
                         datetime(2026, 3, 8, 3, tzinfo=PACIFIC))
        scan(datetime(2026, 4, 6, 10, tzinfo=PACIFIC))
        row = ReminderOccurrence.objects.get(source__startswith="confirm:")
        self.assertEqual(row.due, datetime(2026, 4, 3, 18, tzinfo=PACIFIC))
        # The follow-up is the later prompt of the same week, not its own task.
        self.assertEqual(followup_due(self.business, date(2026, 3, 30)),
                         datetime(2026, 4, 5, 2, 30, tzinfo=PACIFIC))
        self.assertEqual(ReminderOccurrence.objects.count(), 1)

    def test_friday_threshold_and_sunday_span_with_weekend_work(self):
        self.assertEqual(self.materialize(self.due - timedelta(seconds=1)), [])
        week, = self.materialize()
        self.assertEqual(week.service_end_date, date(2026, 4, 5))
        self.assertEqual(self.materialize(), [])
        self.assertEqual(week_activity(week).daily[week.service_end_date], 0)
        add_adjustment(week, date(2026, 4, 4), "Support", Decimal(3))
        confirm_week(week, actor="tester")
        activity = week_activity(week)
        self.assertEqual(activity.worked_in(self.monday), 16)
        self.assertEqual(activity.worked_in(week.service_end_date), 27)
        self.assertEqual(activity.total, 43)
        self.assertEqual(activity.billing_month, date(2026, 4, 1))
        with self.assertRaises(WorkWeekServiceError):
            add_adjustment(week, week.service_end_date, "Support", Decimal(1))

    def test_existing_week_is_unchanged_and_its_total_is_not_spread(self):
        old = WorkWeek.objects.create(
            engagement=self.engagement, service_start_date=self.monday,
            service_end_date=date(2026, 4, 3), baseline_hours=40)
        before = WorkWeek.objects.values().get(pk=old.pk)
        self.assertEqual(self.materialize(), [])
        self.assertEqual(week_activity(old).undated, 40)
        self.assertEqual(week_activity(old).daily, {})
        self.assertEqual(WorkWeek.objects.values().get(pk=old.pk), before)

    def test_nonstandard_baseline_and_undated_correction(self):
        self.engagement.expected_weekly_hours = Decimal("27.5")
        week, = self.materialize()
        week.adjustments.create(service_date=None, category="invoice-work-correction",
                                hours=-2, note="Reduced weekly hours")
        add_adjustment(week, week.service_end_date, "Support", Decimal("1.5"))
        view = week_activity(week)
        self.assertEqual(view.undated, Decimal("25.5"))
        self.assertEqual(view.total, 27)
        self.assertEqual(view.daily, {week.service_end_date: Decimal("1.5")})

    def test_wednesday_matches_majority_across_month_and_year_boundaries(self):
        for start in (date(2026, 12, 28), date(2025, 6, 30), date(2026, 4, 27)):
            weekdays = [(start + timedelta(days=i)).replace(day=1) for i in range(5)]
            self.assertGreaterEqual(weekdays.count(billing_month(start)), 3)
        with patch("core.workweeks.calendar_year_covered", side_effect=lambda y: y == 2026):
            self.assertEqual(missing_holiday_years(WorkWeek(
                service_start_date=date(2026, 12, 28), service_end_date=date(2027, 1, 3))), [2027])

    def test_snooze_and_skip_cover_both_prompts_of_one_week(self):
        followup = datetime(2026, 4, 6, 9, tzinfo=PACIFIC)
        self.materialize()

        # Snoozing the Friday review quiets the whole task, follow-up included:
        # DEC-WORK-REVIEW-002 makes the Monday prompt the same task, not a new one.
        item, = hours_at(self.due)
        self.assertFalse(item.get("followup_due"))
        self.assertTrue(decide(item["token"], self.due))
        self.assertFalse(hours_at(self.due)[0].get("followup_due"))
        self.assertTrue(decide(item["token"], self.due))  # the same decision replays
        self.assertEqual(ReminderDecision.objects.count(), 1)
        # The snooze only reaches the next morning, so the Monday follow-up re-prompts.
        item, = hours_at(followup)
        self.assertTrue(item["followup_due"])
        self.assertTrue(decide(item["token"], followup))
        self.assertFalse(hours_at(followup)[0].get("followup_due"))
        # Skip clears the quiet period instead of adding a second task row.
        item, = hours_at(followup)
        self.assertTrue(item["quiet_until"])
        self.assertTrue(decide(item["token"], followup))
        self.assertFalse(hours_at(followup)[0]["quiet_until"])
        self.assertTrue(hours_at(followup)[0]["followup_due"])
        scan(self.due)
        scan(followup)
        occurrence, = ReminderOccurrence.objects.all()
        self.assertEqual(occurrence.cycle, self.monday)
        self.assertEqual(occurrence.due, self.due)

    def test_confirmation_before_either_prompt_leaves_no_prompt_or_task(self):
        followup = datetime(2026, 4, 6, 9, tzinfo=PACIFIC)
        week, = self.materialize()
        confirm_week(week, actor="tester")
        self.assertFalse(hours_at(self.due))
        self.assertFalse(hours_at(followup))
        scan(self.due)
        scan(followup)
        self.assertFalse(ReminderOccurrence.objects.filter(source__startswith="confirm:").exists())

    def test_the_stored_span_is_monday_to_friday_or_monday_to_sunday(self):
        # DEC-WORK-PRINT-003: a new week may end Sunday; a partial or shifted span
        # is not a week this ticket can create.
        for end in (date(2026, 4, 1), date(2026, 4, 2), date(2026, 4, 4), date(2026, 4, 6)):
            with self.subTest(end=end):
                with self.assertRaises(ValidationError):
                    WorkWeek(engagement=self.engagement, service_start_date=self.monday,
                             service_end_date=end, baseline_hours=40).full_clean()
        for end in (date(2026, 4, 3), date(2026, 4, 5)):
            week = WorkWeek(engagement=self.engagement, service_start_date=self.monday,
                            service_end_date=end, baseline_hours=40)
            week.full_clean()
            self.assertEqual(week.service_start_date, self.monday)

    def test_a_weekend_holiday_is_advisory_and_never_deducts_hours(self):
        week, = self.materialize()
        # The bundled calendar lists observed (weekday) dates, so widening a new
        # week to Sunday adds no bundled suggestion by itself.
        self.assertEqual(get_holiday_suggestions(week), [])
        calendar = AcceptedHolidayCalendar.objects.create(source="opm")
        calendar.entries.create(year=2026, date=date(2026, 4, 4), name="Synthetic Saturday holiday")
        # An accepted calendar is authoritative: its Saturday now surfaces for advice.
        self.assertEqual(get_holiday_suggestions(week),
                         [(date(2026, 4, 4), "Synthetic Saturday holiday")])
        add_adjustment(week, date(2026, 4, 4), "Support", Decimal(3))
        confirm_week(week, actor="tester")
        activity = week_activity(week)
        self.assertEqual(activity.total, 43)
        self.assertEqual(activity.daily[date(2026, 4, 4)], 3)
        self.assertEqual(activity.billing_month, date(2026, 4, 1))
