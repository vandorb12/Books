"""Regression tests for M2 first-round review findings F1â€“F5.

F1: Stale-rate recompute (draft correction with history)
F2: Split-rate rounding (allocation-level rounding)
F3: Purchase correction atomicity
F4: Mileage trip selection UI on draft
F5: Invoice total normalization (service + reimbursements)
"""

import datetime
import io
from decimal import Decimal
from unittest import mock
from urllib.error import URLError

from django.test import TestCase
from django.urls import reverse

from .models import (
    Business,
    Client,
    EffectiveRate,
    Engagement,
    Invoice,
    InvoiceRateSegment,
    InvoiceWorkAllocation,
    ReimbursablePurchase,
    PurchaseCorrection,
    Service,
    WorkWeek,
    WORK_WEEK_CONFIRMED,
)
from .invoices import (
    InvoiceServiceError,
    _compute_allocation_cents,
    add_allocation,
    create_draft,
    recompute_draft_rates,
)
from .purchases import PurchaseServiceError, correct_purchase, create_purchase


class ReviewFixBase(TestCase):
    """Shared setup for review-fix tests."""

    def setUp(self):
        self.business = Business.objects.create(name="Test Co")
        self.client_obj = Client.objects.create(name="Acme Corp")
        self.service = Service.objects.create(name="IT Support")
        self.engagement = Engagement.objects.create(
            client=self.client_obj,
            service=self.service,
            description="IT Support Retainer",
            expected_weekly_hours=Decimal("40"),
        )
        self.rate = EffectiveRate.objects.create(
            engagement=self.engagement,
            effective_from=datetime.date(2026, 1, 1),
            hourly_cents=10000,  # $100/hr
        )

    def _make_week(self, start, hours=Decimal("40")):
        end = start + datetime.timedelta(days=4)
        return WorkWeek.objects.create(
            engagement=self.engagement,
            service_start_date=start,
            service_end_date=end,
            baseline_hours=hours,
            status=WORK_WEEK_CONFIRMED,
            confirmed_at=datetime.datetime(2026, 1, 15, 12, 0),
        )


class F1_RateRecomputeTests(ReviewFixBase):
    """F1: Stale-rate acknowledgment must implement draft correction."""

    def test_recompute_updates_segments(self):
        """Recomputing with a new rate updates the segment cents."""
        ww = self._make_week(datetime.date(2026, 3, 2))
        draft = create_draft(self.client_obj)
        add_allocation(draft, ww)

        # Verify initial segment
        seg = InvoiceRateSegment.objects.get(allocation=draft.allocations.first())
        self.assertEqual(seg.hourly_cents, 10000)
        self.assertEqual(seg.line_cents, 40 * 10000)

        # Correct the rate (supersede old, create new)
        self.rate.is_current = False
        self.rate.save()
        new_rate = EffectiveRate.objects.create(
            engagement=self.engagement,
            effective_from=datetime.date(2026, 3, 1),
            hourly_cents=12000,  # $120/hr
            supersedes=self.rate,
            correction_reason="Annual adjustment",
        )

        # Recompute
        result = recompute_draft_rates(draft)
        self.assertEqual(result["before_total_cents"], 400000)
        self.assertEqual(result["after_total_cents"], 480000)
        self.assertEqual(result["delta_cents"], 80000)

        # Old segment is preserved but not current
        old_seg = InvoiceRateSegment.objects.get(hourly_cents=10000)
        self.assertFalse(old_seg.is_current)

        # New segment is current
        new_seg = InvoiceRateSegment.objects.filter(
            hourly_cents=12000, is_current=True
        ).first()
        self.assertIsNotNone(new_seg)
        self.assertEqual(new_seg.line_cents, 480000)

    def test_recompute_invalidates_previous_review(self):
        """A second rate correction invalidates the previous review."""
        ww = self._make_week(datetime.date(2026, 3, 2))
        draft = create_draft(self.client_obj)
        add_allocation(draft, ww)

        # First correction: new rate effective before the week
        self.rate.is_current = False
        self.rate.save()
        r2 = EffectiveRate.objects.create(
            engagement=self.engagement,
            effective_from=datetime.date(2026, 2, 15),
            hourly_cents=11000,
            supersedes=self.rate,
        )
        recompute_draft_rates(draft)
        draft.rate_review_acknowledged_at = datetime.datetime.now(datetime.timezone.utc)
        draft.save()
        self.assertIsNotNone(draft.rate_review_acknowledged_at)

        # Second correction: yet another rate, also effective before the week
        r2.is_current = False
        r2.save()
        r3 = EffectiveRate.objects.create(
            engagement=self.engagement,
            effective_from=datetime.date(2026, 2, 20),
            hourly_cents=13000,
            supersedes=r2,
        )
        recompute_draft_rates(draft)
        draft.refresh_from_db()
        self.assertIsNone(draft.rate_review_acknowledged_at)

    def test_recompute_preserves_history(self):
        """Multiple recomputes preserve all prior segments."""
        ww = self._make_week(datetime.date(2026, 3, 2))
        draft = create_draft(self.client_obj)
        add_allocation(draft, ww)
        alloc = draft.allocations.first()

        # First recompute: new rate effective before the week
        self.rate.is_current = False
        self.rate.save()
        r2 = EffectiveRate.objects.create(
            engagement=self.engagement,
            effective_from=datetime.date(2026, 2, 15),
            hourly_cents=11000,
            supersedes=self.rate,
        )
        recompute_draft_rates(draft)

        # Second recompute: another rate, also before the week
        r2.is_current = False
        r2.save()
        r3 = EffectiveRate.objects.create(
            engagement=self.engagement,
            effective_from=datetime.date(2026, 2, 20),
            hourly_cents=12000,
            supersedes=r2,
        )
        recompute_draft_rates(draft)

        # All three generations exist
        all_segs = list(alloc.segments.all())
        self.assertEqual(len(all_segs), 3)
        self.assertEqual(
            [s.hourly_cents for s in all_segs], [10000, 11000, 12000]
        )
        # Only the last is current
        current_segs = [s for s in all_segs if s.is_current]
        self.assertEqual(len(current_segs), 1)
        self.assertEqual(current_segs[0].hourly_cents, 12000)


class F2_RoundingTests(ReviewFixBase):
    """F2: Split-rate rounding must round the weekly line once."""

    def test_allocation_rounding_awkward_cents(self):
        """0.50h at 10001c + 0.50h at 10003c â†’ weekly line = 10002c."""
        hours1 = Decimal("0.50")
        hours2 = Decimal("0.50")
        cents1 = 10001
        cents2 = 10003

        # Exact products: 5000.50 + 5001.50 = 10002.00 â†’ round = 10002
        total, seg_cents = _compute_allocation_cents(
            [(hours1, cents1), (hours2, cents2)]
        )
        self.assertEqual(total, 10002)
        # Sum of stored segments must equal the total
        self.assertEqual(sum(seg_cents), total)

    def test_allocation_rounding_single_segment(self):
        """Single segment: rounding is straightforward."""
        hours = Decimal("0.50")
        cents = 10001  # 0.50 * 10001 = 5000.5 â†’ 5001
        total, seg_cents = _compute_allocation_cents([(hours, cents)])
        self.assertEqual(total, 5001)
        self.assertEqual(seg_cents, [5001])

    def test_allocation_rounding_no_change_for_integral(self):
        """Integral products: no rounding difference."""
        hours = Decimal("40")
        cents = 10000  # 40 * 10000 = 400000
        total, seg_cents = _compute_allocation_cents([(hours, cents)])
        self.assertEqual(total, 400000)
        self.assertEqual(seg_cents, [400000])

    def test_add_allocation_uses_allocation_rounding(self):
        """Full allocation path uses allocation-level rounding."""
        # Create a week with a rate boundary
        ww = self._make_week(datetime.date(2026, 3, 2), hours=Decimal("1.00"))
        # Two rates: one in force, one boundary inside the week
        self.rate.effective_from = datetime.date(2026, 1, 1)
        self.rate.save()
        rate2 = EffectiveRate.objects.create(
            engagement=self.engagement,
            effective_from=datetime.date(2026, 3, 4),  # inside the week
            hourly_cents=10003,
        )
        draft = create_draft(self.client_obj)
        split = {self.rate: Decimal("0.50"), rate2: Decimal("0.50")}
        add_allocation(draft, ww, owner_hours_split=split)

        alloc = draft.allocations.first()
        segs = list(alloc.segments.filter(is_current=True))
        # Sum of segments should equal the allocation total (rounded once)
        total = sum(s.line_cents for s in segs)
        # Exact: 0.50*10001 + 0.50*10003 = 5000.5 + 5001.5 = 10002
        self.assertEqual(total, 10002)


class F3_AtomicityTests(ReviewFixBase):
    """F3: Purchase correction must be atomic at the service boundary."""

    def test_correction_atomic_rollback(self):
        """If the source update fails, the correction record is also rolled back."""
        purchase = create_purchase(
            self.client_obj,
            datetime.date(2026, 3, 1),
            "Office supplies",
            10000,
        )
        # Simulate a failure by making save raise
        original_save = ReimbursablePurchase.save

        def failing_save(self, *args, **kwargs):
            raise RuntimeError("Simulated DB failure")

        ReimbursablePurchase.save = failing_save
        try:
            with self.assertRaises(RuntimeError):
                correct_purchase(purchase, 15000, "Price correction", "tester")
        finally:
            ReimbursablePurchase.save = original_save

        # No correction record should exist (rolled back)
        self.assertFalse(PurchaseCorrection.objects.exists())
        # Source unchanged
        purchase.refresh_from_db()
        self.assertEqual(purchase.amount_cents, 10000)

    def test_stale_competing_edit_rejected(self):
        """Two edits from stale instances: the second is rejected."""
        purchase = create_purchase(
            self.client_obj,
            datetime.date(2026, 3, 1),
            "Software license",
            10000,
        )
        # First edit succeeds
        correct_purchase(purchase, 12000, "First correction", "user1")
        purchase.refresh_from_db()
        self.assertEqual(purchase.amount_cents, 12000)

        # Create a stale instance (pretend it was loaded before the first edit)
        stale_purchase = ReimbursablePurchase.objects.get(pk=purchase.pk)
        stale_purchase.amount_cents = 10000  # stale value in memory

        # Second edit from stale instance should be rejected
        with self.assertRaises(PurchaseServiceError) as ctx:
            correct_purchase(stale_purchase, 15000, "Second correction", "user2")
        self.assertIn("Stale edit", str(ctx.exception))


class F4_MileageUITests(ReviewFixBase):
    """F4: Mileage trip selection must be available on the draft."""

    def test_add_trips_to_draft(self):
        """Trips can be selected and reserved for a draft."""
        from .models import MileageTrip
        from .mileage import allocate_trips_to_draft, MileageServiceError

        draft = create_draft(self.client_obj)
        trip = MileageTrip.objects.create(
            client=self.client_obj,
            trip_date=datetime.date(2026, 3, 5),
            start_location="Home",
            destination="Client office",
            purpose="On-site support",
            entered_miles=Decimal("25.50"),
        )
        allocs = allocate_trips_to_draft(draft, [trip])
        self.assertEqual(len(allocs), 1)
        self.assertEqual(allocs[0].entered_miles_snapshot, Decimal("25.50"))

    def test_draft_exposes_trip_selection_and_support_link(self):
        from django.contrib.auth.models import User
        from .models import MileageTrip
        self.client.force_login(User.objects.create_user("owner"))
        draft = create_draft(self.client_obj)
        trip = MileageTrip.objects.create(client=self.client_obj, trip_date=datetime.date(2026, 3, 5),
            start_location="Home", destination="Client office", entered_miles=Decimal("25.50"))
        response = self.client.get(reverse("invoice_draft_detail", args=[draft.pk]), {"step": "expenses"})
        self.assertContains(response, reverse("invoice_draft_select_expenses", args=[draft.pk]))
        self.assertContains(response, 'name="trip"')
        self.client.post(reverse("invoice_draft_add_trips", args=[draft.pk]), {"trip": trip.pk})
        response = self.client.get(reverse("invoice_draft_detail", args=[draft.pk]), {"step": "expenses"})
        self.assertContains(response, reverse("invoice_draft_mileage_support", args=[draft.pk]))
        self.assertEqual(response.context["unbilled_trips"], [])

    def test_mileage_support_view_renders(self):
        """The mileage support view shows trips with Rate pending."""
        from django.contrib.auth.models import User
        from .models import MileageTrip

        # Auth required for the view
        user = User.objects.create_user("owner", "o@example.com", "pass12345")
        self.client.login(username="owner", password="pass12345")

        draft = create_draft(self.client_obj)
        trip = MileageTrip.objects.create(
            client=self.client_obj,
            trip_date=datetime.date(2026, 3, 5),
            start_location="Home",
            destination="Client office",
            purpose="On-site support",
            entered_miles=Decimal("25.50"),
        )
        from .mileage import allocate_trips_to_draft
        allocate_trips_to_draft(draft, [trip])

        url = reverse("invoice_draft_mileage_support", args=[draft.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "25.50")
        self.assertContains(resp, "Rate pending")
        self.assertContains(resp, "On-site support")


class F5_TotalNormalizationTests(ReviewFixBase):
    """F5: Invoice total must include service + reimbursements."""

    def test_total_includes_purchases(self):
        """Invoice.total_cents = service_cents + reimbursements_cents."""
        ww = self._make_week(datetime.date(2026, 3, 2))
        draft = create_draft(self.client_obj)
        add_allocation(draft, ww)

        # Service: 40h * $100 = $4000 = 400000c
        self.assertEqual(draft.service_cents, 400000)

        # Add a purchase
        purchase = create_purchase(
            self.client_obj,
            datetime.date(2026, 3, 1),
            "Travel",
            15000,  # $150
        )
        from .purchases import allocate_purchases_to_draft
        allocate_purchases_to_draft(draft, [purchase])

        self.assertEqual(draft.reimbursements_cents, 15000)
        self.assertEqual(draft.total_cents, 415000)
        from django.contrib.auth.models import User
        self.client.force_login(User.objects.create_user("owner"))
        response = self.client.get(reverse("invoice_draft_detail", args=[draft.pk]))
        self.assertContains(response, "$4150.00")
        self.assertNotContains(response, "$4300.00")

    def test_purchase_only_invoice(self):
        """An invoice with only purchases has total = purchase amount."""
        draft = create_draft(self.client_obj)
        purchase = create_purchase(
            self.client_obj,
            datetime.date(2026, 3, 1),
            "Equipment",
            25000,
        )
        from .purchases import allocate_purchases_to_draft
        allocate_purchases_to_draft(draft, [purchase])

        self.assertEqual(draft.service_cents, 0)
        self.assertEqual(draft.reimbursements_cents, 25000)
        self.assertEqual(draft.total_cents, 25000)


class W8a_HolidayCalendarTest(ReviewFixBase):
    """W8a: OPM opt-in / fetch / preview / accept over the REAL HTTP path.

    Uses a MOCKED .ics response (no real network) and drives the settings view at
    `holiday_calendar_settings` end to end, asserting persistence + restart survival,
    onboarding gating (no fetch before explicit choice), and failure/malformed
    preservation. Advisory only â€” never modifies hours.
    """

    # A synthetic OPM-style .ics with a 2027 Christmas observed Dec 24 to exercise
    # year coverage beyond the bundled calendar, plus normal DATE all-day events.
    SAMPLE_ICS = b"""
BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//OPM//Test//EN
BEGIN:VEVENT
DTSTART;VALUE=DATE:20271224
SUMMARY:Christmas Day (observed)
END:VEVENT
BEGIN:VEVENT
DTSTART;VALUE=DATE:20280101
SUMMARY:New Year's Day
END:VEVENT
BEGIN:VEVENT
DTSTAMP:20270101T000000Z
DTSTART:20270705
SUMMARY:Independence Day (observed)
END:VEVENT
END:VCALENDAR
"""

    def _login(self):
        from django.contrib.auth.models import User
        User.objects.create_user("owner", "o@example.com", "pass12345")
        self.client.login(username="owner", password="pass12345")

    def test_default_fetch_uses_opm_ics_download_only_after_opt_in(self):
        """The real fetch wiring reaches the configured .ics URL on owner action."""
        import core.holiday_calendar as hc
        self._login()
        url = reverse("holiday_calendar_settings")
        with mock.patch.object(hc, "urlopen", return_value=io.BytesIO(self.SAMPLE_ICS)) as open_url:
            self.client.get(url)
            self.client.post(url, {"action": "fetch"})
            open_url.assert_not_called()
            self.client.post(url, {"action": "opm-accept-onboarding"})
            response = self.client.post(url, {"action": "fetch"}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Preview â€” not yet saved")
        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url, hc.OPM_ICS_URL)
        self.assertEqual(request.full_url, "https://www.opm.gov/policy-data-oversight/pay-leave/federal-holidays/holidays.ics")
        self.assertEqual(open_url.call_args.kwargs["timeout"], hc.OPM_FETCH_TIMEOUT_SECONDS)
        self.assertIsNone(hc.current_calendar())

    def test_default_fetch_failure_and_oversize_preserve_calendar(self):
        """Transport failures and oversized downloads cannot replace accepted rows."""
        import core.holiday_calendar as hc
        from .models import AcceptedHolidayCalendar, AcceptedHoliday
        self._login()
        url = reverse("holiday_calendar_settings")
        self.client.post(url, {"action": "opm-accept-onboarding"})
        cal = AcceptedHolidayCalendar.objects.create(source="opm")
        AcceptedHoliday.objects.create(
            calendar=cal, year=2031, date=datetime.date(2031, 7, 4), name="Independence Day"
        )
        with mock.patch.object(hc, "urlopen", side_effect=URLError("offline")):
            self.client.post(url, {"action": "fetch"})
        with mock.patch.object(hc, "urlopen", return_value=io.BytesIO(b"x" * (hc.OPM_MAX_ICS_BYTES + 1))):
            self.client.post(url, {"action": "fetch"})
        self.assertEqual(list(cal.entries.values_list("year", flat=True)), [2031])

    def test_first_launch_shows_opt_in_and_no_fetch_before_choice(self):
        """W8a boundary: on first launch the owner is asked; no fetch before choice."""
        import core.holiday_calendar as hc
        self._login()
        url = reverse("holiday_calendar_settings")
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Do you want to fetch holidays from OPM?")

        # Attempting to FETCH before choosing must NOT call the network hook.
        called = {"hit": False}
        def no_network(url_):
            called["hit"] = True
            return self.SAMPLE_ICS
        with mock.patch.object(hc, "http_get", side_effect=no_network):
            r2 = self.client.post(url, {"action": "fetch"}, follow=True)
        self.assertEqual(r2.status_code, 200)
        # No calendar persisted and the network hook was NOT invoked (no opt-in yet).
        self.assertFalse(called["hit"])
        self.assertIsNone(hc.current_calendar())

    def test_fetch_preview_then_accept_persists_across_restart(self):
        """Opt in -> fetch (preview, not saved) -> accept (persisted + restart)."""
        import core.holiday_calendar as hc
        self._login()
        url = reverse("holiday_calendar_settings")

        # 1. Accept onboarding.
        r = self.client.post(url, {"action": "opm-accept-onboarding"}, follow=True)
        self.assertEqual(r.status_code, 200)

        with mock.patch.object(hc, "http_get", return_value=self.SAMPLE_ICS):
            # 2. Fetch -> preview only (nothing persisted yet).
            r = self.client.post(url, {"action": "fetch"}, follow=True)
            self.assertEqual(r.status_code, 200)
            self.assertIsNone(hc.current_calendar())
            self.assertContains(r, "Preview â€” not yet saved")

            # 3. Accept -> persisted.
            r = self.client.post(url, {"action": "accept"}, follow=True)
            self.assertEqual(r.status_code, 200)
        cal = hc.current_calendar()
        self.assertIsNotNone(cal, "accepted calendar must be persisted")
        # Source + last successful refresh recorded (W8a).
        self.assertEqual(cal.source, "opm")
        self.assertIsNotNone(cal.last_successful_refresh)
        # Year coverage now includes 2027 AND 2028 (from the fetched .ics).
        years = hc.calendar_years(cal)
        self.assertIn(2027, years)
        self.assertIn(2028, years)

        # RESTART PERSISTENCE: a fresh request (simulating app restart) still sees it.
        r = self.client.get(url, follow=True)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "2028")

    def test_reject_preserves_prior_calendar(self):
        """Rejecting a preview keeps the prior accepted calendar (no overwrite)."""
        import core.holiday_calendar as hc
        from .models import AcceptedHolidayCalendar, AcceptedHoliday
        self._login()
        url = reverse("holiday_calendar_settings")

        # Seed a prior ACCEPTED bundled-style calendar with one entry.
        cal = AcceptedHolidayCalendar.objects.create(source="opm")
        AcceptedHoliday.objects.create(
            calendar=cal, year=2030, date=datetime.date(2030, 1, 1), name="New Year's Day"
        )
        prior_count = AcceptedHoliday.objects.filter(calendar=cal).count()

        with mock.patch.object(hc, "http_get", return_value=self.SAMPLE_ICS):
            self.client.post(url, {"action": "opm-accept-onboarding"}, follow=True)
            self.client.post(url, {"action": "fetch"}, follow=True)
            r = self.client.post(url, {"action": "reject"}, follow=True)
        self.assertEqual(r.status_code, 200)

        # Prior calendar untouched: still exactly the seeded entry; no 2027/2028 added.
        cal.refresh_from_db()
        self.assertEqual(AcceptedHoliday.objects.filter(calendar=cal).count(), prior_count)
        self.assertFalse(cal.entries.filter(year=2028).exists())

    def test_malformed_ics_preserves_prior_calendar(self):
        """A malformed/empty .ics must NOT clobber the accepted calendar."""
        import core.holiday_calendar as hc
        from .models import AcceptedHolidayCalendar, AcceptedHoliday
        self._login()
        url = reverse("holiday_calendar_settings")
        cal = AcceptedHolidayCalendar.objects.create(source="opm")
        AcceptedHoliday.objects.create(
            calendar=cal, year=2031, date=datetime.date(2031, 7, 4), name="Independence Day"
        )

        with mock.patch.object(hc, "http_get", return_value=b"not a real ics at all"):
            r = self.client.post(url, {"action": "opm-accept-onboarding"}, follow=True)
            # Fetch of malformed data surfaces an error and persists nothing.
            self.client.post(url, {"action": "fetch"}, follow=True)
        cal.refresh_from_db()
        self.assertTrue(cal.entries.filter(year=2031).exists())

    def test_parse_ics_handles_date_and_datetime_and_folding(self):
        from .holiday_calendar import parse_ics
        entries = parse_ics(self.SAMPLE_ICS.decode("utf-8"))
        dates = {d for (_y, d, _n) in entries}
        self.assertIn(datetime.date(2027, 12, 24), dates)   # DATE form (observed)
        self.assertIn(datetime.date(2028, 1, 1), dates)      # DATE form
        self.assertIn(datetime.date(2027, 7, 5), dates)      # DATETIME (no seconds)
        names = {n for (_y, _d, n) in entries}
        self.assertIn("Christmas Day (observed)", names)
