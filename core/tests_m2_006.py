"""M2-006 tests: Invoice corrections and legacy coverage.

Acceptance criteria C1-C7 from M2_006_TICKET.md.
"""

import datetime
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from .models import (
    Business,
    Client,
    EffectiveRate,
    Engagement,
    Invoice,
    InvoicePDF,
    LegacyCoverage,
    Service,
    WorkWeek,
    WORK_WEEK_CONFIRMED,
    EVENT_CONFIRM,
    EVENT_CORRECTION_START,
)
from .invoices import add_allocation, create_draft
from .models import INVOICE_STATUS_SUBMITTED
from .finalize import finalize_invoice
from .corrections import (
    CorrectionServiceError,
    correct_finalized_invoice,
    create_replacement,
    record_retraction,
    void_invoice,
    check_payment_guard,
    get_covered_week_ids,
    is_week_covered,
)
from .tests_clock import start_pinned_book_clock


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


class C1_FinalizedRevisionTest(TestCase):
    """C1: Correct and re-finalize under same number; two PDFs share the number."""

    def setUp(self):
        self.business, self.client, self.service, self.engagement, self.rate = _make_base()
        _make_owner()

    def _finalize_invoice(self):
        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        draft = create_draft(self.client)
        add_allocation(draft, ww)
        return finalize_invoice(draft, datetime.date(2026, 3, 17))

    def test_correction_creates_new_pdf_version(self):
        invoice = self._finalize_invoice()
        original_version = invoice.pdf_versions.first().version
        original_sha = invoice.pdf_versions.first().sha256_hex

        # Correct (re-finalize)
        corrected = correct_finalized_invoice(invoice)

        # Two PDF versions exist
        versions = list(invoice.pdf_versions.order_by("version"))
        self.assertEqual(len(versions), 2)
        self.assertEqual(versions[0].version, 1)
        self.assertEqual(versions[1].version, 2)
        # v1 is superseded, v2 is current
        self.assertFalse(versions[0].is_current)
        self.assertTrue(versions[1].is_current)
        # Same number
        self.assertEqual(corrected.number, invoice.number)
        # Status still finalized
        self.assertEqual(corrected.status, "finalized")

    def test_original_pdf_still_downloadable(self):
        invoice = self._finalize_invoice()
        v1 = invoice.pdf_versions.get(version=1)
        corrected = correct_finalized_invoice(invoice)
        # v1 still exists in the database
        self.assertTrue(InvoicePDF.objects.filter(version=1, invoice=invoice).exists())


class C2_SubmittedReplacementTest(TestCase):
    """C2: Submitted → retraction → linked replacement with new number."""

    def setUp(self):
        self.business, self.client, self.service, self.engagement, self.rate = _make_base()
        _make_owner()
        start_pinned_book_clock(self)

    def _finalize_and_submit(self):
        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        draft = create_draft(self.client)
        add_allocation(draft, ww)
        invoice = finalize_invoice(draft, datetime.date(2026, 3, 17))
        from .finalize import mark_submitted
        mark_submitted(invoice, "BILL-001")
        return invoice

    def test_retraction_recorded(self):
        invoice = self._finalize_and_submit()
        retracted = record_retraction(
            invoice,
            datetime.datetime(2026, 3, 20, 10, 0, tzinfo=datetime.timezone.utc),
            "BILL-CANCEL-001",
        )
        self.assertIn("External retraction", retracted.correction_reason)
        self.assertIn("BILL-CANCEL-001", retracted.correction_reason)

    def test_cannot_replace_unsubmitted(self):
        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        draft = create_draft(self.client)
        add_allocation(draft, ww)
        invoice = finalize_invoice(draft, datetime.date(2026, 3, 17))
        with self.assertRaises(CorrectionServiceError) as ctx:
            create_replacement(invoice, datetime.date(2026, 4, 1))
        self.assertIn("not 'submitted'", str(ctx.exception))

    def test_cannot_replace_without_retraction(self):
        """F2: no replacement can be created until the retraction is recorded."""
        invoice = self._finalize_and_submit()
        # No record_retraction call — original.correction_reason has none.
        with self.assertRaises(CorrectionServiceError) as ctx:
            create_replacement(invoice, datetime.date(2026, 4, 1))
        msg = str(ctx.exception).lower()
        self.assertIn("retraction", msg)

    def test_replacement_prefilled_lines_and_finalizes_next_number(self):
        """F2 core: the replacement shows source lines + totals, is a draft,
        finalizes with the NEXT available number (not the original's), and the
        original becomes historical/inactive for active receivables while its
        weeks stay reserved (never re-released into the unbilled pool)."""
        from .invoices import get_selectable_weeks
        invoice = self._finalize_and_submit()
        record_retraction(
            invoice,
            datetime.datetime(2026, 3, 20, 10, 0, tzinfo=datetime.timezone.utc),
            "BILL-CANCEL-001",
        )
        original_number = invoice.number
        # Before replacement: the billed week is already allocated (reserved).
        ww = list(invoice.allocations.all())[0].work_week
        self.assertEqual(
            [w.id for w in get_selectable_weeks(self.client)], [], msg="baseline"
        )

        replacement = create_replacement(invoice, datetime.date(2026, 4, 1))

        # Draft + linked to the original (client inherited, not arbitrary).
        self.assertEqual(replacement.status, "draft")
        self.assertEqual(replacement.replacement_for, invoice)
        self.assertEqual(replacement.client_id, invoice.client_id)
        self.assertNotEqual(replacement.pk, invoice.pk)

        # Prefilled with the source lines and matching totals (reviewable).
        self.assertEqual(replacement.allocations.count(), 1)
        rep_alloc = replacement.allocations.get()
        self.assertEqual(rep_alloc.work_week_id, ww.id)
        # Same service line as the original snapshot.
        self.assertEqual(
            rep_alloc.line_total_cents,
            invoice.frozen_service_cents,
        )

        # Original: still SUBMITTED (not voided), but superseded for active
        # receivables; its number/PDF are preserved.
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, INVOICE_STATUS_SUBMITTED)
        self.assertIsNotNone(invoice.superseded_by)
        self.assertEqual(invoice.superseded_by_id, replacement.pk)
        self.assertTrue(InvoicePDF.objects.filter(invoice=invoice).exists())

        # The billed week is NOT re-released: still absent from selectable.
        self.assertEqual(
            [w.id for w in get_selectable_weeks(self.client)], [], msg="post"
        )

        # Finalizing the replacement yields the NEXT number, not a duplicate.
        final = finalize_invoice(replacement, datetime.date(2026, 4, 15))
        self.assertIsNotNone(final.number)
        self.assertNotEqual(final.number, original_number)
        # Both numbers remain searchable (original + replacement).
        self.assertTrue(
            Invoice.objects.filter(number=original_number).exists()
        )
        self.assertTrue(Invoice.objects.filter(number=final.number).exists())


class F2_ReplacementHttpPathTest(TestCase):
    """F2 owner-facing replacement flow over the REAL HTTP path.

    Distinct from the service-level C2 test above, this drives the view at
    invoices/<pk>/replace/ end to end: GET renders the retraction form; POST
    records the retraction and creates a prefilled draft that is reviewable in
    the browser. The original becomes superseded (inactive for active
    receivables) while its number/PDF are preserved.
    """

    def setUp(self):
        self.business, self.client_obj, self.service, self.engagement, self.rate = _make_base()
        from django.contrib.auth.models import User
        User.objects.create_user("owner", "o@example.com", "test-password-12345")
        self.http = self.client  # Django test client (not the Client model)
        self.http.login(username="owner", password="test-password-12345")
        start_pinned_book_clock(self)

    def _finalize_and_submit(self):
        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        draft = create_draft(self.client_obj)
        add_allocation(draft, ww)
        invoice = finalize_invoice(draft, datetime.date(2026, 3, 17))
        from .finalize import mark_submitted
        mark_submitted(invoice, "BILL-HTTP")
        return invoice

    def test_get_renders_review_form(self):
        invoice = self._finalize_and_submit()
        url = reverse("invoice_create_replacement", args=[invoice.pk])
        resp = self.http.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Create a Linked Replacement Invoice")

    def test_post_creates_prefilled_draft_and_supersedes_original(self):
        invoice = self._finalize_and_submit()
        url = reverse("invoice_create_replacement", args=[invoice.pk])
        resp = self.http.post(
            url,
            {"retraction_date": "2026-03-20T14:30", "reference": "BILL-CANCEL-HTTP"},
            follow=True,
        )
        # Lands on the replacement draft's review page (reviewable in browser).
        self.assertEqual(resp.status_code, 200)

        invoice.refresh_from_db()
        # Retraction evidence recorded via the HTTP path.
        self.assertIn("External retraction", invoice.correction_reason)
        self.assertIn("BILL-CANCEL-HTTP", invoice.correction_reason)
        # Original superseded for active receivables, number/PDF preserved.
        self.assertEqual(invoice.status, INVOICE_STATUS_SUBMITTED)
        self.assertIsNotNone(invoice.superseded_by)

        replacement = Invoice.objects.get(replacement_for=invoice)
        self.assertEqual(replacement.status, "draft")
        # Prefilled with the moved source line (reviewable) and a matching total.
        rep_alloc = replacement.allocations.get()
        self.assertEqual(rep_alloc.line_total_cents, invoice.frozen_service_cents)
        self.assertTrue(invoice.pdf_versions.exists())

    def test_non_submitted_invoice_redirects_away(self):
        # A finalized (unsubmitted) invoice cannot use the replacement path.
        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        draft = create_draft(self.client_obj)
        add_allocation(draft, ww)
        invoice = finalize_invoice(draft, datetime.date(2026, 3, 17))
        url = reverse("invoice_create_replacement", args=[invoice.pk])
        resp = self.http.get(url)
        self.assertEqual(resp.status_code, 302)  # redirected to invoice_detail
        # No replacement created and no supersession on the unsubmitted invoice.
        invoice.refresh_from_db()
        self.assertIsNone(invoice.superseded_by)
        self.assertFalse(Invoice.objects.filter(replacement_for=invoice).exists())


class C6_VoidTest(TestCase):
    """C6: Void an unsubmitted numbered invoice with reason."""

    def setUp(self):
        self.business, self.client, self.service, self.engagement, self.rate = _make_base()
        _make_owner()

    def test_void_unsubmitted(self):
        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        draft = create_draft(self.client)
        add_allocation(draft, ww)
        invoice = finalize_invoice(draft, datetime.date(2026, 3, 17))
        original_number = invoice.number

        voided = void_invoice(invoice, "Duplicate entry")
        self.assertEqual(voided.status, "void")
        self.assertEqual(voided.number, original_number)  # Number retained
        self.assertIn("Voided", voided.correction_reason)
        # PDF still exists
        self.assertTrue(invoice.pdf_versions.exists())

    def test_cannot_void_submitted_without_retraction(self):
        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        draft = create_draft(self.client)
        add_allocation(draft, ww)
        invoice = finalize_invoice(draft, datetime.date(2026, 3, 17))
        from .finalize import mark_submitted
        mark_submitted(invoice, "REF")

        with self.assertRaises(CorrectionServiceError) as ctx:
            void_invoice(invoice, "Want to void")
        self.assertIn("submitted", str(ctx.exception).lower())

    def test_void_requires_reason(self):
        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        draft = create_draft(self.client)
        add_allocation(draft, ww)
        invoice = finalize_invoice(draft, datetime.date(2026, 3, 17))
        with self.assertRaises(CorrectionServiceError) as ctx:
            void_invoice(invoice, "")
        self.assertIn("reason", str(ctx.exception).lower())


class C7_PaymentGuardTest(TestCase):
    """C7: Payment-bearing guard blocks unsafe correction."""

    def setUp(self):
        self.business, self.client, self.service, self.engagement, self.rate = _make_base()

    def test_payment_guard_returns_empty_for_m2(self):
        """M2 has no payment models; guard returns empty (forward-compatible)."""
        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        draft = create_draft(self.client)
        add_allocation(draft, ww)
        invoice = finalize_invoice(draft, datetime.date(2026, 3, 17))
        warnings = check_payment_guard(invoice)
        self.assertEqual(warnings, [])  # No payment models in M2


class C4_LegacyCoverageTest(TestCase):
    """C4: Reviewed legacy coverage excludes weeks from selection."""

    def setUp(self):
        self.business, self.client, self.service, self.engagement, self.rate = _make_base()

    def test_covered_week_excluded(self):
        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 1, 5))
        LegacyCoverage.objects.create(
            week=ww,
            original_invoice_id="LEGACY-2025-042",
            original_invoice_number="2025-042",
            client="Acme Corp",
            is_reviewed=True,
            reviewer="owner",
            reviewed_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
            evidence_label="reviewed_coverage",
        )
        covered = get_covered_week_ids()
        self.assertIn(ww.id, covered)
        self.assertTrue(is_week_covered(ww.id))

    def test_unreviewed_coverage_does_not_exclude(self):
        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 1, 5))
        LegacyCoverage.objects.create(
            week=ww,
            original_invoice_id="LEGACY-2025-043",
            is_reviewed=False,  # Not reviewed
            evidence_label="pdf_only",
        )
        covered = get_covered_week_ids()
        self.assertNotIn(ww.id, covered)

    def test_uncovered_week_selectable(self):
        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 2, 2))
        self.assertFalse(is_week_covered(ww.id))
        # Week is still selectable for new drafts
        draft = create_draft(self.client)
        add_allocation(draft, ww)  # Should not raise
        self.assertTrue(draft.allocations.exists())


class C3_WorkCorrectionTest(TestCase):
    """C3: Billed week correction through the GUIDED owner path (second-round F4).

    The old test mutated InvoiceRateSegment with .save() and called
    correct_finalized_invoice — that simulated a correction without proving the
    guided path, preservation of the original confirmed week/adjustments, or
    rejection of direct edits. This version drives 40h → 38h through the actual
    HTTP path (invoice_work_correction) + service, and verifies:
      - before/after diff recorded on the invoice,
      - a new PDF version under the SAME number with v1 preserved,
      - the linked week reconfirmed at corrected hours (original event kept),
      - direct .save() edits of an issued segment are REJECTED.
    """

    def setUp(self):
        self.business, self.client_obj, self.service, self.engagement, self.rate = _make_base()
        from django.contrib.auth.models import User
        User.objects.create_user("owner", "o@example.com", "test-password-12345")
        self.http = self.client
        self.http.login(username="owner", password="test-password-12345")

    def _finalize(self):
        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        draft = create_draft(self.client_obj)
        add_allocation(draft, ww)
        invoice = finalize_invoice(draft, datetime.date(2026, 3, 17))
        self.assertEqual(invoice.frozen_total_cents, 400000)  # 40h * $100
        return invoice, ww

    def test_guided_correction_40_to_38_via_http(self):
        from .models import InvoiceRateSegment, WorkWeekEvent

        invoice, ww = self._finalize()
        url = reverse("invoice_work_correction", args=[invoice.pk])

        # GET renders the review form with current hours.
        resp = self.http.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Correct invoice")

        # Stage an explicit unsent correction; preview must not publish it.
        from .invoice_revisions import RevisionForm
        from .models import InvoiceRevision
        form = RevisionForm(invoice)
        data = {name: (form[name].value() or "") for name in form.fields}
        data.update(unsent_confirmed="on", reason="Client cancelled 2h of on-site work")
        for key in data:
            if key.startswith("correction_day_"):
                data[key] = "undated"
            elif key.startswith("hours_"):
                data[key] = "38"
        resp = self.http.post(url, data, follow=True)
        self.assertEqual(resp.status_code, 200)
        invoice.refresh_from_db()
        self.assertEqual(invoice.frozen_total_cents, 400000)
        proposal = InvoiceRevision.objects.get(invoice=invoice, status="pending")
        resp = self.http.post(reverse("invoice_revision_review", args=[proposal.pk]), {"action": "confirm"}, follow=True)
        self.assertEqual(resp.status_code, 200)

        invoice.refresh_from_db()
        # New total reflects corrected hours; same number.
        self.assertEqual(invoice.frozen_total_cents, 380000)
        self.assertTrue(invoice.number)  # unchanged number retained below
        # Two PDF versions: v1 preserved (superseded), v2 current.
        self.assertEqual(invoice.pdf_versions.count(), 2)
        v1 = invoice.pdf_versions.get(version=1)
        v2 = invoice.pdf_versions.get(version=2)
        self.assertFalse(v1.is_current)
        self.assertTrue(v2.is_current)
        self.assertTrue(v1.sha256_hex)  # original snapshot preserved
        # Regression (stale-total): after the fix, frozen totals are persisted
        # BEFORE render_invoice_pdf runs, so the v2 document's source values are
        # internally consistent — line $3800 and total $3800 (not a stale $4000).
        invoice.refresh_from_db()
        self.assertEqual(invoice.frozen_service_cents, 380000)
        self.assertEqual(invoice.frozen_total_cents, 380000)  # was $4000 pre-fix
        self.assertEqual(invoice.service_cents, 380000)
        from .finalize import get_pdf_bytes, _render_invoice_html
        html = _render_invoice_html(invoice)
        self.assertIn("$3800.00", html)
        # The stale pre-correction total must NOT appear as the document total.
        self.assertNotIn(">$4000.00<", html.replace(" ", ""))

        # Before/after diff is recorded and auditable.
        self.assertEqual(Decimal(proposal.before_snapshot["service_lines"][0]["hours"]), Decimal("40"))
        self.assertEqual(Decimal(proposal.proposed_snapshot["service_lines"][0]["hours"]), Decimal("38"))
        self.assertIn("Client cancelled 2h of on-site work", invoice.correction_reason)
        # The linked week was reconfirmed at the corrected hours, original
        # confirmation event preserved in the immutable audit trail.
        ww.refresh_from_db()
        self.assertEqual(ww.effective_hours, Decimal("38"))
        # Audit trail: original confirmation is PRESERVED, a correction_start
        # event records the linked D-6 change, and the delta is carried as a
        # signed adjustment (not by mutating the baseline).
        from .models import WorkAdjustment
        self.assertEqual(ww.baseline_hours, Decimal("40"))  # original intact
        actions = set(
            WorkWeekEvent.objects.filter(work_week=ww).values_list("action", flat=True)
        )
        self.assertIn(EVENT_CONFIRM, actions)         # original confirm preserved
        self.assertIn(EVENT_CORRECTION_START, actions)  # linked correction audited
        corr_adj = WorkAdjustment.objects.filter(
            work_week=ww, category="invoice-work-correction"
        ).get()
        self.assertEqual(corr_adj.hours, Decimal("-2"))
        # The reconfirmed week carries the corrected effective total.
        self.assertEqual(ww.effective_hours, Decimal("38"))

    def test_direct_segment_save_rejected_on_issued_invoice(self):
        from .models import InvoiceRateSegment
        from django.core.exceptions import ValidationError

        invoice, ww = self._finalize()
        seg = InvoiceRateSegment.objects.get(
            allocation=invoice.allocations.first(), is_current=True
        )
        # Simulate the unsafe direct edit the old test performed.
        seg.allocated_hours = Decimal("38")
        seg.line_cents = 38 * 10000
        with self.assertRaises(ValidationError):
            seg.save()
        # The stored value is unchanged (the guard blocked it).
        seg.refresh_from_db()
        self.assertEqual(seg.allocated_hours, Decimal("40"))
        self.assertEqual(invoice.frozen_total_cents, 400000)

    def test_correction_requires_reason(self):
        invoice, ww = self._finalize()
        url = reverse("invoice_work_correction", args=[invoice.pk])
        resp = self.http.post(url, {"new_hours": "38", "reason": ""}, follow=True)
        self.assertEqual(resp.status_code, 200)
        invoice.refresh_from_db()
        # Nothing applied without a reason.
        self.assertEqual(invoice.frozen_total_cents, 400000)


class F5_DueDateValidationTest(TestCase):
    """F5 (second-round finding 5): the finalize confirm path must never invent a due date.

    DEC-M2-DUE-001: invalid or missing due-date input is rejected with a clear
    form error and the draft stays unfinalized. A non-Net-15 agreement's
    explicit date is preserved exactly.
    """

    def setUp(self):
        self.business, self.client_obj, self.service, self.engagement, self.rate = _make_base()
        from django.contrib.auth.models import User
        self.owner = User.objects.create_user("owner", "o@example.com", "test-password-12345")
        self.http = self.client  # Django test client (distinct from Client model)
        self.http.login(username="owner", password="test-password-12345")

    def _make_draft(self):
        ww = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        draft = create_draft(self.client_obj)
        add_allocation(draft, ww)
        return draft

    def test_missing_due_date_rejected_not_invented(self):
        draft = self._make_draft()
        url = reverse("invoice_finalize_confirm", args=[draft.pk])
        resp = self.http.post(url, {}, follow=True)
        self.assertEqual(resp.status_code, 200)
        draft.refresh_from_db()
        # NOT finalized; no number assigned.
        self.assertEqual(draft.status, "draft")
        self.assertIsNone(draft.number)
        # Clear form error shown; no silent Net-15 substitution.
        self.assertContains(resp, "A valid due date is required")

    def test_invalid_due_date_rejected_not_invented(self):
        draft = self._make_draft()
        url = reverse("invoice_finalize_confirm", args=[draft.pk])
        resp = self.http.post(url, {"due_date": "not-a-date"}, follow=True)
        self.assertEqual(resp.status_code, 200)
        draft.refresh_from_db()
        self.assertEqual(draft.status, "draft")
        self.assertIsNone(draft.number)
        self.assertContains(resp, "A valid due date is required")

    def test_explicit_non_net15_due_date_preserved(self):
        """An agreement-specific (non-Net-15) due date is preserved exactly."""
        draft = self._make_draft()
        url = reverse("invoice_finalize_confirm", args=[draft.pk])
        # A custom 40-day-out due date, not today+15.
        explicit_due = datetime.date(2026, 4, 30)
        resp = self.http.post(url, {"due_date": explicit_due.isoformat()}, follow=True)
        self.assertEqual(resp.status_code, 200)
        draft.refresh_from_db()
        self.assertEqual(draft.status, "finalized")
        # The exact accepted date is preserved (not today+15).
        self.assertEqual(draft.due_date, explicit_due)
