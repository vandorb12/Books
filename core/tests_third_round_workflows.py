"""Third-round follow-up workflow tests (Agent 9 handoff continuation).

These narrow tests cover user-visible invariants that the committed probe set
and Agent-9's slice tests do not yet pin down:

- R4: every stored PDF version is downloadable, and each download's bytes
  match its version record's SHA-256 (probe pins v1 only); the default
  download serves the current version; the detail page links each row.
- R7: the payment guard blocks direct service calls on ALL mutation entry
  points (probe pins create_replacement only).
- R2/F3: the retraction line on the invoice detail screen displays the
  entered wall-clock time in America/Los_Angeles (including across DST).
- R2: a repeated HTTP POST of the replacement form keeps exactly one linked
  successor and degrades to an error, never a second replacement.

All data is synthetic; PDFs are written under temporary DATA_DIR overrides.
"""
import datetime as dt
import hashlib
import tempfile
from decimal import Decimal
from pathlib import Path
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse

from core.tests_m2_006 import _make_base, _make_confirmed_week, _make_owner
from core.models import InvoicePDF, PurchaseAllocation, MileageTripAllocation
from core.invoices import (
    create_draft, add_allocation, abandon_draft, InvoiceServiceError)
from core.finalize import finalize_invoice, mark_submitted
from core.tests_clock import start_pinned_book_clock
from core.corrections import (apply_work_correction, correct_finalized_invoice,
    record_retraction, create_replacement, void_invoice,
    resume_abandoned_replacement, CorrectionServiceError)


def _payload(response):
    if hasattr(response, "streaming_content"):
        return b"".join(response.streaming_content)
    return response.content


class ThirdRoundWorkflowTest(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="m2-third-round-workflow-")
        self.addCleanup(self.tmp.cleanup)
        settings = override_settings(DATA_DIR=Path(self.tmp.name))
        settings.enable()
        self.addCleanup(settings.disable)
        self.business, self.customer, _, self.engagement, self.rate = _make_base()
        self.owner = _make_owner()
        self.client.force_login(self.owner)
        self.week = _make_confirmed_week(self.engagement, dt.date(2026, 3, 2))
        start_pinned_book_clock(self)

    def issued(self):
        invoice = create_draft(self.customer)
        add_allocation(invoice, self.week)
        return finalize_invoice(invoice, dt.date(2026, 10, 15))

    # -- R4: per-version download bytes and navigation -------------------------

    def test_every_version_downloadable_bytes_match_records_and_nav_links_each(self):
        invoice = self.issued()
        apply_work_correction(invoice, Decimal("38"), "synthetic correction")
        rows = {pdf.version: pdf for pdf in InvoicePDF.objects.filter(invoice=invoice)}
        self.assertEqual(set(rows), {1, 2})

        detail = self.client.get(reverse("invoice_detail", args=[invoice.pk]))
        for version in (1, 2):
            self.assertContains(detail, f"?version={version}")

        download_url = reverse("invoice_pdf_download", args=[invoice.pk])
        for version in (1, 2):
            stored = Path(rows[version].storage_path).read_bytes()
            response = self.client.get(download_url, {"version": version})
            payload = _payload(response)
            self.assertEqual(hashlib.sha256(payload).hexdigest(), rows[version].sha256_hex)
            self.assertEqual(payload, stored)
            self.assertTrue(payload.startswith(b"%PDF"))

        current = InvoicePDF.objects.get(invoice=invoice, is_current=True)
        response = self.client.get(download_url)
        self.assertEqual(hashlib.sha256(_payload(response)).hexdigest(), current.sha256_hex)
        self.assertNotEqual(current.version, 1)

    # -- R2/F3: retraction line displays local time on invoice detail ----------

    def test_retraction_line_displays_entered_local_time_on_invoice_detail(self):
        winter = self.issued()
        mark_submitted(winter)
        self.client.post(
            reverse("invoice_create_replacement", args=[winter.pk]),
            {"retraction_date": "2026-11-02T09:30", "reference": "synthetic"})  # PST

        week_b = _make_confirmed_week(self.engagement, dt.date(2026, 3, 9))
        summer = create_draft(self.customer)
        add_allocation(summer, week_b)
        finalize_invoice(summer, dt.date(2026, 10, 15))
        mark_submitted(summer)
        self.client.post(
            reverse("invoice_create_replacement", args=[summer.pk]),
            {"retraction_date": "2026-06-02T09:30", "reference": "synthetic"})  # PDT

        winter_page = self.client.get(reverse("invoice_detail", args=[winter.pk]))
        summer_page = self.client.get(reverse("invoice_detail", args=[summer.pk]))
        self.assertContains(winter_page, "Nov. 2, 2026, 9:30 a.m.")
        self.assertContains(summer_page, "June 2, 2026, 9:30 a.m.")

    # -- R7: guard on every mutation entry point -------------------------------

    def test_payment_guard_blocks_all_direct_mutation_entry_points(self):
        import core.models as models
        from core.corrections import check_payment_guard

        invoice = self.issued()
        with mock.patch.object(models, "PaymentApplication", create=True) as payment_model:
            payment_model.objects.filter.return_value.exists.return_value = True
            self.assertTrue(check_payment_guard(invoice))

            with self.assertRaises(CorrectionServiceError):
                correct_finalized_invoice(invoice)
            self.assertEqual(InvoicePDF.objects.filter(invoice=invoice).count(), 1)

            with self.assertRaises(CorrectionServiceError):
                void_invoice(invoice, "synthetic void attempt")
            invoice.refresh_from_db()
            self.assertEqual(invoice.status, "finalized")

            mark_submitted(invoice)
            record_retraction(invoice, dt.datetime(2026, 10, 20, 14, 30, tzinfo=dt.timezone.utc), "synthetic")
            with self.assertRaises(CorrectionServiceError):
                create_replacement(invoice, dt.date(2026, 10, 15))
            invoice.refresh_from_db()
            self.assertIsNone(invoice.superseded_by_id)

    # -- R2: repeated replacement POST keeps a single successor -----------------

    def test_second_replacement_post_keeps_single_successor(self):
        from core.models import Invoice
        invoice = self.issued()
        mark_submitted(invoice)
        url = reverse("invoice_create_replacement", args=[invoice.pk])
        first = self.client.post(url, {
            "retraction_date": "2026-10-20T14:30", "reference": "Bill.com-77"})
        self.assertEqual(first.status_code, 302)
        replacement = Invoice.objects.get(replacement_for=invoice)

        # Snapshot the retraction evidence; a rejected retry must not change it.
        invoice.refresh_from_db()
        before_retracted_at = invoice.retracted_at
        before_reference = invoice.retraction_reference
        before_reason = invoice.correction_reason

        second = self.client.post(url, {
            "retraction_date": "2026-10-20T14:35", "reference": "Bill.com-77 retry"}, follow=True)
        self.assertEqual(second.status_code, 200)
        self.assertContains(second, "already has a linked replacement")

        invoice.refresh_from_db()
        self.assertEqual(invoice.retracted_at, before_retracted_at)
        self.assertEqual(invoice.retraction_reference, before_reference)
        self.assertEqual(invoice.correction_reason, before_reason)
        self.assertEqual(invoice.superseded_by_id, replacement.pk)
        self.assertEqual(Invoice.objects.filter(replacement_for=invoice).count(), 1)
        self.assertEqual(invoice.allocations.count(), 1)
        self.assertFalse(invoice.allocations.first().is_active)

    # -- R2/R7: retraction evidence is durable once recorded -------------------

    def test_retraction_evidence_is_durable_once_recorded(self):
        invoice = self.issued()
        mark_submitted(invoice)
        record_retraction(
            invoice, dt.datetime(2026, 10, 20, 14, 30, tzinfo=dt.timezone.utc), "Bill.com-77")
        before_reason = invoice.correction_reason
        with self.assertRaises(CorrectionServiceError):
            record_retraction(
                invoice, dt.datetime(2026, 10, 21, 9, 0, tzinfo=dt.timezone.utc), "Bill.com-88 different")
        invoice.refresh_from_db()
        self.assertEqual(invoice.retracted_at, dt.datetime(2026, 10, 20, 14, 30, tzinfo=dt.timezone.utc))
        self.assertEqual(invoice.retraction_reference, "Bill.com-77")
        self.assertEqual(invoice.correction_reason, before_reason)

    # -- R2: explicit resume before any mutation of an abandoned replacement ---

    def _abandoned_replacement(self):
        invoice = self.issued()
        mark_submitted(invoice)
        record_retraction(invoice, dt.datetime(2026, 10, 20, 14, 30, tzinfo=dt.timezone.utc), "Bill.com-77")
        replacement = create_replacement(invoice, dt.date(2026, 10, 15))
        abandon_draft(replacement)
        self.assertIsNotNone(replacement.abandoned_at)
        return invoice, replacement

    def test_abandoned_replacement_blocks_source_mutations_until_resumed(self):
        from core.models import ReimbursablePurchase, MileageTrip
        from core.purchases import allocate_purchases_to_draft, PurchaseServiceError
        from core.mileage import allocate_trips_to_draft, MileageServiceError
        invoice, replacement = self._abandoned_replacement()

        purchase = ReimbursablePurchase.objects.create(
            client=self.customer, purchase_date=dt.date(2026, 10, 1),
            description="Synthetic supplies", amount_cents=999)
        trip = MileageTrip.objects.create(
            client=self.customer, engagement=self.engagement,
            trip_date=dt.date(2026, 10, 2), start_location="A", destination="B",
            purpose="synthetic", entered_miles=Decimal("5.00"))
        week = _make_confirmed_week(self.engagement, dt.date(2026, 3, 9))

        with self.assertRaises(PurchaseServiceError):
            allocate_purchases_to_draft(replacement, [purchase])
        with self.assertRaises(MileageServiceError):
            allocate_trips_to_draft(replacement, [trip])
        with self.assertRaises(InvoiceServiceError) as ctx:
            add_allocation(replacement, week)
        self.assertIn("Resume", str(ctx.exception))

        # Nothing was reserved against the abandoned draft.
        self.assertEqual(replacement.purchase_allocations.count(), 0)
        self.assertEqual(replacement.mileage_allocations.count(), 0)
        self.assertFalse(PurchaseAllocation.objects.filter(purchase=purchase).exists())
        self.assertFalse(MileageTripAllocation.objects.filter(trip=trip).exists())
        self.assertEqual(week.allocations.count(), 0)

        # Resume is explicit and only valid on the abandoned replacement itself.
        with self.assertRaises(CorrectionServiceError):
            resume_abandoned_replacement(invoice)  # submitted original, not a draft
        resume_abandoned_replacement(replacement)
        replacement.refresh_from_db()
        self.assertIsNone(replacement.abandoned_at)
        with self.assertRaises(CorrectionServiceError):
            resume_abandoned_replacement(replacement)  # already resumed

        # After explicit resume the same mutations succeed.
        allocate_purchases_to_draft(replacement, [purchase])
        allocate_trips_to_draft(replacement, [trip])
        add_allocation(replacement, week)
        replacement.refresh_from_db()
        self.assertEqual(replacement.purchase_allocations.count(), 1)
        self.assertEqual(replacement.mileage_allocations.count(), 1)
        self.assertEqual(week.allocations.count(), 1)

    def test_abandoned_replacement_http_mutations_require_explicit_resume(self):
        from core.models import ReimbursablePurchase, MileageTrip
        invoice, replacement = self._abandoned_replacement()
        purchase = ReimbursablePurchase.objects.create(
            client=self.customer, purchase_date=dt.date(2026, 10, 1),
            description="Synthetic supplies", amount_cents=999)
        trip = MileageTrip.objects.create(
            client=self.customer, engagement=self.engagement,
            trip_date=dt.date(2026, 10, 2), start_location="A", destination="B",
            purpose="synthetic", entered_miles=Decimal("5.00"))

        add_url = reverse("invoice_draft_add_purchase", args=[replacement.pk])
        response = self.client.post(add_url, {"purchase": [str(purchase.pk)]}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Resume it before")
        replacement.refresh_from_db()
        self.assertIsNotNone(replacement.abandoned_at)
        self.assertFalse(PurchaseAllocation.objects.filter(purchase=purchase).exists())

        trip_url = reverse("invoice_draft_add_trips", args=[replacement.pk])
        response = self.client.post(trip_url, {"trip": [str(trip.pk)]}, follow=True)
        self.assertContains(response, "Resume it before")
        self.assertFalse(MileageTripAllocation.objects.filter(trip=trip).exists())

        # Explicit resume via its dedicated POST route.
        response = self.client.post(
            reverse("invoice_resume_replacement", args=[replacement.pk]), follow=True)
        self.assertContains(response, "Replacement resumed")
        replacement.refresh_from_db()
        self.assertIsNone(replacement.abandoned_at)

        # The same mutations now go through.
        response = self.client.post(add_url, {"purchase": [str(purchase.pk)]}, follow=True)
        self.assertContains(response, "1 purchase(s) added to draft.")
        response = self.client.post(trip_url, {"trip": [str(trip.pk)]}, follow=True)
        self.assertContains(response, "1 trip(s) added")
        self.assertTrue(PurchaseAllocation.objects.filter(purchase=purchase).exists())
        self.assertTrue(MileageTripAllocation.objects.filter(trip=trip).exists())
