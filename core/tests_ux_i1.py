"""UX-I1 focused render tests: invoice list relationship + inline history disclosure.

Controlling document: M2_M3_UX_INVOICE_HISTORY.md. Synthetic, isolated data only
(temp test DB via the Django test runner; the live/demo book is never touched).
These tests exercise the changed interface (relationship text, native disclosure,
bounded facts, "No reason recorded", correction-reason separation, query bound).
Codex owns the integrated regression run.
"""

import datetime
import tempfile
from pathlib import Path

from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from .corrections import create_replacement, record_retraction
from .finalize import finalize_invoice, mark_submitted
from .invoice_history import build_invoice_history
from .invoices import add_allocation, create_draft
from .models import (
    Business,
    Client,
    EffectiveRate,
    Engagement,
    FundedCorrectionProposal,
    FUNDED_CORRECTION_CONFIRMED,
    InvoiceRevision,
    Invoice,
    PurchaseAllocation,
    ReimbursablePurchase,
    RetractionRepairAudit,
    Service,
    WorkWeek,
    WORK_WEEK_CONFIRMED,
)


def _make_base():
    Business.objects.get_or_create(name="Test Co")
    client = Client.objects.create(name="Acme Corp")
    service = Service.objects.create(name="IT Support")
    engagement = Engagement.objects.create(
        client=client, service=service,
        description="IT Support Retainer", expected_weekly_hours=10,
    )
    EffectiveRate.objects.create(
        engagement=engagement,
        effective_from=datetime.date(2026, 1, 1),
        hourly_cents=10000,
    )
    return client, engagement


def _make_confirmed_week(engagement, start):
    return WorkWeek.objects.create(
        engagement=engagement,
        service_start_date=start,
        service_end_date=start + datetime.timedelta(days=4),
        baseline_hours=40,
        status=WORK_WEEK_CONFIRMED,
        confirmed_at=datetime.datetime(2026, 3, 1, 12, 0, tzinfo=datetime.timezone.utc),
    )


def _issued_submitted(client, engagement, week_start):
    week = _make_confirmed_week(engagement, week_start)
    draft = create_draft(client)
    add_allocation(draft, week)
    invoice = finalize_invoice(draft, week_start + datetime.timedelta(days=15))
    mark_submitted(invoice, "SUB-REF")
    invoice.refresh_from_db()
    return invoice


class InvoiceHistoryRenderTest(TestCase):
    def setUp(self):
        # PDF-producing finalize runs under an isolated temporary DATA_DIR so no
        # test ever writes to the default data directory or named owner books.
        tmp = tempfile.TemporaryDirectory(prefix="ux-i1-")
        self.addCleanup(tmp.cleanup)
        settings = override_settings(DATA_DIR=Path(tmp.name))
        settings.enable()
        self.addCleanup(settings.disable)

        self.client_user = User.objects.create_user("owner", "o@example.com", "test-password-12345")
        self.client.login(username="owner", password="test-password-12345")
        self.acme, self.engagement = _make_base()

    def _get(self):
        response = self.client.get(reverse("invoice_draft_list"))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_replacement_chain_bidirectional_and_draft_label(self):
        original = _issued_submitted(self.acme, self.engagement, datetime.date(2026, 3, 2))
        record_retraction(original, timezone.now(), "EXT-9")
        replacement = create_replacement(original, datetime.date(2026, 3, 20))
        original.refresh_from_db()

        self.assertIsNone(replacement.number)  # never invent an issued number

        content = self._get()
        # Collapsed relationship text, both directions.
        self.assertIn("Replaced by", content)
        self.assertIn("draft (unissued)", content)  # successor labeled draft, no number
        self.assertIn("Replaces", content)
        self.assertIn(original.number, content)
        # Disclosure present (native details/summary).
        self.assertIn("Details &amp; history", content)
        # Invoice column never shows a bare DB pk for the unissued draft.
        self.assertIn("Unissued draft", content)

    def test_no_replacement_yet(self):
        original = _issued_submitted(self.acme, self.engagement, datetime.date(2026, 3, 2))
        record_retraction(original, timezone.now(), "EXT-9")
        content = self._get()
        self.assertIn("No replacement yet", content)

    def test_no_reason_recorded_and_reference_is_not_a_reason(self):
        original = _issued_submitted(self.acme, self.engagement, datetime.date(2026, 3, 2))
        record_retraction(original, timezone.now(), "EXT-9")
        original.refresh_from_db()
        content = self._get()
        self.assertIn("No reason recorded", content)
        self.assertIn("EXT-9", content)  # reference shown as a distinct fact
        # The auto-generated operational note (Invoice.correction_reason) is not dumped.
        self.assertNotIn("External retraction recorded", content)

    def test_correction_reason_from_revision_is_separate(self):
        invoice = finalize_invoice(
            _alloc_draft(self.acme, self.engagement, datetime.date(2026, 3, 2)),
            datetime.date(2026, 3, 17),
        )
        InvoiceRevision.objects.create(
            invoice=invoice, status="applied", base_signature="0" * 64,
            proposed_snapshot={}, before_snapshot={},
            reason="Hours were overstated", actor="owner",
        )
        content = self._get()
        self.assertIn("Hours were overstated", content)
        self.assertIn("separate from the withdrawal reason", content)
        self.assertIn("No reason recorded", content)  # withdrawal reason stays distinct

    def test_retraction_repair_reason_is_not_the_withdrawal_reason(self):
        original = _issued_submitted(self.acme, self.engagement, datetime.date(2026, 3, 2))
        record_retraction(original, timezone.now(), "EXT-9")
        RetractionRepairAudit.objects.create(
            invoice=original,
            original_retracted_at=timezone.now() - datetime.timedelta(days=1),
            original_reference="EXT-OLD",
            corrected_retracted_at=timezone.now(),
            corrected_reference="EXT-9",
            reason="Evidence date was out of order",
            actor="owner",
        )
        content = self._get()
        self.assertIn("Evidence date was out of order", content)  # audit shown distinctly
        self.assertIn("No reason recorded", content)  # not used as the withdrawal reason

    def test_purchase_only_issued_reports_no_service_weeks_not_draft(self):
        invoice = _purchase_only_issued(self.acme)
        bundle = build_invoice_history(invoice)
        self.assertTrue(bundle["issued"])
        self.assertTrue(bundle["has_snapshot"])           # snapshot exists
        self.assertFalse(bundle["work_history_omitted"])  # issued, not a draft
        self.assertEqual(bundle["work_links"], [])        # snapshot has no service lines

        content = self._get()
        self.assertIn("No service weeks on this invoice.", content)
        self.assertNotIn("Draft — service weeks", content)  # never labeled as a draft

    def test_unissued_draft_omits_copied_snapshot_work_history(self):
        original = _issued_submitted(self.acme, self.engagement, datetime.date(2026, 3, 2))
        record_retraction(original, timezone.now(), "EXT-9")
        replacement = create_replacement(original, datetime.date(2026, 3, 20))
        replacement.refresh_from_db()

        # The draft inherited the original's snapshot, but its work history is
        # omitted until issuance — the copied lines/links are not presented as its own.
        bundle = build_invoice_history(replacement)
        self.assertFalse(bundle["issued"])
        self.assertTrue(bundle["has_snapshot"])           # inherited snapshot present
        self.assertTrue(bundle["work_history_omitted"])   # omitted until issued
        self.assertEqual(bundle["work_links"], [])

        content = self._get()
        self.assertIn(
            "Draft — service weeks and work links appear after this invoice is issued.",
            content,
        )

    def test_funded_correction_reason_is_distinct_from_withdrawal(self):
        original = _issued_submitted(self.acme, self.engagement, datetime.date(2026, 3, 2))
        record_retraction(original, timezone.now(), "EXT-9")
        replacement = create_replacement(original, datetime.date(2026, 3, 20))
        FundedCorrectionProposal.objects.create(
            original=original, replacement=replacement,
            status=FUNDED_CORRECTION_CONFIRMED,
            reason="Applied funding exceeded the corrected total",
            request_id="req-ux-i1-funded", actor="owner",
            funding_signature="0" * 64, content_signature="0" * 64,
        )
        original.refresh_from_db()
        replacement.refresh_from_db()

        # Both the original (original link) and the replacement (replacement link)
        # carry the same confirmed proposal reason; the withdrawal reason stays
        # unrecorded and distinct.
        for invoice in (original, replacement):
            bundle = build_invoice_history(invoice)
            self.assertIsNotNone(bundle["funded_correction_reason"])
            self.assertEqual(bundle["funded_correction_reason"]["state"], "confirmed")
            self.assertIsNone(bundle["withdrawal_reason"])

        content = self._get()
        self.assertIn("Applied funding exceeded the corrected total", content)
        self.assertIn("Funded correction reason", content)
        self.assertIn("No reason recorded", content)  # withdrawal reason stays distinct

    def test_query_count_is_bounded_not_per_row(self):
        finalize_invoice(
            _alloc_draft(self.acme, self.engagement, datetime.date(2026, 3, 2)),
            datetime.date(2026, 3, 17),
        )
        with CaptureQueriesContext(connection) as ctx_one:
            self._get()
        one = len(ctx_one.captured_queries)

        # Add several more invoices with PDFs and a retraction chain.
        for offset in (7, 14):
            inv = _issued_submitted(self.acme, self.engagement, datetime.date(2026, 3, 2) + datetime.timedelta(weeks=offset))
            record_retraction(inv, timezone.now(), f"EXT-{offset}")
            create_replacement(inv, datetime.date(2026, 4, 1))
        with CaptureQueriesContext(connection) as ctx_many:
            self._get()
        many = len(ctx_many.captured_queries)

        # Bounded prefetch: the query count does not grow with the number of rows.
        self.assertEqual(one, many)


def _alloc_draft(client, engagement, week_start):
    week = _make_confirmed_week(engagement, week_start)
    draft = create_draft(client)
    add_allocation(draft, week)
    return draft


def _purchase_only_issued(client):
    draft = create_draft(client)
    purchase = ReimbursablePurchase.objects.create(
        client=client, purchase_date=datetime.date(2026, 3, 2),
        description="Parts", amount_cents=12500,
    )
    PurchaseAllocation.objects.create(
        invoice=draft, purchase=purchase, amount_cents_snapshot=12500,
    )
    invoice = finalize_invoice(draft, datetime.date(2026, 3, 17))
    invoice.refresh_from_db()
    return invoice
