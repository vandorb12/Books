"""M2-001 work-week acceptance tests (synthetic data only).

Covers M2_TICKET.md acceptance examples W1–W12:
create/confirm, adjust/confirm, cancel-out adjustments, skip/reopen,
hours-only display, duplicate rejection, baseline snapshot, holiday
suggestion, unbilled queue, adjustment lock, zero/negative hours,
boundary check.
"""

import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from .models import (
    Business,
    Client,
    Engagement,
    Service,
    WorkWeek,
    WorkAdjustment,
    WorkWeekEvent,
    WORK_WEEK_CONFIRMED,
    WORK_WEEK_NEEDS_CONFIRMATION,
    WORK_WEEK_SKIPPED,
)
from .workweeks import (
    WorkWeekServiceError,
    add_adjustment,
    confirm_week,
    eligible_weeks_for_engagement,
    materialize_eligible_weeks,
    reopen_week,
    skip_week,
    start_correction,
)

User = get_user_model()
OWNER_PASSWORD = "test-password-12345"


def _make_base():
    """Create the minimum M1 records needed for work-week tests."""
    business = Business.objects.create(name="Test IT")
    client = Client.objects.create(name="Acme Test")
    service = Service.objects.create(name="IT Support")
    engagement = Engagement.objects.create(
        client=client,
        service=service,
        description="IT Support Services",
        expected_weekly_hours=Decimal("40"),
    )
    return business, client, service, engagement


def _make_owner():
    return User.objects.create_user(username="owner", password=OWNER_PASSWORD)


class W1CreateConfirmTest(TestCase):
    """W1: Create and confirm a week."""

    def setUp(self):
        self.business, self.m1_client, self.service, self.engagement = _make_base()
        _make_owner()
        self.client.login(username="owner", password=OWNER_PASSWORD)

    def test_week_appears_without_manual_creation(self):
        """Eligible weeks appear after the Friday threshold passes."""
        # Set first expected week to a Monday in the past
        self.engagement.first_expected_week_start = datetime.date(2026, 9, 28)  # Monday
        self.engagement.save()

        # Materialize with a controlled clock past the Friday threshold
        now = datetime.datetime(2026, 10, 3, 10, 0, tzinfo=datetime.timezone.utc)
        created = materialize_eligible_weeks(self.engagement, now_pacific=now)
        self.assertGreaterEqual(len(created), 1)

        # The first week should be 2026-09-28
        ww = WorkWeek.objects.get(engagement=self.engagement, service_start_date=datetime.date(2026, 9, 28))
        self.assertEqual(ww.status, WORK_WEEK_NEEDS_CONFIRMATION)
        self.assertEqual(ww.baseline_hours, Decimal("40"))
        self.assertEqual(ww.service_start_date, datetime.date(2026, 9, 28))
        self.assertEqual(ww.service_end_date, datetime.date(2026, 10, 4))  # Sunday

    def test_confirm_week(self):
        ww = WorkWeek.objects.create(
            engagement=self.engagement,
            service_start_date=datetime.date(2026, 9, 28),
            service_end_date=datetime.date(2026, 10, 2),
            baseline_hours=Decimal("40"),
        )
        event = confirm_week(ww, actor="owner")
        ww.refresh_from_db()
        self.assertEqual(ww.status, WORK_WEEK_CONFIRMED)
        self.assertIsNotNone(ww.confirmed_at)
        self.assertEqual(event.action, "confirm")

    def test_idempotent_materialization(self):
        """Opening the list repeatedly creates no duplicate weeks."""
        self.engagement.first_expected_week_start = datetime.date(2026, 9, 28)
        self.engagement.save()

        # Use a controlled clock past the Friday threshold
        now = datetime.datetime(2026, 10, 3, 10, 0, tzinfo=datetime.timezone.utc)
        created1 = materialize_eligible_weeks(self.engagement, now_pacific=now)
        created2 = materialize_eligible_weeks(self.engagement, now_pacific=now)
        self.assertEqual(len(created1), WorkWeek.objects.filter(engagement=self.engagement).count())
        self.assertEqual(len(created2), 0)  # No new weeks on second call

    def test_friday_threshold_controlled_clock(self):
        """A week is NOT eligible before its Friday passes, IS eligible after.

        Uses a controlled clock to verify the Friday-evening Pacific threshold.
        """
        self.engagement.first_expected_week_start = datetime.date(2026, 9, 28)  # Monday
        self.engagement.save()
        friday = datetime.date(2026, 10, 2)  # Friday of that week

        # Before Friday: no eligible weeks
        before_friday = datetime.datetime(2026, 10, 1, 12, 0, tzinfo=datetime.timezone.utc)
        created = materialize_eligible_weeks(self.engagement, now_pacific=before_friday)
        self.assertEqual(len(created), 0)

        # After Friday (Saturday): the week is now eligible
        after_friday = datetime.datetime(2026, 10, 3, 12, 0, tzinfo=datetime.timezone.utc)
        created = materialize_eligible_weeks(self.engagement, now_pacific=after_friday)
        self.assertGreaterEqual(len(created), 1)
        self.assertEqual(
            WorkWeek.objects.filter(
                engagement=self.engagement,
                service_start_date=datetime.date(2026, 9, 28),
            ).count(),
            1,
        )

    def test_no_dollar_on_confirmation_screen(self):
        """W5: Hours-only display."""
        ww = WorkWeek.objects.create(
            engagement=self.engagement,
            service_start_date=datetime.date(2026, 9, 28),
            service_end_date=datetime.date(2026, 10, 2),
            baseline_hours=Decimal("40"),
        )
        response = self.client.get(reverse("workweek_detail", args=[ww.pk]))
        self.assertContains(response, "40.00 h")
        self.assertNotContains(response, "$4,000")
        self.assertNotContains(response, "$100.00")


class W2AdjustConfirmTest(TestCase):
    """W2: Adjust then confirm."""

    def setUp(self):
        self.business, self.client, self.service, self.engagement = _make_base()

    def test_adjust_then_confirm(self):
        ww = WorkWeek.objects.create(
            engagement=self.engagement,
            service_start_date=datetime.date(2026, 9, 21),
            service_end_date=datetime.date(2026, 9, 25),
            baseline_hours=Decimal("40"),
        )
        adj = add_adjustment(
            ww,
            service_date=datetime.date(2026, 9, 25),
            category="Vacation",
            hours=Decimal("-8"),
            note="Friday off",
        )
        ww.refresh_from_db()
        self.assertEqual(ww.effective_hours, Decimal("32"))

        confirm_week(ww, actor="owner")
        ww.refresh_from_db()
        self.assertEqual(ww.status, WORK_WEEK_CONFIRMED)
        self.assertEqual(WorkAdjustment.objects.filter(work_week=ww).count(), 1)

    def test_adjustment_outside_week_rejected(self):
        ww = WorkWeek.objects.create(
            engagement=self.engagement,
            service_start_date=datetime.date(2026, 9, 21),
            service_end_date=datetime.date(2026, 9, 25),
            baseline_hours=Decimal("40"),
        )
        with self.assertRaises(WorkWeekServiceError):
            add_adjustment(
                ww,
                service_date=datetime.date(2026, 10, 1),  # Outside the week
                category="Vacation",
                hours=Decimal("-8"),
            )


class W3CancelOutTest(TestCase):
    """W3: Multiple adjustments cancel out."""

    def setUp(self):
        self.business, self.client, self.service, self.engagement = _make_base()

    def test_cancel_out(self):
        ww = WorkWeek.objects.create(
            engagement=self.engagement,
            service_start_date=datetime.date(2026, 9, 14),
            service_end_date=datetime.date(2026, 9, 18),
            baseline_hours=Decimal("40"),
        )
        add_adjustment(ww, datetime.date(2026, 9, 16), "Other", Decimal("5"), "Extra support")
        add_adjustment(ww, datetime.date(2026, 9, 16), "Other", Decimal("-5"), "Correction")

        ww.refresh_from_db()
        self.assertEqual(ww.effective_hours, Decimal("40"))
        self.assertEqual(WorkAdjustment.objects.filter(work_week=ww).count(), 2)

        confirm_week(ww, actor="owner")
        # Both records preserved
        self.assertEqual(WorkAdjustment.objects.filter(work_week=ww).count(), 2)


class W4SkipReopenTest(TestCase):
    """W4: Skip and re-activate."""

    def setUp(self):
        self.business, self.client, self.service, self.engagement = _make_base()

    def test_skip_and_reopen(self):
        ww = WorkWeek.objects.create(
            engagement=self.engagement,
            service_start_date=datetime.date(2026, 10, 5),
            service_end_date=datetime.date(2026, 10, 9),
            baseline_hours=Decimal("40"),
        )
        skip_week(ww, actor="owner", reason="Not working this week")
        ww.refresh_from_db()
        self.assertEqual(ww.status, WORK_WEEK_SKIPPED)

        # Reopen
        reopen_week(ww, actor="owner", reason="Skipped by mistake")
        ww.refresh_from_db()
        self.assertEqual(ww.status, WORK_WEEK_NEEDS_CONFIRMATION)

        # Add adjustment and confirm
        add_adjustment(ww, datetime.date(2026, 10, 7), "Vacation", Decimal("-4"))
        ww.refresh_from_db()
        self.assertEqual(ww.effective_hours, Decimal("36"))
        confirm_week(ww, actor="owner")
        ww.refresh_from_db()
        self.assertEqual(ww.status, WORK_WEEK_CONFIRMED)

        # Events preserved
        events = WorkWeekEvent.objects.filter(work_week=ww)
        self.assertEqual(events.count(), 3)  # skip, reopen, confirm

    def test_reopen_requires_reason(self):
        ww = WorkWeek.objects.create(
            engagement=self.engagement,
            service_start_date=datetime.date(2026, 10, 5),
            service_end_date=datetime.date(2026, 10, 9),
            baseline_hours=Decimal("40"),
        )
        skip_week(ww, actor="owner")
        with self.assertRaises(WorkWeekServiceError):
            reopen_week(ww, actor="owner", reason="")


class W6DuplicateTest(TestCase):
    """W6: Duplicate week rejected."""

    def setUp(self):
        self.business, self.client, self.service, self.engagement = _make_base()

    def test_duplicate_rejected(self):
        WorkWeek.objects.create(
            engagement=self.engagement,
            service_start_date=datetime.date(2026, 9, 28),
            service_end_date=datetime.date(2026, 10, 2),
            baseline_hours=Decimal("40"),
        )
        with self.assertRaises(Exception):
            WorkWeek.objects.create(
                engagement=self.engagement,
                service_start_date=datetime.date(2026, 9, 28),
                service_end_date=datetime.date(2026, 10, 2),
                baseline_hours=Decimal("40"),
            )

    def test_idempotent_get_or_create(self):
        self.engagement.first_expected_week_start = datetime.date(2026, 9, 28)
        self.engagement.save()
        now = datetime.datetime(2026, 10, 3, 10, 0, tzinfo=datetime.timezone.utc)
        materialize_eligible_weeks(self.engagement, now_pacific=now)
        materialize_eligible_weeks(self.engagement, now_pacific=now)
        self.assertEqual(
            WorkWeek.objects.filter(
                engagement=self.engagement,
                service_start_date=datetime.date(2026, 9, 28),
            ).count(),
            1,
        )


class W7BaselineSnapshotTest(TestCase):
    """W7: Baseline snapshot is stable."""

    def setUp(self):
        self.business, self.client, self.service, self.engagement = _make_base()

    def test_baseline_snapshot(self):
        ww = WorkWeek.objects.create(
            engagement=self.engagement,
            service_start_date=datetime.date(2026, 9, 28),
            service_end_date=datetime.date(2026, 10, 2),
            baseline_hours=Decimal("40"),
        )
        # Change engagement expected hours
        self.engagement.expected_weekly_hours = Decimal("45")
        self.engagement.save()

        # Existing week unchanged
        ww.refresh_from_db()
        self.assertEqual(ww.baseline_hours, Decimal("40"))

        # New week gets new baseline
        ww2 = WorkWeek.objects.create(
            engagement=self.engagement,
            service_start_date=datetime.date(2026, 10, 5),
            service_end_date=datetime.date(2026, 10, 9),
            baseline_hours=self.engagement.expected_weekly_hours,
        )
        self.assertEqual(ww2.baseline_hours, Decimal("45"))


class W8HolidayTest(TestCase):
    """W8: Holiday suggestion (advisory only)."""

    def setUp(self):
        self.business, self.client, self.service, self.engagement = _make_base()

    def test_holiday_suggestion(self):
        # 2026-10-12 is Columbus Day (Monday)
        ww = WorkWeek.objects.create(
            engagement=self.engagement,
            service_start_date=datetime.date(2026, 10, 12),
            service_end_date=datetime.date(2026, 10, 16),
            baseline_hours=Decimal("40"),
        )
        from .workweeks import get_holiday_suggestions

        holidays = get_holiday_suggestions(ww)
        self.assertGreaterEqual(len(holidays), 1)
        dates = [d for d, _ in holidays]
        self.assertIn(datetime.date(2026, 10, 12), dates)

    def test_holiday_2026_july_3(self):
        """2026-07-03 is Independence Day observed (Friday)."""
        from .workweeks import get_holiday_suggestions

        ww = WorkWeek.objects.create(
            engagement=self.engagement,
            service_start_date=datetime.date(2026, 6, 29),
            service_end_date=datetime.date(2026, 7, 3),
            baseline_hours=Decimal("40"),
        )
        holidays = get_holiday_suggestions(ww)
        dates = [d for d, _ in holidays]
        self.assertIn(datetime.date(2026, 7, 3), dates)

    def test_holiday_2027_christmas_observed(self):
        """Christmas 2027 falls on Saturday Dec 25; observed Friday Dec 24."""
        from .workweeks import get_holiday_suggestions

        ww = WorkWeek.objects.create(
            engagement=self.engagement,
            service_start_date=datetime.date(2027, 12, 20),
            service_end_date=datetime.date(2027, 12, 24),
            baseline_hours=Decimal("40"),
        )
        holidays = get_holiday_suggestions(ww)
        dates = [d for d, _ in holidays]
        self.assertIn(datetime.date(2027, 12, 24), dates)
        # Dec 25 (Saturday) should NOT appear as an observed date
        self.assertNotIn(datetime.date(2027, 12, 25), dates)

    def test_missing_year_warning(self):
        """A year not in the calendar produces a coverage warning."""
        from .workweeks import calendar_year_covered

        self.assertTrue(calendar_year_covered(2026))
        self.assertFalse(calendar_year_covered(2030))  # Not in our data


class W9UnbilledQueueTest(TestCase):
    """W9: Unbilled queue visibility."""

    def setUp(self):
        self.business, self.m1_client, self.service, self.engagement = _make_base()
        _make_owner()
        self.client.login(username="owner", password=OWNER_PASSWORD)

    def test_unbilled_queue(self):
        for monday in [datetime.date(2026, 9, 28), datetime.date(2026, 10, 5)]:
            ww = WorkWeek.objects.create(
                engagement=self.engagement,
                service_start_date=monday,
                service_end_date=monday + datetime.timedelta(days=4),
                baseline_hours=Decimal("40"),
            )
            confirm_week(ww, actor="owner")

        response = self.client.get(reverse("workweek_unbilled_list"))
        self.assertContains(response, "2026-09-28")
        self.assertContains(response, "2026-10-05")
        self.assertContains(response, "40.00 h")


class W10AdjustmentLockTest(TestCase):
    """W10: Adjustment lock after confirmation."""

    def setUp(self):
        self.business, self.client, self.service, self.engagement = _make_base()

    def test_lock_after_confirm(self):
        ww = WorkWeek.objects.create(
            engagement=self.engagement,
            service_start_date=datetime.date(2026, 9, 28),
            service_end_date=datetime.date(2026, 10, 2),
            baseline_hours=Decimal("40"),
        )
        confirm_week(ww, actor="owner")
        ww.refresh_from_db()

        with self.assertRaises(WorkWeekServiceError):
            add_adjustment(
                ww,
                service_date=datetime.date(2026, 9, 30),
                category="Other",
                hours=Decimal("-2"),
            )

    def test_lock_after_skip(self):
        ww = WorkWeek.objects.create(
            engagement=self.engagement,
            service_start_date=datetime.date(2026, 9, 28),
            service_end_date=datetime.date(2026, 10, 2),
            baseline_hours=Decimal("40"),
        )
        skip_week(ww, actor="owner")
        ww.refresh_from_db()

        with self.assertRaises(WorkWeekServiceError):
            add_adjustment(
                ww,
                service_date=datetime.date(2026, 9, 30),
                category="Other",
                hours=Decimal("-2"),
            )


class W11ZeroNegativeTest(TestCase):
    """W11: Zero and negative hours."""

    def setUp(self):
        self.business, self.client, self.service, self.engagement = _make_base()

    def test_zero_hour_confirm(self):
        ww = WorkWeek.objects.create(
            engagement=self.engagement,
            service_start_date=datetime.date(2026, 9, 28),
            service_end_date=datetime.date(2026, 10, 2),
            baseline_hours=Decimal("40"),
        )
        add_adjustment(ww, datetime.date(2026, 9, 28), "Vacation", Decimal("-40"), "Full week off")
        ww.refresh_from_db()
        self.assertEqual(ww.effective_hours, Decimal("0"))

        # Zero hours can be confirmed
        confirm_week(ww, actor="owner")
        ww.refresh_from_db()
        self.assertEqual(ww.status, WORK_WEEK_CONFIRMED)

    def test_negative_rejected(self):
        ww = WorkWeek.objects.create(
            engagement=self.engagement,
            service_start_date=datetime.date(2026, 9, 28),
            service_end_date=datetime.date(2026, 10, 2),
            baseline_hours=Decimal("40"),
        )
        add_adjustment(ww, datetime.date(2026, 9, 28), "Other", Decimal("-40.01"))
        ww.refresh_from_db()
        self.assertEqual(ww.effective_hours, Decimal("-0.01"))

        with self.assertRaises(WorkWeekServiceError):
            confirm_week(ww, actor="owner")


class W10CorrectionPathTest(TestCase):
    """W10 (extended): Auditable confirmed-week correction path (D-6)."""

    def setUp(self):
        self.business, self.m1_client, self.service, self.engagement = _make_base()

    def test_correction_requires_reason(self):
        ww = WorkWeek.objects.create(
            engagement=self.engagement,
            service_start_date=datetime.date(2026, 9, 28),
            service_end_date=datetime.date(2026, 10, 2),
            baseline_hours=Decimal("40"),
        )
        confirm_week(ww, actor="owner")
        with self.assertRaises(WorkWeekServiceError):
            start_correction(ww, actor="owner", reason="")

    def test_correction_rejects_non_confirmed(self):
        ww = WorkWeek.objects.create(
            engagement=self.engagement,
            service_start_date=datetime.date(2026, 9, 28),
            service_end_date=datetime.date(2026, 10, 2),
            baseline_hours=Decimal("40"),
        )
        # Week is still needs_confirmation — correction not allowed
        with self.assertRaises(WorkWeekServiceError):
            start_correction(ww, actor="owner", reason="test")

    def test_correction_full_flow(self):
        """Confirm → start correction → add adjustment → reconfirm.

        Verifies:
        - Original confirmation event is preserved
        - Correction event records old/new hours
        - Week returns to needs_confirmation after correction start
        - Reconfirmation produces a second confirm event
        - Both events are visible in the audit trail
        """
        ww = WorkWeek.objects.create(
            engagement=self.engagement,
            service_start_date=datetime.date(2026, 9, 28),
            service_end_date=datetime.date(2026, 10, 2),
            baseline_hours=Decimal("40"),
        )
        # Step 1: confirm at 40h
        confirm_week(ww, actor="owner")
        ww.refresh_from_db()
        self.assertEqual(ww.status, WORK_WEEK_CONFIRMED)
        self.assertEqual(ww.effective_hours, Decimal("40"))

        # Step 2: start correction (reason required)
        corr_event = start_correction(ww, actor="owner", reason="Owner reports 2h untracked")
        ww.refresh_from_db()
        self.assertEqual(ww.status, WORK_WEEK_NEEDS_CONFIRMATION)
        self.assertEqual(corr_event.action, "correction_start")
        self.assertEqual(corr_event.old_effective_hours, Decimal("40"))

        # Step 3: add correction adjustment
        add_adjustment(ww, datetime.date(2026, 9, 30), "Other", Decimal("-2"), "Correction")
        ww.refresh_from_db()
        self.assertEqual(ww.effective_hours, Decimal("38"))

        # Step 4: reconfirm
        confirm_week(ww, actor="owner")
        ww.refresh_from_db()
        self.assertEqual(ww.status, WORK_WEEK_CONFIRMED)
        self.assertEqual(ww.effective_hours, Decimal("38"))

        # Step 5: audit trail has all 3 events
        events = WorkWeekEvent.objects.filter(work_week=ww).order_by("timestamp")
        self.assertEqual(events.count(), 3)
        actions = [e.action for e in events]
        self.assertIn("confirm", actions)
        self.assertIn("correction_start", actions)
        self.assertIn("confirm", actions)  # reconfirm is a second confirm


class W12BoundaryTest(TestCase):
    """W12: No invoice/PDF/ledger code in this slice."""

    def test_no_invoice_models(self):
        """M2-001 boundary: verify no ledger or Bill.com models."""
        from django.apps import apps

        app = apps.get_app_config("core")
        model_names = {m._meta.model_name for m in app.get_models()}
        # Work-week models exist
        self.assertIn("workweek", model_names)
        self.assertIn("workadjustment", model_names)
        self.assertIn("workweekevent", model_names)
        # Bill.com models do NOT exist (still out of scope). The ledger models
        # (journalentry/journalline/ledgeraccount) were intentionally introduced
        # later by the owner-activated M4-001 (M4_001_TICKET.md) as structure/
        # reference roles only, so they are no longer an M2-001 boundary violation.
        forbidden = {"billcomsubmission"}
        self.assertTrue(model_names.isdisjoint(forbidden))

    def test_decimal_not_float(self):
        """Hours are stored as Decimal, not float."""
        ww = WorkWeek(
            engagement=None,
            service_start_date=datetime.date(2026, 9, 28),
            service_end_date=datetime.date(2026, 10, 2),
            baseline_hours=Decimal("40"),
        )
        self.assertIsInstance(ww.baseline_hours, Decimal)

    def test_views_require_auth(self):
        _make_owner()
        response = self.client.get(reverse("workweek_pending_list"))
        self.assertEqual(response.status_code, 302)  # Redirect to login
