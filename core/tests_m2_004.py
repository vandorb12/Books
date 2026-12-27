"""M2-004 mileage trip acceptance tests (synthetic data only).

Covers M2_004_TICKET.md M1–M5 (independent part):
  M1  trip capture with exact Decimal miles, no rate inferred
  M2  odometer consistency shown for review, not substituted
  M3  reservation: abandon releases, concurrent fails, client isolation
  M4  purchases never appear in mileage list
  M5  rate pending: no billable amount, explicit blocked subfeature

No rate, no amount, no tax. OPEN-MILE-001 blocks rate-dependent billing.
"""

import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from .models import (
    Business,
    Client,
    Invoice,
    INVOICE_STATUS_DRAFT,
    MileageTrip,
    MileageTripAllocation,
    ReimbursablePurchase,
)
from .mileage import (
    MileageServiceError,
    allocate_trips_to_draft,
    create_trip,
    get_unbilled_trips,
    release_trips,
)
from .invoices import create_draft

User = get_user_model()
OWNER_PASSWORD = "test-password-12345"
TODAY = datetime.date(2026, 9, 25)


def _make_owner():
    return User.objects.create_user(username="owner", password=OWNER_PASSWORD)


class M1TripCaptureTest(TestCase):
    """M1: Enter a trip; all inputs persist; no rate or amount inferred."""

    def setUp(self):
        self.business = Business.objects.create(name="Test IT", default_payment_term="net_15")
        self.client_obj = Client.objects.create(name="Acme Test")
        _make_owner()

    def test_capture_and_reload(self):
        trip = create_trip(
            client=self.client_obj,
            trip_date=TODAY,
            start_location="Office",
            destination="Client site",
            entered_miles="12.50",
            purpose="Site visit",
        )
        trip.refresh_from_db()
        self.assertEqual(trip.entered_miles, Decimal("12.50"))
        self.assertEqual(trip.start_location, "Office")
        self.assertEqual(trip.destination, "Client site")
        self.assertEqual(trip.purpose, "Site visit")
        # No rate or amount field exists on the model
        self.assertFalse(hasattr(trip, "rate_cents"))
        self.assertFalse(hasattr(trip, "amount_cents"))

    def test_rejects_negative_miles(self):
        with self.assertRaises(MileageServiceError):
            create_trip(
                client=self.client_obj,
                trip_date=TODAY,
                start_location="A",
                destination="B",
                entered_miles="-5.00",
            )

    def test_rejects_missing_locations(self):
        with self.assertRaises(MileageServiceError):
            create_trip(
                client=self.client_obj,
                trip_date=TODAY,
                start_location="",
                destination="B",
                entered_miles="10.00",
            )


class M2OdometerTest(TestCase):
    """M2: Odometer shown for review, not silently substituted."""

    def setUp(self):
        self.business = Business.objects.create(name="Test IT", default_payment_term="net_15")
        self.client_obj = Client.objects.create(name="Acme Test")
        _make_owner()

    def test_odometer_mismatch_shown_not_substituted(self):
        trip = create_trip(
            client=self.client_obj,
            trip_date=TODAY,
            start_location="Office",
            destination="Client",
            entered_miles="12.50",
            odometer_start=Decimal("10000.0"),
            odometer_end=Decimal("10025.0"),  # diff = 25.0, not 12.50
        )
        # Entered miles are preserved
        self.assertEqual(trip.entered_miles, Decimal("12.50"))
        # Odometer difference is computed for review
        self.assertEqual(trip.odometer_difference, Decimal("25.0"))
        # The mismatch is detectable but not auto-corrected

    def test_odometer_consistent(self):
        trip = create_trip(
            client=self.client_obj,
            trip_date=TODAY,
            start_location="A",
            destination="B",
            entered_miles="10.00",
            odometer_start=Decimal("5000.0"),
            odometer_end=Decimal("5010.0"),  # diff = 10.0, matches
        )
        self.assertEqual(trip.odometer_difference, Decimal("10.0"))
        self.assertEqual(trip.entered_miles, Decimal("10.00"))


class M3ReservationTest(TestCase):
    """M3: Abandon releases, concurrent fails, client isolation."""

    def setUp(self):
        self.business = Business.objects.create(name="Test IT", default_payment_term="net_15")
        self.client_a = Client.objects.create(name="Client A")
        self.client_b = Client.objects.create(name="Client B")
        _make_owner()
        self.trip_a = create_trip(
            client=self.client_a, trip_date=TODAY,
            start_location="A1", destination="A2", entered_miles="10.00",
        )
        self.trip_b = create_trip(
            client=self.client_b, trip_date=TODAY,
            start_location="B1", destination="B2", entered_miles="20.00",
        )

    def test_abandon_releases(self):
        draft = create_draft(self.client_a)
        allocate_trips_to_draft(draft, [self.trip_a])
        self.assertEqual(self.trip_a.billing_status, "draft")
        # Abandon
        from .invoices import abandon_draft
        abandon_draft(draft)
        self.trip_a.refresh_from_db()
        self.assertEqual(self.trip_a.billing_status, "unbilled")
        self.assertIn(self.trip_a, get_unbilled_trips(self.client_a))

    def test_concurrent_reservation_fails(self):
        draft1 = create_draft(self.client_a)
        draft2 = create_draft(self.client_a)
        allocate_trips_to_draft(draft1, [self.trip_a])
        with self.assertRaises(MileageServiceError):
            allocate_trips_to_draft(draft2, [self.trip_a])

    def test_client_isolation(self):
        """A Client A trip cannot be selected on Client B's invoice."""
        draft_b = create_draft(self.client_b)
        with self.assertRaises(MileageServiceError):
            allocate_trips_to_draft(draft_b, [self.trip_a])


class M4SeparationTest(TestCase):
    """M4: Purchases never appear in mileage source list."""

    def setUp(self):
        self.business = Business.objects.create(name="Test IT", default_payment_term="net_15")
        self.client_obj = Client.objects.create(name="Acme Test")
        _make_owner()
        self.trip = create_trip(
            client=self.client_obj, trip_date=TODAY,
            start_location="A", destination="B", entered_miles="5.00",
        )
        self.purchase = ReimbursablePurchase.objects.create(
            client=self.client_obj, purchase_date=TODAY,
            description="Rental car", amount_cents=7500,
        )

    def test_purchase_not_in_mileage_list(self):
        unbilled = get_unbilled_trips(self.client_obj)
        self.assertIn(self.trip, unbilled)
        self.assertNotIn(self.purchase, unbilled)
        # They are different model types
        self.assertIsInstance(unbilled[0], MileageTrip)


class M5RatePendingTest(TestCase):
    """M5: Until rate policy is supplied, Rate pending, no billable amount."""

    def setUp(self):
        self.business = Business.objects.create(name="Test IT", default_payment_term="net_15")
        self.client_obj = Client.objects.create(name="Acme Test")
        _make_owner()
        self.trip = create_trip(
            client=self.client_obj, trip_date=TODAY,
            start_location="A", destination="B", entered_miles="12.50",
        )

    def test_no_amount_computed(self):
        """No rate or amount field exists on MileageTrip."""
        self.assertFalse(hasattr(self.trip, "rate_cents"))
        self.assertFalse(hasattr(self.trip, "amount_cents"))
        self.assertFalse(hasattr(self.trip, "hourly_cents"))

    def test_view_shows_rate_pending(self):
        """The list view shows Rate pending."""
        from django.test import Client as DjangoClient
        browser = DjangoClient()
        browser.login(username="owner", password=OWNER_PASSWORD)
        resp = browser.get("/mileage/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Rate pending")
        self.assertNotContains(resp, "$0.00")
