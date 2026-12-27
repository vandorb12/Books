import datetime
import tempfile
from pathlib import Path
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse
from pypdf import PdfReader

from .tests_m2_006 import _make_base, _make_confirmed_week, _make_owner
from .invoices import create_draft, add_allocation
from .finalize import FinalizeServiceError, finalize_invoice, render_invoice_pdf
from .corrections import correct_finalized_invoice


class InvoiceDocumentTest(TestCase):
    def test_long_multipage_invoice_retains_last_line_and_total(self):
        with tempfile.TemporaryDirectory() as temp, override_settings(DATA_DIR=Path(temp)):
            _, client, _, engagement, _ = _make_base()
            engagement.description = (
                "Synthetic network maintenance and infrastructure support "
                "for the client environment and related service work"
            )
            engagement.save()
            draft = create_draft(client)
            start = datetime.date(2026, 1, 5)
            for week_number in range(25):
                week = _make_confirmed_week(
                    engagement, start + datetime.timedelta(days=7 * week_number)
                )
                add_allocation(draft, week)
            invoice = finalize_invoice(draft, datetime.date(2026, 10, 15))
            pdf = invoice.pdf_versions.get(version=1)
            reader = PdfReader(pdf.storage_path)
            self.assertGreaterEqual(len(reader.pages), 2)
            text = "\n".join(page.extract_text() for page in reader.pages)
            self.assertIn("2026-06-22", text)
            self.assertIn("$100000.00", text)
            self.assertEqual(pdf.snapshot["total_cents"], 10000000)

    def test_pdf_renderer_rejects_external_and_local_resources(self):
        _business, client, _, engagement, _ = _make_base()
        week = _make_confirmed_week(engagement, datetime.date(2026, 3, 2))
        draft = create_draft(client)
        add_allocation(draft, week)
        for uri in ("https://example.invalid/logo.png", "file:///etc/passwd"):
            with self.subTest(uri=uri):
                def request_resource(_html, dest, link_callback):
                    link_callback(uri, "")
                with mock.patch("xhtml2pdf.pisa.CreatePDF", side_effect=request_resource):
                    with self.assertRaisesRegex(FinalizeServiceError, "cannot load external or local resources"):
                        render_invoice_pdf(draft)

    def test_final_review_shows_editable_from_and_bill_to_contacts(self):
        business, client, _, engagement, _ = _make_base()
        owner = _make_owner()
        business.postal_address = "123 Sample Street"
        business.phone = "510-555-0101"
        business.save()
        client.postal_address = "456 Example Avenue"
        client.phone = "408-555-0110"
        client.save()
        week = _make_confirmed_week(engagement, datetime.date(2026, 3, 2))
        draft = create_draft(client)
        add_allocation(draft, week)
        self.client.force_login(owner)
        response = self.client.get(reverse("invoice_finalize_review", args=[draft.pk]))
        for value in ("123 Sample Street", "510-555-0101",
                      "456 Example Avenue", "408-555-0110",
                      reverse("business_settings"), reverse("client_detail", args=[client.pk])):
            self.assertContains(response, value)

    def test_versions_preserve_contacts_terms_dates_and_real_rates(self):
        with tempfile.TemporaryDirectory() as temp, override_settings(DATA_DIR=Path(temp)):
            business, client, _, engagement, _ = _make_base()
            business.contact_details = "Original contact"
            business.postal_address = "123 Sample Street\nOakland, CA 94612"
            business.phone = "510-555-0101"
            business.payment_to = "Pay Test Co"
            business.save()
            client.postal_address = "456 Example Avenue\nSan Jose, CA 95112"
            client.phone = "408-555-0110"
            client.save()
            week = _make_confirmed_week(engagement, datetime.date(2026, 3, 2))
            invoice = create_draft(client)
            add_allocation(invoice, week)
            finalize_invoice(invoice, datetime.date(2026, 10, 15))
            v1 = invoice.pdf_versions.get(version=1)
            original = v1.snapshot
            text = "\n".join(p.extract_text() for p in PdfReader(v1.storage_path).pages)
            for value in (invoice.number, "2026-10-15", "$100.00", "Net 15", "Pay Test Co",
                          "123 Sample Street", "510-555-0101", "456 Example Avenue", "408-555-0110"):
                self.assertIn(value, text)
            business.name = "Changed business"
            business.postal_address = "Different address"
            business.phone = "510-555-9999"
            business.default_payment_term = "net_30"
            business.save()
            client.postal_address = "Different client address"
            client.phone = "408-555-9999"
            client.save()
            correct_finalized_invoice(invoice, datetime.date(2026, 10, 20))
            v2 = invoice.pdf_versions.get(version=2)
            v1.refresh_from_db()
            self.assertEqual(v1.snapshot, original)
            self.assertEqual(v2.snapshot["business"]["name"], "Test Co")
            self.assertEqual(v2.snapshot["business"]["phone"], "510-555-0101")
            self.assertEqual(v2.snapshot["client"]["phone"], "408-555-0110")
            self.assertEqual(v2.snapshot["payment_term"], "net_15")
            self.assertEqual(v2.snapshot["due_date"], "2026-10-20")
            text = "\n".join(p.extract_text() for p in PdfReader(v2.storage_path).pages)
            self.assertIn("2026-10-20", text)
            self.assertNotIn("Changed business", text)
            self.assertIn("510-555-0101", text)
            self.assertIn("408-555-0110", text)
            self.assertNotIn("510-555-9999", text)
