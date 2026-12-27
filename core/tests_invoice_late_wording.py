"""Owner-facing first-issue late-wording choices and frozen PDF evidence."""
import datetime
import tempfile
from pathlib import Path

from django.test import TestCase, override_settings
from django.urls import reverse
from pypdf import PdfReader

from .tests_m2_006 import _make_base, _make_confirmed_week, _make_owner
from .invoices import add_allocation, create_draft, resolve_invoice_terms
from .finalize import finalize_invoice
from .corrections import correct_finalized_invoice


class InvoiceLateWordingTest(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="m2-terms-")
        self.addCleanup(temp.cleanup)
        setting = override_settings(DATA_DIR=Path(temp.name))
        setting.enable()
        self.addCleanup(setting.disable)
        self.business, self.customer, _, self.engagement, _ = _make_base()
        self.business.late_payment_wording = "Business wording."
        self.business.save()
        self.customer.late_payment_wording = "Client wording."
        self.customer.save()
        self.engagement.late_payment_wording = "Engagement wording."
        self.engagement.save()
        self.client.force_login(_make_owner())
        week = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        self.draft = create_draft(self.customer)
        add_allocation(self.draft, week)

    def save_terms(self, mode, wording="", term=""):
        return self.client.post(reverse("invoice_draft_set_terms", args=[self.draft.pk]), {
            "payment_term_override": term,
            "late_wording_mode": mode,
            "late_wording_override": wording,
        })

    def test_custom_wording_precedes_defaults_and_survives_pdf_revision(self):
        self.assertEqual(resolve_invoice_terms(self.draft)["late_wording"], "Engagement wording.")
        response = self.save_terms("custom", "  Invoice-specific wording.  ", "net_30")
        self.assertEqual(response.status_code, 302)
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.late_wording_override, "Invoice-specific wording.")
        self.assertEqual(resolve_invoice_terms(self.draft)["late_wording_source"], "this invoice")
        review = self.client.get(reverse("invoice_finalize_review", args=[self.draft.pk]))
        self.assertContains(review, "Invoice-specific wording.")
        self.assertContains(review, "this invoice")

        invoice = finalize_invoice(self.draft, datetime.date(2026, 3, 17))
        v1 = invoice.pdf_versions.get(version=1)
        self.assertEqual(v1.snapshot["late_wording"], "Invoice-specific wording.")
        self.assertEqual(v1.snapshot["payment_term"], "net_30")
        first_pdf = "\n".join(page.extract_text() for page in PdfReader(v1.storage_path).pages)
        self.assertIn("Invoice-specific wording.", first_pdf)
        self.assertNotIn("Engagement wording.", first_pdf)

        self.engagement.late_payment_wording = "Changed engagement wording."
        self.engagement.save()
        self.customer.late_payment_wording = "Changed client wording."
        self.customer.save()
        correct_finalized_invoice(invoice, datetime.date(2026, 3, 18))
        v1.refresh_from_db()
        v2 = invoice.pdf_versions.get(version=2)
        self.assertEqual(v1.snapshot["late_wording"], "Invoice-specific wording.")
        self.assertEqual(v2.snapshot["late_wording"], "Invoice-specific wording.")
        second_pdf = "\n".join(page.extract_text() for page in PdfReader(v2.storage_path).pages)
        self.assertIn("Invoice-specific wording.", second_pdf)
        self.assertNotIn("Changed engagement wording.", second_pdf)

    def test_switching_custom_omit_inherit_clears_old_choice(self):
        self.save_terms("custom", "Custom policy.")
        self.draft.refresh_from_db()
        self.assertEqual(resolve_invoice_terms(self.draft)["late_wording"], "Custom policy.")

        self.save_terms("omit", "Ignored hidden text")
        self.draft.refresh_from_db()
        self.assertTrue(self.draft.omit_late_wording)
        self.assertEqual(self.draft.late_wording_override, "")
        self.assertEqual(resolve_invoice_terms(self.draft)["late_wording"], "")

        self.save_terms("inherit")
        self.draft.refresh_from_db()
        self.assertFalse(self.draft.omit_late_wording)
        self.assertEqual(self.draft.late_wording_override, "")
        self.assertEqual(resolve_invoice_terms(self.draft)["late_wording"], "Engagement wording.")

    def test_blank_custom_wording_rejected_without_mutation(self):
        response = self.save_terms("custom", "  ")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Enter the wording to use for this invoice.")
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.late_wording_override, "")
        self.assertFalse(self.draft.omit_late_wording)
