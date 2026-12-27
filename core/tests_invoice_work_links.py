"""Tests for invoice-to-work-week source navigation (M2 refinement)."""
import datetime as dt
import tempfile
from pathlib import Path
from decimal import Decimal

from django.test import TestCase, override_settings
from django.urls import reverse

from .tests_m2_006 import _make_base, _make_confirmed_week, _make_owner
from .models import InvoiceRevision, WORK_WEEK_CONFIRMED
from .invoices import create_draft, add_allocation
from .finalize import finalize_invoice
from .invoice_revisions import RevisionForm
from .invoice_work_links import resolve_work_links, resolve_revision_work_links


class WorkLinkResolutionTest(TestCase):
    """Synthetic multi-week invoice: every link targets its own source."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        setting = override_settings(DATA_DIR=Path(tmp.name))
        setting.enable()
        self.addCleanup(setting.disable)
        business, self.customer, _, self.engagement, self.rate = _make_base()
        self.client.force_login(_make_owner())
        self.week1 = _make_confirmed_week(self.engagement, dt.date(2026, 3, 2))
        self.week2 = _make_confirmed_week(self.engagement, dt.date(2026, 3, 9))
        self.unrelated_week = _make_confirmed_week(self.engagement, dt.date(2026, 3, 16))
        self.invoice = create_draft(self.customer)
        self.alloc1 = add_allocation(self.invoice, self.week1, {self.rate: Decimal("40")})
        self.alloc2 = add_allocation(self.invoice, self.week2, {self.rate: Decimal("40")})
        finalize_invoice(self.invoice, dt.date(2026, 10, 15))

    def test_each_link_targets_own_source(self):
        snapshot = self.invoice.document_snapshot
        links = resolve_work_links(self.invoice, snapshot)
        self.assertEqual(len(links), 2)
        self.assertEqual(links[0]["week_id"], self.week1.pk)
        self.assertEqual(links[1]["week_id"], self.week2.pk)
        self.assertEqual(links[0]["url"], reverse("workweek_detail", args=[self.week1.pk]))
        self.assertEqual(links[1]["url"], reverse("workweek_detail", args=[self.week2.pk]))
        unrelated_url = reverse("workweek_detail", args=[self.unrelated_week.pk])
        for link in links:
            self.assertNotEqual(link["url"], unrelated_url)

    def test_snapshot_hours_preserved_not_live(self):
        """Historical snapshot preserves original hours even if source changes."""
        snapshot = self.invoice.document_snapshot
        links = resolve_work_links(self.invoice, snapshot)
        self.assertEqual(Decimal(links[0]["hours"]), Decimal("40.00"))
        self.assertEqual(Decimal(links[1]["hours"]), Decimal("40.00"))

    def test_missing_allocation_no_link(self):
        """If allocation_id does not belong to this invoice, no link is produced."""
        fake_snapshot = {"service_lines": [
            {"allocation_id": 99999, "week_id": self.week1.pk,
             "start": "2026-03-02", "end": "2026-03-06", "hours": "40"}
        ]}
        links = resolve_work_links(self.invoice, fake_snapshot)
        self.assertEqual(len(links), 1)
        self.assertIsNone(links[0]["url"])

    def test_foreign_allocation_no_link(self):
        """Allocation belonging to another invoice does not produce a link."""
        other_invoice = create_draft(self.customer)
        other_alloc = add_allocation(other_invoice, self.unrelated_week, {self.rate: Decimal("40")})
        fake_snapshot = {"service_lines": [
            {"allocation_id": other_alloc.pk, "week_id": self.unrelated_week.pk,
             "start": "2026-03-16", "end": "2026-03-20", "hours": "40"}
        ]}
        links = resolve_work_links(self.invoice, fake_snapshot)
        self.assertIsNone(links[0]["url"])

    def test_wrong_week_id_on_owned_allocation_no_link(self):
        """Owned allocation but mismatched week_id produces no link."""
        fake_snapshot = {"service_lines": [
            {"allocation_id": self.alloc1.pk, "week_id": self.unrelated_week.pk,
             "start": "2026-03-16", "end": "2026-03-20", "hours": "40"}
        ]}
        links = resolve_work_links(self.invoice, fake_snapshot)
        self.assertIsNone(links[0]["url"])

    def test_detail_page_shows_work_links(self):
        """Invoice detail page renders Open work week links."""
        response = self.client.get(reverse("invoice_detail", args=[self.invoice.pk]))
        self.assertContains(response, "Open work week")
        url1 = reverse("workweek_detail", args=[self.week1.pk])
        url2 = reverse("workweek_detail", args=[self.week2.pk])
        self.assertIn(url1, response.content.decode())
        self.assertIn(url2, response.content.decode())
        unrelated_url = reverse("workweek_detail", args=[self.unrelated_week.pk])
        self.assertNotIn(unrelated_url, response.content.decode())

    def test_login_required(self):
        """Invoice detail requires login."""
        self.client.logout()
        response = self.client.get(reverse("invoice_detail", args=[self.invoice.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response.url)

    def test_anonymous_source_link_redirects(self):
        """Work week detail requires login."""
        self.client.logout()
        response = self.client.get(reverse("workweek_detail", args=[self.week1.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response.url)


class CorrectionWorkLinkTest(TestCase):
    """40-to-38 correction: applied shows 38, links to source with baseline 40."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        setting = override_settings(DATA_DIR=Path(tmp.name))
        setting.enable()
        self.addCleanup(setting.disable)
        business, self.customer, _, self.engagement, self.rate = _make_base()
        self.client.force_login(_make_owner())
        self.week = _make_confirmed_week(self.engagement, dt.date(2026, 3, 2), hours=Decimal("40"))
        self.invoice = create_draft(self.customer)
        self.alloc = add_allocation(self.invoice, self.week, {self.rate: Decimal("40")})
        finalize_invoice(self.invoice, dt.date(2026, 10, 15))

    def _stage_correction(self, new_hours="38"):
        form = RevisionForm(self.invoice)
        data = {name: (form[name].value() or "") for name in form.fields}
        data.update(unsent_confirmed="on", reason="Reduce hours")
        data[f"correction_day_{self.alloc.pk}"] = "undated"
        data[f"hours_{self.alloc.pk}_{self.rate.pk}"] = new_hours
        self.client.post(reverse("invoice_revision_edit", args=[self.invoice.pk]), data)
        return InvoiceRevision.objects.get(status="pending")

    def test_pending_review_shows_before_after_and_not_saved(self):
        revision = self._stage_correction("38")
        response = self.client.get(reverse("invoice_revision_review", args=[revision.pk]))
        self.assertContains(response, "not saved yet")
        self.assertContains(response, "proposed")
        self.assertContains(response, "40")
        self.assertContains(response, "38")
        self.assertContains(response, "Open work week")
        url = reverse("workweek_detail", args=[self.week.pk])
        self.assertIn(url, response.content.decode())

    def test_cancelled_review_does_not_imply_saved_change(self):
        revision = self._stage_correction("38")
        self.client.post(reverse("invoice_revision_review", args=[revision.pk]), {"action": "cancel"})
        revision.refresh_from_db()
        self.assertEqual(revision.status, "cancelled")
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.frozen_total_cents, 400000)
        self.assertEqual(self.invoice.pdf_versions.count(), 1)
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("40"))
        # GET cancelled review and assert discarded label plus source remains 40
        response = self.client.get(reverse("invoice_revision_review", args=[revision.pk]))
        self.assertContains(response, "discarded")
        self.assertContains(response, "40")
        url = reverse("workweek_detail", args=[self.week.pk])
        self.assertIn(url, response.content.decode())

    def test_applied_correction_shows_38_and_links_source(self):
        revision = self._stage_correction("38")
        self.client.post(reverse("invoice_revision_review", args=[revision.pk]), {"action": "confirm"})
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.frozen_total_cents, 380000)
        v2 = self.invoice.pdf_versions.get(version=2)
        self.assertEqual(Decimal(v2.snapshot["service_lines"][0]["hours"]), Decimal("38.00"))
        response = self.client.get(reverse("invoice_detail", args=[self.invoice.pk]))
        self.assertContains(response, "Open work week")
        url = reverse("workweek_detail", args=[self.week.pk])
        self.assertIn(url, response.content.decode())

    def test_v1_retains_original_40_hours(self):
        revision = self._stage_correction("38")
        self.client.post(reverse("invoice_revision_review", args=[revision.pk]), {"action": "confirm"})
        v1 = self.invoice.pdf_versions.get(version=1)
        self.assertEqual(Decimal(v1.snapshot["service_lines"][0]["hours"]), Decimal("40.00"))

    def test_source_link_does_not_change_reservation(self):
        """Following a source link performs no state change."""
        revision = self._stage_correction("38")
        self.client.post(reverse("invoice_revision_review", args=[revision.pk]), {"action": "confirm"})
        url = reverse("workweek_detail", args=[self.week.pk])
        # Capture state before GET
        self.week.refresh_from_db()
        self.alloc.refresh_from_db()
        status_before = self.week.status
        hours_before = self.week.effective_hours
        counts_before = (self.week.adjustments.count(), self.week.events.count())
        alloc_active_before = self.alloc.is_active
        # Actually GET the source link
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        # Compare state after GET
        self.week.refresh_from_db()
        self.alloc.refresh_from_db()
        self.assertEqual(self.week.status, status_before)
        self.assertEqual(self.week.effective_hours, hours_before)
        self.assertEqual((self.week.adjustments.count(), self.week.events.count()), counts_before)
        self.assertEqual(self.alloc.is_active, alloc_active_before)

    def test_revision_review_work_links_resolve(self):
        revision = self._stage_correction("38")
        rows = resolve_revision_work_links(revision)
        self.assertEqual(len(rows), 1)
        self.assertEqual(Decimal(rows[0]["before_hours"]), Decimal("40.00"))
        self.assertEqual(Decimal(rows[0]["after_hours"]), Decimal("38.00"))
        self.assertEqual(rows[0]["week_id"], self.week.pk)
        self.assertEqual(rows[0]["url"], reverse("workweek_detail", args=[self.week.pk]))

    def test_reordered_lines_match_by_allocation_id(self):
        from copy import deepcopy
        from types import SimpleNamespace
        extra = _make_confirmed_week(self.engagement, dt.date(2026, 3, 9))
        other = create_draft(self.customer)
        alloc = add_allocation(other, extra, {self.rate: Decimal("40")})
        from .invoice_documents import build_snapshot
        before = build_snapshot(self.invoice)
        before["service_lines"].extend(build_snapshot(other)["service_lines"])
        after = deepcopy(before)
        after["service_lines"][0]["hours"] = "38"
        after["service_lines"][1]["hours"] = "35"
        after["service_lines"].reverse()
        revision = SimpleNamespace(invoice=self.invoice, before_snapshot=before, proposed_snapshot=after)
        rows = resolve_revision_work_links(revision)
        self.assertEqual([Decimal(row["after_hours"]) for row in rows], [Decimal("38"), Decimal("35")])
        self.assertEqual(rows[0]["url"], reverse("workweek_detail", args=[self.week.pk]))
        self.assertIsNone(rows[1]["url"])  # Foreign allocation cannot gain a source link.

    def test_anonymous_review_redirects(self):
        """Revision review requires login."""
        revision = self._stage_correction("38")
        self.client.logout()
        response = self.client.get(reverse("invoice_revision_review", args=[revision.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response.url)

    def test_strong_40_to_38_source_baseline(self):
        """Source baseline 40, adjustment -2, effective 38, retained original PDF snapshot 40."""
        revision = self._stage_correction("38")
        self.client.post(reverse("invoice_revision_review", args=[revision.pk]), {"action": "confirm"})
        self.week.refresh_from_db()
        self.alloc.refresh_from_db()
        self.invoice.refresh_from_db()
        # Source baseline is 40
        self.assertEqual(self.week.baseline_hours, Decimal("40"))
        self.assertEqual(self.week.adjustment_total, Decimal("-2"))
        self.assertEqual(self.week.effective_hours, Decimal("38"))
        # Effective hours on invoice is 38
        v2 = self.invoice.pdf_versions.get(version=2)
        self.assertEqual(Decimal(v2.snapshot["service_lines"][0]["hours"]), Decimal("38.00"))
        # Retained original PDF snapshot is 40
        v1 = self.invoice.pdf_versions.get(version=1)
        self.assertEqual(Decimal(v1.snapshot["service_lines"][0]["hours"]), Decimal("40.00"))


class HistoricalReplacementWorkLinkTest(TestCase):
    """Historical original/replacement remain distinguishable."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        setting = override_settings(DATA_DIR=Path(tmp.name))
        setting.enable()
        self.addCleanup(setting.disable)
        business, self.customer, _, self.engagement, self.rate = _make_base()
        self.client.force_login(_make_owner())
        self.week = _make_confirmed_week(self.engagement, dt.date(2026, 3, 2), hours=Decimal("40"))
        self.invoice = create_draft(self.customer)
        self.alloc = add_allocation(self.invoice, self.week, {self.rate: Decimal("40")})
        finalize_invoice(self.invoice, dt.date(2026, 10, 15))

    def test_historical_snapshot_preserved_not_live(self):
        """After real correction changes live source, old snapshot retains original hours."""
        from .corrections import record_retraction, create_replacement
        from .finalize import mark_submitted
        mark_submitted(self.invoice, "Synthetic submission")
        record_retraction(self.invoice, dt.datetime.now(dt.timezone.utc), "Test retraction")
        replacement = create_replacement(self.invoice, dt.date(2026, 10, 15))
        # Apply a correction on replacement to change live source hours
        form = RevisionForm(replacement)
        data = {name: (form[name].value() or "") for name in form.fields}
        data.update(unsent_confirmed="on", reason="Reduce hours")
        repl_alloc = replacement.allocations.first()
        data[f"correction_day_{repl_alloc.pk}"] = "undated"
        data[f"hours_{repl_alloc.pk}_{self.rate.pk}"] = "38"
        self.client.post(reverse("invoice_revision_edit", args=[replacement.pk]), data)
        repl_revision = InvoiceRevision.objects.get(invoice=replacement, status="pending")
        self.client.post(reverse("invoice_revision_review", args=[repl_revision.pk]), {"action": "confirm"})
        self.week.refresh_from_db()
        self.alloc.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("38"))
        self.assertFalse(self.alloc.is_active)
        # Original snapshot retains 40 while the live source is now 38
        self.assertEqual(Decimal(self.invoice.document_snapshot["service_lines"][0]["hours"]), Decimal("40.00"))
        links = resolve_work_links(self.invoice, self.invoice.document_snapshot)
        self.assertEqual(Decimal(links[0]["hours"]), Decimal("40.00"))
        self.assertEqual(links[0]["url"], reverse("workweek_detail", args=[self.week.pk]))
