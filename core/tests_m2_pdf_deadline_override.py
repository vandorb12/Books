"""M2 PDF deadline gate (M2_M3_CLOSEOUT.md).

Customer-facing issued invoice PDFs show only the explicit confirmed payment
deadline when the owner overrode the deadline away from the saved Net wording,
and keep the saved Net wording for normal issuance. Saved terms, dates, late
wording, snapshots and audit history are never changed by the rendering choice.
"""
import datetime
import tempfile
from pathlib import Path

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from pypdf import PdfReader

from .tests_m2_006 import _make_base, _make_confirmed_week, _make_owner
from .tests_clock import start_pinned_book_clock
from .invoices import create_draft, add_allocation
from .finalize import finalize_invoice, mark_submitted
from .corrections import correct_finalized_invoice, create_replacement, record_retraction


def _pdf_text(invoice, version):
    pdf = invoice.pdf_versions.get(version=version)
    return "\n".join(page.extract_text() for page in PdfReader(pdf.storage_path).pages)


class NormalIssuanceKeepsNetWordingViewTest(TestCase):
    """Owner confirms a deadline that matches the saved term: the issued PDF
    keeps the Net wording and shows no separate payment-deadline line."""

    def setUp(self):
        self.business, self.client_obj, self.service, self.engagement, self.rate = _make_base()
        self.owner = _make_owner()
        self.http = self.client
        self.http.force_login(self.owner)

    def _draft(self):
        week = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        draft = create_draft(self.client_obj)
        add_allocation(draft, week)
        return draft

    def test_matching_deadline_keeps_saved_net_wording(self):
        with tempfile.TemporaryDirectory() as temp, override_settings(DATA_DIR=Path(temp)):
            draft = self._draft()
            due = timezone.localdate() + datetime.timedelta(days=15)  # matches net_15
            self.http.post(reverse("invoice_finalize_confirm", args=[draft.pk]),
                           {"due_date": due.isoformat()})
            draft.refresh_from_db()
            self.assertTrue(draft.due_date_override is False)
            self.assertEqual(draft.document_snapshot["payment_term"], "net_15")
            self.assertTrue(draft.document_snapshot["due_date_override"] is False)
            text = _pdf_text(draft, 1)
            self.assertIn("Payment terms", text)
            self.assertIn("Net 15", text)
            self.assertNotIn("Payment deadline:", text)


class OverrideIssuanceShowsDeadlineViewTest(TestCase):
    """Owner confirms a deadline that conflicts with the saved Net wording: the
    issued PDF shows only the explicit payment deadline, omits the Net wording,
    keeps the saved term, and preserves late wording independently."""

    def setUp(self):
        self.business, self.client_obj, self.service, self.engagement, self.rate = _make_base()
        self.owner = _make_owner()
        self.http = self.client
        self.http.force_login(self.owner)

    def _draft(self):
        week = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        draft = create_draft(self.client_obj)
        add_allocation(draft, week)
        draft.late_wording_override = "Late payments accrue a service hold."
        draft.omit_late_wording = False
        draft.save()
        return draft

    def test_conflicting_deadline_omits_net_wording(self):
        with tempfile.TemporaryDirectory() as temp, override_settings(DATA_DIR=Path(temp)):
            draft = self._draft()
            due = timezone.localdate() + datetime.timedelta(days=45)  # conflicts with net_15
            self.http.post(reverse("invoice_finalize_confirm", args=[draft.pk]),
                           {"due_date": due.isoformat()})
            draft.refresh_from_db()
            self.assertTrue(draft.due_date_override is True)
            # Saved payment term and dates are untouched.
            self.assertEqual(draft.document_snapshot["payment_term"], "net_15")
            self.assertEqual(draft.document_snapshot["due_date"], due.isoformat())
            self.assertTrue(draft.document_snapshot["due_date_override"] is True)
            text = _pdf_text(draft, 1)
            self.assertIn("Payment deadline:", text)
            self.assertIn(due.isoformat(), text)
            self.assertNotIn("Payment terms", text)
            self.assertNotIn("Net 15", text)
            # Approved late wording is independently preserved.
            self.assertIn("Late payments accrue a service hold.", text)


class SameNumberCorrectionCarriesProvenanceTest(TestCase):
    """A same-number correction keeps the override provenance and the saved
    terms/dates; the new version still omits the conflicting Net wording."""

    def setUp(self):
        self.business, self.client_obj, self.service, self.engagement, self.rate = _make_base()

    def test_correction_keeps_override_and_saved_terms(self):
        with tempfile.TemporaryDirectory() as temp, override_settings(DATA_DIR=Path(temp)):
            week = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
            draft = create_draft(self.client_obj)
            add_allocation(draft, week)
            due = timezone.localdate() + datetime.timedelta(days=45)
            invoice = finalize_invoice(draft, due, due_date_override=True)
            self.assertIn("Payment deadline:", _pdf_text(invoice, 1))
            self.assertNotIn("Net 15", _pdf_text(invoice, 1))

            corrected = correct_finalized_invoice(invoice, invoice.due_date)
            corrected.refresh_from_db()
            self.assertTrue(corrected.due_date_override is True)
            v2 = corrected.pdf_versions.get(version=2)
            self.assertEqual(v2.snapshot["payment_term"], "net_15")
            self.assertEqual(v2.snapshot["due_date"], due.isoformat())
            self.assertTrue(v2.snapshot["due_date_override"] is True)
            text = _pdf_text(corrected, 2)
            self.assertIn("Payment deadline:", text)
            self.assertNotIn("Payment terms", text)
            self.assertNotIn("Net 15", text)


class ReplacementInheritsOverrideProvenanceTest(TestCase):
    """A linked replacement draft inherits the original's override provenance,
    and its own issued PDF omits the conflicting Net wording."""

    def setUp(self):
        self.business, self.client_obj, self.service, self.engagement, self.rate = _make_base()
        start_pinned_book_clock(self)

    def test_replacement_carries_provenance_into_its_pdf(self):
        with tempfile.TemporaryDirectory() as temp, override_settings(DATA_DIR=Path(temp)):
            week = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
            draft = create_draft(self.client_obj)
            add_allocation(draft, week)
            invoice = finalize_invoice(draft, datetime.date(2026, 3, 17), due_date_override=True)
            mark_submitted(invoice, "BILL-001")
            record_retraction(invoice, datetime.datetime(2026, 3, 20, 10, 0, tzinfo=datetime.timezone.utc),
                              "BILL-CANCEL-001")
            replacement = create_replacement(invoice, datetime.date(2026, 4, 1))
            self.assertTrue(replacement.due_date_override is True)
            self.assertTrue(replacement.document_snapshot.get("due_date_override") is True)

            final = finalize_invoice(replacement, datetime.date(2026, 4, 15))
            final.refresh_from_db()
            self.assertTrue(final.due_date_override is True)
            self.assertEqual(final.document_snapshot["payment_term"], "net_15")
            text = _pdf_text(final, 1)
            self.assertIn("Payment deadline:", text)
            self.assertNotIn("Net 15", text)


class DirectFinalizeWithoutOverrideKeepsNetWordingTest(TestCase):
    """Programmatic/direct finalization records no override provenance, so the
    saved Net wording is preserved even when the dates would otherwise conflict.
    This guards existing issued-by-default behavior."""

    def setUp(self):
        self.business, self.client_obj, self.service, self.engagement, self.rate = _make_base()

    def test_direct_finalize_keeps_net_wording(self):
        with tempfile.TemporaryDirectory() as temp, override_settings(DATA_DIR=Path(temp)):
            week = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
            draft = create_draft(self.client_obj)
            add_allocation(draft, week)
            due = timezone.localdate() + datetime.timedelta(days=45)  # would conflict with net_15
            invoice = finalize_invoice(draft, due)
            self.assertTrue(invoice.due_date_override is False)
            text = _pdf_text(invoice, 1)
            self.assertIn("Payment terms", text)
            self.assertIn("Net 15", text)
            self.assertNotIn("Payment deadline:", text)
