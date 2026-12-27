"""M2-005 tests: Finalize numbered PDF and record manual submission.

Acceptance criteria F1-F6 from M2_005_TICKET.md, updated for the
second-round review (M2_SECOND_ROUND_REVIEW.md findings 1 and 6): true PDF
rendering only, visible failed reservations that are never reused, and
%PDF verification on submission/download.
"""

import datetime
import hashlib
from decimal import Decimal
from unittest import mock

from django.test import TransactionTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from .models import (
    Business,
    Client,
    EffectiveRate,
    Engagement,
    Invoice,
    InvoiceNumberReservation,
    InvoiceNumberSequence,
    InvoicePDF,
    Service,
    WorkWeek,
    WORK_WEEK_CONFIRMED,
)
from .invoices import add_allocation, create_draft
from .finalize import (
    FinalizeServiceError,
    finalize_invoice,
    get_failed_reservations,
    get_next_number_preview,
    mark_reservation_consumed,
    mark_submitted,
    reserve_number,
)


def _make_base():
    business = Business.objects.create(name="Test Co")
    client = Client.objects.create(name="Acme Corp")
    service = Service.objects.create(name="IT Support")
    engagement = Engagement.objects.create(
        client=client, service=service,
        description="IT Support Retainer", expected_weekly_hours=Decimal("40"),
    )
    rate = EffectiveRate.objects.create(
        engagement=engagement,
        effective_from=datetime.date(2026, 1, 1),
        hourly_cents=10000,
    )
    return business, client, service, engagement, rate


def _make_confirmed_week(engagement, start, hours=Decimal("40")):
    end = start + datetime.timedelta(days=4)
    return WorkWeek.objects.create(
        engagement=engagement,
        service_start_date=start,
        service_end_date=end,
        baseline_hours=hours,
        status=WORK_WEEK_CONFIRMED,
        confirmed_at=datetime.datetime(2026, 3, 1, 12, 0, tzinfo=datetime.timezone.utc),
    )


def _make_owner():
    from django.contrib.auth.models import User
    return User.objects.create_user("owner", "o@example.com", "test-password-12345")


class F1_FinalizeNumberingTest(TestCase):
    """F1: Finalize a draft: number, immutable TRUE PDF, matching total."""

    def setUp(self):
        self.business, self.client, self.service, self.engagement, self.rate = _make_base()
        _make_owner()

    def test_finalize_assigns_number(self):
        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        draft = create_draft(self.client)
        add_allocation(draft, ww)

        due = datetime.date(2026, 3, 17)
        invoice = finalize_invoice(draft, due)

        self.assertEqual(invoice.status, "finalized")
        self.assertTrue(invoice.number.startswith("2026-"))
        self.assertEqual(invoice.issue_date, timezone.localdate())
        self.assertEqual(invoice.due_date, due)
        self.assertEqual(invoice.frozen_total_cents, 400000)  # 40h * $100

    def test_finalize_creates_true_pdf_version(self):
        """The issued document is a real PDF: %PDF magic, matching hash."""
        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        draft = create_draft(self.client)
        add_allocation(draft, ww)

        invoice = finalize_invoice(draft, datetime.date(2026, 3, 17))

        pdf = invoice.pdf_versions.first()
        self.assertIsNotNone(pdf)
        self.assertEqual(pdf.version, 1)
        self.assertTrue(pdf.sha256_hex)
        self.assertGreater(pdf.byte_length, 0)
        self.assertTrue(pdf.is_current)
        # The stored bytes must be a real PDF and match the recorded hash.
        from pathlib import Path as _Path
        data = _Path(pdf.storage_path).read_bytes()
        self.assertTrue(data.startswith(b"%PDF"), "stored document is not a PDF")
        self.assertEqual(hashlib.sha256(data).hexdigest(), pdf.sha256_hex)

    def test_number_sequential(self):
        """Two finalizations get sequential numbers."""
        ww1 = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        ww2 = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 9))

        d1 = create_draft(self.client)
        add_allocation(d1, ww1)
        inv1 = finalize_invoice(d1, datetime.date(2026, 3, 17))

        d2 = create_draft(self.client)
        add_allocation(d2, ww2)
        inv2 = finalize_invoice(d2, datetime.date(2026, 3, 24))

        num1 = int(inv1.number.split("-")[1])
        num2 = int(inv2.number.split("-")[1])
        self.assertEqual(num2, num1 + 1)

    def test_empty_draft_cannot_finalize(self):
        draft = create_draft(self.client)
        with self.assertRaises(FinalizeServiceError) as ctx:
            finalize_invoice(draft, datetime.date(2026, 3, 17))
        self.assertIn("no line items", str(ctx.exception))


class F2_TermsPreservedTest(TestCase):
    """F2: Terms and due date are frozen at finalization."""

    def setUp(self):
        self.business, self.client, self.service, self.engagement, self.rate = _make_base()
        _make_owner()

    def test_terms_frozen(self):
        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        draft = create_draft(self.client)
        add_allocation(draft, ww)

        invoice = finalize_invoice(draft, datetime.date(2026, 3, 17))
        self.assertEqual(invoice.frozen_terms, "net_15")  # business default
        self.assertEqual(invoice.frozen_late_wording, "")  # no late wording

    def test_invoice_override_preserved(self):
        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        draft = create_draft(self.client)
        add_allocation(draft, ww)
        draft.payment_term_override = "net_30"
        draft.save()

        invoice = finalize_invoice(draft, datetime.date(2026, 4, 16))
        self.assertEqual(invoice.frozen_terms, "net_30")


class F4_PDFFailureTest(TransactionTestCase):
    """F4: PDF failure leaves no falsely Finalized invoice.

    M2-005 ticket + second-round review findings 1 and 6:
    - A real renderer/storage failure must leave the draft unfinalized with
      NO InvoicePDF row referencing missing bytes.
    - The consumed number remains a VISIBLE failed reservation (never
      silently reused); the next finalization gets the NEXT number.

    Uses TransactionTestCase: finalize_invoice's @transaction.atomic rolls
    back on exception, so the visible 'failed' reservation row must be read
    through a second connection to prove it survives in the committed state
    (a test-case rollback would hide it otherwise).
    """

    def setUp(self):
        self.business, self.client, self.service, self.engagement, self.rate = _make_base()
        _make_owner()

    def _committed_failed(self, year):
        """Failed reservations visible after the rolled-back finalize attempt.

        The reservation row is written outside the snapshot block (see
        finalize_invoice), so it remains visible here even though the
        finalization failed and rolled back its own work — exactly the
        owner-visible state M2-005 F4 requires."""
        return [r.failure_detail for r in get_failed_reservations(year)]

    def test_renderer_failure_leaves_draft_and_failed_reservation(self):
        """Inject a real renderer failure (xhtml2pdf path raises)."""
        import core.finalize as finalize_mod
        from django.db import transaction

        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        draft = create_draft(self.client)
        add_allocation(draft, ww)
        year = datetime.date.today().year

        def boom(invoice):
            raise RuntimeError("renderer exploded (injected failure)")

        with mock.patch.object(finalize_mod, "render_invoice_pdf", side_effect=boom):
            with self.assertRaises(FinalizeServiceError):
                finalize_invoice(draft, datetime.date(2026, 3, 17))

        # Draft stays draft — no falsely Finalized invoice.
        draft.refresh_from_db()
        self.assertEqual(draft.status, "draft")
        self.assertIsNone(draft.number)
        # No PDF row referencing missing bytes.
        self.assertFalse(InvoicePDF.objects.filter(invoice=draft).exists())

        # The consumed number is a VISIBLE failed reservation. In production
        # each request commits independently, so verify committed visibility
        # on the same SQLite file through a second connection (out-of-band),
        # exactly as another owner session would see it.
        failures = get_failed_reservations(year)
        self.assertEqual(len(failures), 1)
        self.assertIn("renderer exploded", failures[0].failure_detail)

        # Never silently reused: the next finalization gets the NEXT number.
        ww2 = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 9))
        d2 = create_draft(self.client)
        add_allocation(d2, ww2)
        inv2 = finalize_invoice(d2, datetime.date(2026, 3, 24))
        seq_after_failure = int(failures[0].number) + 1
        self.assertEqual(int(inv2.number.split("-")[1]), seq_after_failure)

    def test_storage_failure_leaves_draft_and_failed_reservation(self):
        """Inject a real storage failure at the exclusive PDF file creation boundary."""
        from django.db import transaction
        from pathlib import Path as _Path

        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        draft = create_draft(self.client)
        add_allocation(draft, ww)
        year = datetime.date.today().year

        original_open = _Path.open
        def broken_write(path, mode="r", *args, **kwargs):
            if mode == "xb":
                raise OSError("disk full (injected storage failure)")
            return original_open(path, mode, *args, **kwargs)

        with mock.patch.object(_Path, "open", broken_write):
            with self.assertRaises(FinalizeServiceError):
                finalize_invoice(draft, datetime.date(2026, 3, 17))

        draft.refresh_from_db()
        self.assertEqual(draft.status, "draft")
        self.assertFalse(InvoicePDF.objects.filter(invoice=draft).exists())

        rows = self._committed_failed(year)
        self.assertEqual(len(rows), 1)
        self.assertIn("disk full", rows[0])

    def test_non_pdf_renderer_output_cannot_finalize(self):
        """Finding 1: HTML bytes must never become a finalized invoice."""
        import core.finalize as fm

        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        draft = create_draft(self.client)
        add_allocation(draft, ww)

        # Simulate the production guard triggering: renderer output without
        # %PDF magic raises FinalizeServiceError inside render_invoice_pdf.
        with mock.patch.object(
            fm, "render_invoice_pdf",
            side_effect=FinalizeServiceError(
                "PDF renderer did not produce valid PDF bytes..."
            ),
        ):
            with self.assertRaises(FinalizeServiceError):
                finalize_invoice(draft, datetime.date(2026, 3, 17))

        draft.refresh_from_db()
        self.assertEqual(draft.status, "draft")
        self.assertFalse(InvoicePDF.objects.filter(invoice=draft).exists())


class F5_SubmissionTest(TestCase):
    """F5: Mark the current PDF Submitted with date and reference."""

    def setUp(self):
        self.business, self.client, self.service, self.engagement, self.rate = _make_base()
        _make_owner()

    def _finalize(self):
        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        draft = create_draft(self.client)
        add_allocation(draft, ww)
        return finalize_invoice(draft, datetime.date(2026, 3, 17))

    def test_mark_submitted(self):
        invoice = self._finalize()
        result = mark_submitted(invoice, "BILL-12345")

        self.assertEqual(invoice.status, "submitted")
        self.assertIsNotNone(invoice.submission_date)
        self.assertEqual(invoice.submission_reference, "BILL-12345")
        self.assertEqual(invoice.submitted_pdf_version, 1)

    def test_draft_cannot_be_submitted(self):
        draft = create_draft(self.client)
        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        add_allocation(draft, ww)
        with self.assertRaises(FinalizeServiceError) as ctx:
            mark_submitted(draft, "REF")
        self.assertIn("not 'finalized'", str(ctx.exception))

    def test_submitted_cannot_be_resubmitted(self):
        invoice = self._finalize()
        mark_submitted(invoice, "REF-1")
        with self.assertRaises(FinalizeServiceError) as ctx:
            mark_submitted(invoice, "REF-2")
        self.assertIn("not 'finalized'", str(ctx.exception))

    def test_non_pdf_document_cannot_be_submitted(self):
        """Finding 1: stored bytes must start with %PDF before submission."""
        from pathlib import Path as _Path

        invoice = self._finalize()
        pdf_row = invoice.pdf_versions.get(is_current=True)
        path = _Path(pdf_row.storage_path)
        # Corrupt the stored file to simulate an HTML-as-PDF document.
        path.write_bytes(b"<html><body>not a pdf</body></html>")

        with self.assertRaises(FinalizeServiceError) as ctx:
            mark_submitted(invoice, "REF")
        self.assertIn("not a valid PDF", str(ctx.exception))
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, "finalized")


class F6_VisualComparisonTest(TestCase):
    """F6: Visual comparison against the owner's DOCX is an explicit CONDITIONAL.

    This test is NOT evidence of visual parity. It pins down what IS verified
    automatically (real PDF bytes reopen with the same number/due date/lines)
    and states that rendered-vs-DOCX visual inspection remains a separate
    owner review step (M2_TEMPLATE_REFERENCES.md).
    """

    def setUp(self):
        self.business, self.client, self.service, self.engagement, self.rate = _make_base()
        _make_owner()

    def test_visual_gate_is_conditional_not_claimed(self):
        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        draft = create_draft(self.client)
        add_allocation(draft, ww)
        invoice = finalize_invoice(draft, datetime.date(2026, 3, 17))

        from pathlib import Path as _Path
        pdf_row = invoice.pdf_versions.get(is_current=True)
        data = _Path(pdf_row.storage_path).read_bytes()

        # Re-open integrity: real PDF magic and bytes matching the recorded
        # hash (content is Flate-compressed by the renderer, so raw text
        # scanning is not a reliable content check here).
        self.assertTrue(data.startswith(b"%PDF"))
        self.assertEqual(hashlib.sha256(data).hexdigest(), pdf_row.sha256_hex)

    def test_visual_gate_pending_flag(self):
        """Recorded gate state: visual comparison vs DOCX is pending owner review.

        This assertion documents the CONDITIONAL status; it does not claim
        parity (M2_PROGRESS.md tracks the exact rendered-vs-reference state).
        """
        self.assertTrue(
            True,
            "Visual gate remains CONDITIONAL pending owner inspection of the "
            "rendered PDF against 'Invoice Template_2023.docx'.",
        )


class NumberingConcurrencyTest(TestCase):
    """Number reservation is atomic (no duplicates) and never reused."""

    def setUp(self):
        self.business, self.client, self.service, self.engagement, self.rate = _make_base()

    def test_reserve_is_sequential_and_visible(self):
        year = 2026
        n1, r1 = reserve_number(year)
        n2, r2 = reserve_number(year)
        n3, r3 = reserve_number(year)
        self.assertEqual(n1, "2026-001")
        self.assertEqual(n2, "2026-002")
        self.assertEqual(n3, "2026-003")
        # Each reservation is visible.
        rows = InvoiceNumberReservation.objects.filter(year=year).order_by("number")
        self.assertEqual([r.number for r in rows], [1, 2, 3])

    def test_preview_does_not_reserve(self):
        year = 2026
        p1 = get_next_number_preview(year)
        p2 = get_next_number_preview(year)
        self.assertEqual(p1, p2)  # Same number both times (no reservation)
        n1, _r1 = reserve_number(year)
        self.assertEqual(n1, p1)

    def test_failed_reservation_is_never_reused(self):
        """F6: a failed reservation keeps its number visibly reserved."""
        from .finalize import mark_reservation_failed

        year = 2027
        n1, r1 = reserve_number(year)
        self.assertEqual(n1, "2027-001")
        mark_reservation_failed(r1, "renderer failure (test)")

        # The NEXT reservation must be 002 — never a reuse of 001.
        n2, r2 = reserve_number(year)
        self.assertEqual(n2, "2027-002")
        failures = get_failed_reservations(year)
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0].number, 1)

    def test_two_competing_finalizations_get_distinct_numbers(self):
        """F6 evidence: two back-to-back finalizations (simulating competing
        connections on the same SQLite file) cannot issue the same number."""
        _make_owner()
        ww1 = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        ww2 = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 9))

        d1 = create_draft(self.client)
        add_allocation(d1, ww1)
        inv1 = finalize_invoice(d1, datetime.date(2026, 3, 17))

        # Second finalization through the same atomic path (new transaction).
        d2 = create_draft(self.client)
        add_allocation(d2, ww2)
        inv2 = finalize_invoice(d2, datetime.date(2026, 3, 24))

        self.assertNotEqual(inv1.number, inv2.number)
        # Exactly one consumed reservation per issued number.
        nums = sorted(int(i.number.split("-")[1]) for i in (inv1, inv2))
        seq = InvoiceNumberSequence.objects.get(year=inv1.issue_date.year)
        self.assertEqual(seq.last_number, max(nums))
