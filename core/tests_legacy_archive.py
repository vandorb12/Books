import datetime as dt
import tempfile
from pathlib import Path
from django.test import TestCase, override_settings
from django.urls import reverse
from .tests_m2_006 import _make_base, _make_confirmed_week, _make_owner
from .models import Invoice, LegacyInvoice
from .invoices import get_selectable_weeks, create_draft, add_allocation
from .finalize import get_next_number_preview, finalize_invoice


class LegacyArchiveTest(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        setting = override_settings(DATA_DIR=Path(tmp.name))
        setting.enable()
        self.addCleanup(setting.disable)
        _, self.customer, _, self.engagement, _ = _make_base()
        self.client.force_login(_make_owner())
        self.weeks = [_make_confirmed_week(self.engagement, dt.date(2026, 2, 2) + dt.timedelta(weeks=i)) for i in range(3)]

    def data(self, number="2026-099", label="reviewed_coverage"):
        return {"client": self.customer.pk, "original_id": number, "number": number,
            "total": "8000.00", "balance": "0", "externally_settled": "on",
            "evidence_source": "Synthetic legacy invoice", "evidence_label": label,
            "weeks": [self.weeks[0].pk, self.weeks[1].pk]}

    def test_reviewed_coverage_excludes_only_selected_weeks_without_payments(self):
        response = self.client.post(reverse("legacy_create"), self.data(), follow=True)
        self.assertEqual(response.status_code, 200)
        archive = LegacyInvoice.objects.get()
        self.assertEqual(len(get_selectable_weeks(self.customer)), 3)
        response = self.client.post(reverse("legacy_detail", args=[archive.pk]), {"review_confirmed": "on"}, follow=True)
        self.assertContains(response, "Externally settled")
        self.assertEqual([week.pk for week in get_selectable_weeks(self.customer)], [self.weeks[2].pk])
        self.assertFalse(Invoice.objects.exists())
        self.assertEqual(get_next_number_preview(2026), "2026-100")
        draft = create_draft(self.customer)
        add_allocation(draft, self.weeks[2])
        finalize_invoice(draft, dt.date(2026, 10, 15))
        self.assertNotEqual(draft.number, "2026-099")
        self.client.post(reverse("legacy_create"), self.data("2026-098"))
        overlap = LegacyInvoice.objects.get(number="2026-098")
        response = self.client.post(reverse("legacy_detail", args=[overlap.pk]), {"review_confirmed": "on"}, follow=True)
        self.assertContains(response, "already has reviewed legacy coverage")
        overlap.refresh_from_db()
        self.assertIsNone(overlap.reviewed_at)

    def test_pdf_only_evidence_does_not_suppress_weeks(self):
        self.client.post(reverse("legacy_create"), self.data(label="pdf_only"))
        archive = LegacyInvoice.objects.get()
        self.client.post(reverse("legacy_detail", args=[archive.pk]), {"review_confirmed": "on"})
        self.assertEqual(len(get_selectable_weeks(self.customer)), 3)

    def test_numbering_setup_cannot_reuse_legacy_numbers(self):
        self.client.post(reverse("legacy_create"), self.data())
        url = reverse("invoice_numbering_setup")
        response = self.client.post(url, {"year": 2026, "next_number": 10, "reason": "Test", "confirmed": "on"})
        self.assertContains(response, "at least 100")
        response = self.client.post(url, {"year": 2026, "next_number": 120, "reason": "Reviewed legacy range", "confirmed": "on"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(get_next_number_preview(2026), "2026-120")
