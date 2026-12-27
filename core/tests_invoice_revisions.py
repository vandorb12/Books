import datetime as dt
import tempfile
from pathlib import Path
from decimal import Decimal

from django.test import TestCase, override_settings
from django.urls import reverse
from .tests_m2_006 import _make_base, _make_confirmed_week, _make_owner
from .models import EffectiveRate, InvoiceRevision, PurchaseAllocation, ReimbursablePurchase
from .invoices import create_draft, add_allocation
from .finalize import finalize_invoice, mark_submitted
from .corrections import record_retraction, create_replacement
from .invoice_revisions import RevisionForm


class RevisionWorkflowTest(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        setting = override_settings(DATA_DIR=Path(tmp.name))
        setting.enable()
        self.addCleanup(setting.disable)
        business, self.customer, _, self.engagement, self.rate = _make_base()
        business.postal_address = "123 Original Way"
        business.phone = "510-555-0101"
        business.save()
        self.customer.postal_address = "456 Customer Road"
        self.customer.phone = "408-555-0110"
        self.customer.save()
        self.client.force_login(_make_owner())
        self.week = _make_confirmed_week(self.engagement, dt.date(2026, 3, 2))
        rate2 = EffectiveRate.objects.create(engagement=self.engagement, effective_from=dt.date(2026, 3, 4), hourly_cents=20000)
        self.rate2 = rate2
        self.invoice = create_draft(self.customer)
        self.allocation = add_allocation(self.invoice, self.week, {self.rate: Decimal(30), rate2: Decimal(10)})
        self.second_week = _make_confirmed_week(self.engagement, dt.date(2026, 3, 9))
        add_allocation(self.invoice, self.second_week)
        purchase = ReimbursablePurchase.objects.create(client=self.customer, purchase_date=dt.date(2026, 3, 2), description="Adapter", amount_cents=2500)
        self.purchase_link = PurchaseAllocation.objects.create(invoice=self.invoice, purchase=purchase, amount_cents_snapshot=2500)
        finalize_invoice(self.invoice, dt.date(2026, 10, 15))

    def data(self, invoice=None):
        form = RevisionForm(invoice or self.invoice)
        data = {name: (form[name].value() or "") for name in form.fields}
        data.update(unsent_confirmed="on", reason="Synthetic adjustment")
        return data

    def test_saturday_change_is_priced_at_the_invoiced_weekend_rate(self):
        week = _make_confirmed_week(self.engagement, dt.date(2026, 3, 16))
        week.service_end_date = dt.date(2026, 3, 22)
        week.save(update_fields=["service_end_date"])
        saturday = dt.date(2026, 3, 21)
        weekend = EffectiveRate.objects.create(
            engagement=self.engagement, effective_from=saturday, hourly_cents=15000)
        invoice = create_draft(self.customer)
        allocation = add_allocation(invoice, week, {self.rate2: Decimal(39), weekend: Decimal(1)})
        invoice = finalize_invoice(invoice, dt.date(2026, 10, 15))
        original = invoice.frozen_total_cents
        data = self.data(invoice)
        data[f"correction_day_{allocation.pk}"] = saturday.isoformat()
        data[f"hours_{allocation.pk}_{weekend.pk}"] = "4"
        self.client.post(reverse("invoice_revision_edit", args=[invoice.pk]), data)
        revision = InvoiceRevision.objects.get(invoice=invoice, status="pending")
        self.assertEqual(revision.proposed_snapshot["total_cents"], original + 45000)
        self.client.post(reverse("invoice_revision_review", args=[revision.pk]), {"action": "confirm"})
        invoice.refresh_from_db()
        self.assertEqual(invoice.frozen_total_cents, original + 45000)
        self.assertEqual(week.adjustments.get().service_date, saturday)
        self.assertEqual(invoice.pdf_versions.get(version=1).snapshot["total_cents"], original)

    def test_changed_hours_need_a_matching_day_or_explicit_unknown(self):
        data = self.data()
        data[f"hours_{self.allocation.pk}_{self.rate.pk}"] = "28"
        field = f"correction_day_{self.allocation.pk}"
        edit = reverse("invoice_revision_edit", args=[self.invoice.pk])
        for day in ("", "2026-03-04", "2026-03-09", "invalid"):
            with self.subTest(day=day):
                data[field] = day
                response = self.client.post(edit, data)
                self.assertIn(field, response.context["form"].errors)
                self.assertFalse(InvoiceRevision.objects.exists())
        data[field] = "2026-03-03"
        response = self.client.post(edit, data, follow=True)
        self.assertContains(response, "2026-03-03")
        revision = InvoiceRevision.objects.get(status="pending")
        self.assertFalse(self.week.adjustments.exists())
        self.client.post(reverse("invoice_revision_review", args=[revision.pk]), {"action": "confirm"})
        change = self.week.adjustments.get()
        self.assertEqual(change.service_date, dt.date(2026, 3, 3))
        self.assertEqual(change.hours, Decimal("-2"))
        self.assertEqual(change.note, data["reason"])
        self.assertFalse(self.second_week.adjustments.exists())

    def test_apply_rechecks_date_and_rate_for_staged_changes(self):
        from .corrections import CorrectionServiceError
        from .invoice_revisions import confirm_revision, stage_revision
        data = self.data()
        data[f"correction_day_{self.allocation.pk}"] = "2026-03-03"
        data[f"hours_{self.allocation.pk}_{self.rate.pk}"] = "28"
        form = RevisionForm(self.invoice, data)
        self.assertTrue(form.is_valid(), form.errors)
        proposed = form.proposed()
        proposed["service_lines"][0]["correction_day"] = "2026-03-04"
        revision = stage_revision(self.invoice, proposed, "Synthetic", "owner", True)
        with self.assertRaises(CorrectionServiceError):
            confirm_revision(revision)
        self.assertFalse(self.week.adjustments.exists())
        self.assertEqual(self.invoice.pdf_versions.count(), 1)

    def test_actual_monday_is_distinct_from_an_old_monday_placeholder(self):
        from .week_identity import attach_week_attribution
        from .week_changes import INVOICE_WORK_CATEGORY
        data = self.data()
        data[f"correction_day_{self.allocation.pk}"] = "2026-03-02"
        data[f"hours_{self.allocation.pk}_{self.rate.pk}"] = "28"
        self.client.post(reverse("invoice_revision_edit", args=[self.invoice.pk]), data)
        revision = InvoiceRevision.objects.get(status="pending")
        self.client.post(reverse("invoice_revision_review", args=[revision.pk]), {"action": "confirm"})
        actual = self.week.adjustments.get()
        legacy = self.week.adjustments.create(
            service_date=self.week.service_start_date, category=INVOICE_WORK_CATEGORY,
            hours=Decimal("-1"), note="Earlier correction without a day")
        attach_week_attribution(self.week, [actual, legacy], [])
        self.assertEqual(actual.activity_day, self.week.service_start_date)
        self.assertIsNone(legacy.activity_day)
        legacy.refresh_from_db()
        self.assertEqual(legacy.service_date, self.week.service_start_date)

    def test_preview_cancel_and_confirm_multirate_multiweek_and_purchase(self):
        data = self.data()
        data[f"correction_day_{self.allocation.pk}"] = "undated"
        data[f"hours_{self.allocation.pk}_{self.rate.pk}"] = "28"
        data[f"purchase_{self.purchase_link.pk}"] = "20.00"
        edit = reverse("invoice_revision_edit", args=[self.invoice.pk])
        response = self.client.post(edit, data, follow=True)
        self.assertContains(response, "Review invoice correction")
        self.assertContains(response, "Day unknown (weekly total only)")
        revision = InvoiceRevision.objects.get(status="pending")
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.frozen_total_cents, 1302500)
        self.assertEqual(self.invoice.pdf_versions.count(), 1)
        self.client.post(reverse("invoice_revision_review", args=[revision.pk]), {"action": "cancel"})
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal(40))
        self.client.post(edit, data)
        revision = InvoiceRevision.objects.get(status="pending")
        self.client.post(reverse("invoice_revision_review", args=[revision.pk]), {"action": "confirm"})
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.frozen_total_cents, 1282000)
        self.assertIsNone(self.week.adjustments.get().service_date)
        self.assertContains(self.client.get(reverse("workweek_detail", args=[self.week.pk])), "Day unknown")
        self.assertEqual(self.invoice.pdf_versions.count(), 2)
        self.second_week.refresh_from_db()
        self.assertEqual(self.second_week.effective_hours, Decimal(40))
        self.assertEqual(self.invoice.pdf_versions.get(version=1).snapshot["total_cents"], 1302500)
        self.assertEqual(revision.source_changes.count(), 2)
        self.client.post(reverse("invoice_revision_review", args=[revision.pk]), {"action": "confirm"})
        self.assertEqual(self.invoice.pdf_versions.count(), 2)

    def test_unsent_confirmation_and_submitted_boundary(self):
        data = self.data()
        data.pop("unsent_confirmed")
        self.client.post(reverse("invoice_revision_edit", args=[self.invoice.pk]), data)
        self.assertFalse(InvoiceRevision.objects.exists())
        mark_submitted(self.invoice)
        self.client.post(reverse("invoice_revision_edit", args=[self.invoice.pk]), self.data())
        self.assertFalse(InvoiceRevision.objects.exists())
        record_retraction(self.invoice, dt.datetime.now(dt.timezone.utc), "Synthetic")
        replacement = create_replacement(self.invoice, dt.date(2026, 10, 15))
        data = self.data(replacement)
        data["client_contact"] = "Corrected billing address"
        self.client.post(reverse("invoice_revision_edit", args=[replacement.pk]), data)
        revision = InvoiceRevision.objects.get(status="pending")
        self.client.post(reverse("invoice_revision_review", args=[revision.pk]), {"action": "confirm"})
        replacement.refresh_from_db()
        self.assertEqual(replacement.status, "draft")
        self.assertEqual(replacement.document_snapshot["client"]["contact_details"], "Corrected billing address")
        self.assertNotEqual(self.invoice.document_snapshot["client"]["contact_details"], "Corrected billing address")

    def test_changed_source_requires_new_review(self):
        self.client.post(reverse("invoice_revision_edit", args=[self.invoice.pk]), self.data())
        revision = InvoiceRevision.objects.get(status="pending")
        self.allocation.description_snapshot = "Changed concurrently"
        self.allocation.save()
        response = self.client.post(reverse("invoice_revision_review", args=[revision.pk]), {"action": "confirm"}, follow=True)
        self.assertContains(response, "changed")
        self.assertEqual(self.invoice.pdf_versions.count(), 1)

    def test_revision_preserves_party_addresses_and_phones(self):
        data = self.data()
        data["client_phone"] = "408-555-0222"
        response = self.client.post(reverse("invoice_revision_edit", args=[self.invoice.pk]), data, follow=True)
        self.assertContains(response, "Client phone")
        self.assertContains(response, "408-555-0222")
        revision = InvoiceRevision.objects.get(status="pending")
        self.client.post(reverse("invoice_revision_review", args=[revision.pk]), {"action": "confirm"})
        self.invoice.refresh_from_db()
        v1 = self.invoice.pdf_versions.get(version=1)
        v2 = self.invoice.pdf_versions.get(version=2)
        for version in (v1, v2):
            self.assertEqual(version.snapshot["business"]["postal_address"], "123 Original Way")
            self.assertEqual(version.snapshot["business"]["phone"], "510-555-0101")
            self.assertEqual(version.snapshot["client"]["postal_address"], "456 Customer Road")
        self.assertEqual(v1.snapshot["client"]["phone"], "408-555-0110")
        self.assertEqual(v2.snapshot["client"]["phone"], "408-555-0222")
