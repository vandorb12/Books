from datetime import date

from django.template.loader import render_to_string
from django.test import TestCase
from django.urls import reverse

from .finalize import finalize_invoice, get_pdf_bytes
from .invoice_documents import build_snapshot, render_context
from .invoices import create_draft, add_allocation
from .mileage import allocate_trips_to_draft, create_trip, MileageServiceError
from .tests_m2_005 import _make_base, _make_owner, _make_confirmed_week


class MileagePricingTests(TestCase):
    def setUp(self):
        _, self.customer, _, self.eng, _ = _make_base()
        self.client.force_login(_make_owner())
        self.draft = create_draft(self.customer)
        self.url = reverse("mileage_rates", args=[self.eng.pk])
        self.client.post(self.url, {"effective": "2026-05-01", "schedule": "irs"})
        self.assertEqual(self.eng.mileage_rates.count(), 1)

    def trip(self, when, miles="1.00"):
        return create_trip(self.customer, date.fromisoformat(when), "Office", "Site", miles, self.eng)

    def test_mixed_invoice_and_pdf(self):
        a, b = self.trip("2026-06-30"), self.trip("2026-07-01", "12.50")
        c = self.trip("2026-05-01")
        spare = self.trip("2026-05-02")
        add_allocation(self.draft, _make_confirmed_week(self.eng, date(2026, 5, 4)))
        args = [self.draft.pk]
        page = self.client.get(reverse("invoice_draft_detail", args=args) + "?step=expenses")
        self.assertContains(page, f'value="{a.pk}:0.725"')
        self.client.post(reverse("invoice_draft_select_expenses", args=args),
                         {"bill_trip": [f"{a.pk}:0.725", f"{b.pk}:0.760", f"{c.pk}:0.725"]})
        self.assertFalse(spare.allocations.exists())
        self.assertEqual(self.draft.total_cents, 401095)
        review = self.client.get(reverse("invoice_finalize_review", args=args))
        self.assertContains(review, "$10.95")
        issued = finalize_invoice(self.draft, date(2027, 1, 31))
        self.assertEqual(issued.frozen_total_cents, 401095)
        from io import BytesIO
        from pypdf import PdfReader
        pdf, _, _ = get_pdf_bytes(issued)
        text = " ".join(page.extract_text() for page in PdfReader(BytesIO(pdf)).pages)
        self.assertIn("0.725", text)
        self.assertIn("0.760", text)
        self.assertIn("10.95", text)
        html = render_to_string("core/invoice_pdf.html", render_context(issued.document_snapshot))
        self.assertIn("2.00 mi × $0.725/mi", html)
        self.assertIn("12.50 mi × $0.760/mi", html)
        self.assertIn("$10.95", html)
        from .payments import _validate_target, PaymentServiceError
        from .models import ClientPayment
        with self.assertRaisesMessage(PaymentServiceError, "Client Mileage Income"):
            _validate_target(ClientPayment(client=self.customer), issued)
        from .invoice_revisions import recalculate
        snap = issued.document_snapshot
        next(t for t in snap["trips"] if t["trip_id"] == a.pk)["miles"] = "2.00"
        recalculate(snap)
        self.assertEqual(snap["total_cents"], 401168)
        issued.refresh_from_db()
        self.assertEqual(issued.document_snapshot["total_cents"], 401095)

    def test_dated_custom_and_frozen_price(self):
        trip = self.trip("2026-06-30")
        allocate_trips_to_draft(self.draft, [trip], bill={trip.pk: "0.725"})
        self.client.post(self.url, {"effective": "2026-07-01", "schedule": "custom",
                                    "dollars_per_mile": "0.8125"})
        self.assertEqual(self.trip("2026-07-01").billing_quote["rate"], "0.8125")
        self.assertEqual(self.trip("2026-06-29").billing_quote["rate"], "0.725")
        self.assertEqual(build_snapshot(self.draft)["mileage_cents"], 73)
        with self.assertRaises(MileageServiceError):
            allocate_trips_to_draft(self.draft, [trip], bill={trip.pk: "0.725"})

    def test_mileage_only_and_existing_support(self):
        a = self.trip("2026-06-30", "0.10")
        b = self.trip("2026-07-01", "10.00")
        allocate_trips_to_draft(self.draft, [a], bill={a.pk: "0.725"})
        allocate_trips_to_draft(self.draft, [b])
        issued = finalize_invoice(self.draft, date(2027, 1, 31))
        self.assertEqual(issued.frozen_total_cents, 7)
        response = self.client.get(reverse("invoice_draft_mileage_support", args=[issued.pk]))
        self.assertContains(response, "$0.07250")
        self.assertContains(response, "Support only")

    def test_missing_and_stale_rate_fail_atomically(self):
        a = self.trip("2026-05-03")
        for when in ("2026-04-30", "2027-01-01", "2026-07-01"):
            b = self.trip(when)
            with self.assertRaises(MileageServiceError):
                allocate_trips_to_draft(self.draft, [a, b], bill={a.pk: "0.725", b.pk: "0.725"})
            self.assertFalse(a.allocations.exists())
        allocate_trips_to_draft(self.draft, [a])
        self.assertEqual(self.draft.total_cents, 0)
