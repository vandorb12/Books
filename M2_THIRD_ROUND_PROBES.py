"""Independent M2 contract probes. Run: manage.py test M2_THIRD_ROUND_PROBES.

These intentionally assert required behavior; failures are review evidence.
All database records and generated PDFs are synthetic and isolated.
"""
import datetime as dt
import io
import hashlib
import tempfile
from decimal import Decimal
from pathlib import Path
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse
from pypdf import PdfReader

from core.tests_m2_006 import _make_base, _make_confirmed_week, _make_owner
from core.models import EffectiveRate, InvoiceRateSegment, LegacyCoverage
from core.invoices import create_draft, add_allocation, abandon_draft, get_selectable_weeks, InvoiceServiceError
from core.finalize import finalize_invoice, mark_submitted
from core.corrections import (apply_work_correction, correct_finalized_invoice,
    record_retraction, create_replacement, CorrectionServiceError)
from core.holiday_calendar import accept_calendar, parse_ics, IcsParseError
from core.workweeks import get_holiday_suggestions


class ContractProbes(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="m2-review-")
        self.addCleanup(self.tmp.cleanup)
        settings = override_settings(DATA_DIR=Path(self.tmp.name))
        settings.enable()
        self.addCleanup(settings.disable)
        self.business, self.customer, _, self.engagement, self.rate = _make_base()
        self.owner = _make_owner()
        self.client.force_login(self.owner)
        self.week = _make_confirmed_week(self.engagement, dt.date(2026, 3, 2))

    def draft(self):
        invoice = create_draft(self.customer)
        add_allocation(invoice, self.week)
        return invoice

    def issued(self):
        return finalize_invoice(self.draft(), dt.date(2026, 10, 15))

    def pdf_text(self, invoice, version):
        path = invoice.pdf_versions.get(version=version).storage_path
        return "\n".join(p.extract_text() for p in PdfReader(path).pages)

    def replace(self, invoice):
        mark_submitted(invoice)
        record_retraction(invoice, dt.datetime.now(dt.timezone.utc), "synthetic evidence")
        return create_replacement(invoice, dt.date(2026, 10, 15))

    def test_initial_pdf_has_issued_number_and_dates(self):
        invoice = self.issued()
        text = self.pdf_text(invoice, 1)
        self.assertIn(invoice.number, text)
        self.assertNotIn("None", text)
        self.assertNotIn("unnumbered draft", text)

    def test_replacement_preserves_original_allocation_and_segment_ids(self):
        invoice = self.issued()
        apply_work_correction(invoice, Decimal("38"), "synthetic correction")
        ids = list(InvoiceRateSegment.objects.filter(allocation__invoice=invoice).values_list("pk", flat=True))
        self.replace(invoice)
        self.assertEqual(InvoiceRateSegment.objects.filter(pk__in=ids).count(), len(ids))
        self.assertEqual(invoice.allocations.count(), 1)

    def test_abandoned_replacement_keeps_sources_reserved_and_original_inactive(self):
        invoice = self.issued()
        replacement = self.replace(invoice)
        abandon_draft(replacement)
        selectable = [week.pk for week in get_selectable_weeks(self.customer)]
        self.assertNotIn(self.week.pk, selectable)
        invoice.refresh_from_db()
        self.assertIsNotNone(invoice.superseded_by_id)

    def test_second_replacement_is_rejected(self):
        invoice = self.issued()
        self.replace(invoice)
        with self.assertRaises(CorrectionServiceError):
            create_replacement(invoice, dt.date(2026, 10, 15))

    def test_multirate_correction_requires_owner_split(self):
        rate2 = EffectiveRate.objects.create(engagement=self.engagement,
            effective_from=dt.date(2026, 3, 4), hourly_cents=20000)
        invoice = create_draft(self.customer)
        add_allocation(invoice, self.week, {self.rate: Decimal("30"), rate2: Decimal("10")})
        finalize_invoice(invoice, dt.date(2026, 10, 15))
        with self.assertRaises(CorrectionServiceError):
            apply_work_correction(invoice, Decimal("38"), "Must ask which rate lost hours")

    def test_accepted_calendar_drives_workweek_suggestions(self):
        day = dt.date(2028, 1, 3)
        accept_calendar("opm", [(2028, day, "Synthetic holiday")])
        week = _make_confirmed_week(self.engagement, day)
        self.assertIn((day, "Synthetic holiday"), get_holiday_suggestions(week))

    def test_calendar_rejects_partially_malformed_download(self):
        raw = "BEGIN:VCALENDAR\nBEGIN:VEVENT\nDTSTART;VALUE=DATE:20280103\nSUMMARY:Valid\nEND:VEVENT\nBEGIN:VEVENT\nDTSTART:invalid\nSUMMARY:Broken\nEND:VEVENT\nEND:VCALENDAR"
        with self.assertRaises(IcsParseError):
            parse_ics(raw)

    def test_pdf_history_download_can_retrieve_v1(self):
        invoice = self.issued()
        old_bytes = Path(invoice.pdf_versions.get(version=1).storage_path).read_bytes()
        apply_work_correction(invoice, Decimal("38"), "synthetic correction")
        response = self.client.get(reverse("invoice_pdf_download", args=[invoice.pk]), {"version": 1})
        self.assertEqual(hashlib.sha256(b"".join(response.streaming_content)).hexdigest(), hashlib.sha256(old_bytes).hexdigest())

    def test_same_number_revision_preserves_unedited_terms(self):
        invoice = self.issued()
        frozen = invoice.frozen_terms
        self.business.default_payment_term = "net_30"
        self.business.save()
        correct_finalized_invoice(invoice)
        text = self.pdf_text(invoice, 2)
        from core.models import PAYMENT_TERM_CHOICES
        self.assertIn(dict(PAYMENT_TERM_CHOICES)[frozen], text)

    def test_legacy_number_is_not_reissued(self):
        old_week = _make_confirmed_week(self.engagement, dt.date(2026, 2, 2))
        number = f"{dt.date.today().year}-001"
        LegacyCoverage.objects.create(week=old_week, original_invoice_id="legacy-1",
            original_invoice_number=number, is_reviewed=True, reviewer="owner")
        self.assertNotEqual(self.issued().number, number)

    def test_reviewed_legacy_week_cannot_be_billed_again(self):
        LegacyCoverage.objects.create(week=self.week, original_invoice_id="legacy-2",
            original_invoice_number="2026-099", is_reviewed=True, reviewer="owner")
        with self.assertRaises(InvoiceServiceError):
            add_allocation(create_draft(self.customer), self.week)

    def test_payment_stub_blocks_actual_replacement(self):
        import core.models as models
        from core.corrections import check_payment_guard
        invoice = self.issued()
        mark_submitted(invoice)
        record_retraction(invoice, dt.datetime.now(dt.timezone.utc), "synthetic")
        with mock.patch.object(models, "PaymentApplication", create=True) as payment_model:
            payment_model.objects.filter.return_value.exists.return_value = True
            self.assertTrue(check_payment_guard(invoice))
            with self.assertRaises(CorrectionServiceError):
                create_replacement(invoice, dt.date(2026, 10, 15))
