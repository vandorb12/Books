import datetime as dt
import tempfile
from pathlib import Path
from decimal import Decimal

from django.test import TestCase, override_settings
from .tests_m2_006 import _make_base, _make_confirmed_week
from .models import ReimbursablePurchase, PurchaseAllocation, MileageTrip, MileageTripAllocation
from .invoices import create_draft, add_allocation, abandon_draft
from .finalize import finalize_invoice, mark_submitted, FinalizeServiceError
from .corrections import record_retraction, create_replacement


class CorrectionChainTest(TestCase):
    def test_all_source_links_survive_replacement_and_abandonment(self):
        with tempfile.TemporaryDirectory() as temp, override_settings(DATA_DIR=Path(temp)):
            _, client, _, engagement, _ = _make_base()
            original = create_draft(client)
            week = _make_confirmed_week(engagement, dt.date(2026, 3, 2))
            work_link = add_allocation(original, week)
            purchase = ReimbursablePurchase.objects.create(client=client,
                purchase_date=dt.date(2026, 3, 2), description="Synthetic cable", amount_cents=1234)
            purchase_link = PurchaseAllocation.objects.create(invoice=original, purchase=purchase,
                amount_cents_snapshot=1234)
            trip = MileageTrip.objects.create(client=client, trip_date=dt.date(2026, 3, 2),
                start_location="A", destination="B", entered_miles=Decimal("12.34"))
            trip_link = MileageTripAllocation.objects.create(invoice=original, trip=trip,
                entered_miles_snapshot=trip.entered_miles)
            finalize_invoice(original, dt.date(2026, 4, 1))
            mark_submitted(original)
            record_retraction(original, dt.datetime.now(dt.timezone.utc), "synthetic evidence")
            replacement = create_replacement(original, dt.date(2026, 4, 1))
            for link in (work_link, purchase_link, trip_link):
                link.refresh_from_db()
                self.assertEqual(link.invoice_id, original.pk)
                self.assertFalse(link.is_active)
            self.assertEqual(replacement.purchase_allocations.get().amount_cents_snapshot, 1234)
            self.assertEqual(replacement.mileage_allocations.get().entered_miles_snapshot, Decimal("12.34"))
            abandon_draft(replacement)
            replacement.refresh_from_db()
            self.assertIsNotNone(replacement.abandoned_at)
            self.assertTrue(replacement.allocations.get().is_active)
            with self.assertRaises(FinalizeServiceError):
                finalize_invoice(replacement, dt.date(2026, 4, 1))
