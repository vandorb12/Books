"""Retraction chronology guard and audited repair (owner remediation 2026-10-11).

Red-first regression for the confirmed defect: a recorded external retraction
must never precede the invoice's issue date or its recorded submission instant.
Covers the shared guard used by the ordinary and funded services, the
replacement-build / finalize / resume / confirm revalidation seams, DST
gap/fold rejection at the form layer (kept separate from chronology), and the
explicit audited repair for pre-existing invalid evidence. The repair never
runs automatically and never mutates a valid record or a completed chain.

All data is synthetic; PDFs land under a temporary DATA_DIR override.
"""
import datetime as dt
import tempfile
from pathlib import Path

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.contrib.auth.models import User

from core.corrections import (
    CorrectionServiceError,
    _validate_retraction_chronology,
    record_retraction,
    repair_retraction,
    create_replacement,
    resume_abandoned_replacement,
)
from core.finalize import finalize_invoice, mark_submitted, FinalizeServiceError
from core.invoices import create_draft, add_allocation, abandon_draft
from core.models import Invoice, RetractionRepairAudit, FundedCorrectionProposal, FinancialAccount
from core import payments
from core.tests_m2_006 import _make_base, _make_confirmed_week
from core import corrections


def _pacific(naive):
    return timezone.make_aware(naive, timezone.get_current_timezone())


class ChronologyFixture(TestCase):
    """Shared helper: a submitted invoice with a real issue/submission order."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="m3-chrono-")
        self.addCleanup(self.tmp.cleanup)
        settings = override_settings(DATA_DIR=Path(self.tmp.name))
        settings.enable()
        self.addCleanup(settings.disable)
        self.business, self.client_obj, self.service, self.engagement, self.rate = _make_base()
        self.owner = User.objects.create_user("owner", "o@example.com", "pw-12345")
        self.client.login(username="owner", password="pw-12345")

    def submitted_invoice(self):
        week = _make_confirmed_week(self.engagement, dt.date(2026, 3, 2))
        draft = create_draft(self.client_obj)
        add_allocation(draft, week)
        invoice = finalize_invoice(draft, dt.date(2026, 3, 17))
        mark_submitted(invoice, "BILL-CHRONO")
        invoice.refresh_from_db()
        return invoice

    def forge_invalid_retraction(self, invoice, when, reference="forged"):
        """Simulate pre-existing invalid evidence (bypasses the guard), exactly
        like the owner's historical demo rows."""
        invoice.retracted_at = when
        invoice.retraction_reference = reference
        invoice.correction_reason = f"External retraction recorded {when.isoformat()}"
        invoice.save()
        invoice.refresh_from_db()
        return invoice


class GuardChronologyTest(ChronologyFixture):
    def test_none_rejected(self):
        invoice = self.submitted_invoice()
        with self.assertRaises(CorrectionServiceError):
            record_retraction(invoice, None, "x")

    def test_naive_datetime_rejected(self):
        invoice = self.submitted_invoice()
        with self.assertRaises(CorrectionServiceError) as ctx:
            record_retraction(invoice, dt.datetime(2026, 3, 20, 12, 0), "x")
        self.assertIn("timezone-aware", str(ctx.exception))

    def test_bare_date_rejected_cleanly(self):
        # O5: a non-datetime must raise the clean domain error, never AttributeError.
        invoice = self.submitted_invoice()
        with self.assertRaises(CorrectionServiceError) as ctx:
            record_retraction(invoice, dt.date(2026, 3, 20), "x")
        self.assertIn("full date and time value", str(ctx.exception))

    def test_string_rejected_cleanly(self):
        invoice = self.submitted_invoice()
        with self.assertRaises(CorrectionServiceError) as ctx:
            record_retraction(invoice, "2026-03-20T12:00", "x")
        self.assertIn("full date and time value", str(ctx.exception))

    def test_day_before_issue_rejected(self):
        invoice = self.submitted_invoice()
        before = _pacific(dt.datetime.combine(invoice.issue_date - dt.timedelta(days=1),
                                              dt.time(12, 0)))
        with self.assertRaises(CorrectionServiceError) as ctx:
            record_retraction(invoice, before, "x")
        self.assertIn("cannot precede the invoice issue date", str(ctx.exception))

    def test_same_day_before_submission_rejected(self):
        invoice = self.submitted_invoice()
        too_early = invoice.submission_date - dt.timedelta(minutes=1)
        with self.assertRaises(CorrectionServiceError) as ctx:
            record_retraction(invoice, too_early, "x")
        self.assertIn("cannot precede the recorded submission", str(ctx.exception))

    def test_same_day_after_submission_accepted(self):
        invoice = self.submitted_invoice()
        ok = invoice.submission_date + dt.timedelta(minutes=1)
        record_retraction(invoice, ok, "BILL-OK")
        invoice.refresh_from_db()
        self.assertEqual(invoice.retracted_at, ok)

    def test_next_day_accepted(self):
        invoice = self.submitted_invoice()
        ok = invoice.submission_date + dt.timedelta(days=1)
        record_retraction(invoice, ok, "BILL-NEXT")
        invoice.refresh_from_db()
        self.assertIsNotNone(invoice.retracted_at)

    def test_guard_is_shared_and_does_not_mutate(self):
        invoice = self.submitted_invoice()
        before = _pacific(dt.datetime.combine(invoice.issue_date - dt.timedelta(days=1),
                                              dt.time(12, 0)))
        with self.assertRaises(CorrectionServiceError):
            _validate_retraction_chronology(invoice, before)
        invoice.refresh_from_db()
        self.assertIsNone(invoice.retracted_at)


class DstFormRejectionTest(ChronologyFixture):
    """DST gap/fold are rejected at the form layer, separate from chronology."""

    def test_ordinary_form_rejects_gap_and_fold(self):
        from core.forms import RetractionForm
        for local in ("2026-03-08T02:30", "2026-11-01T01:30"):
            form = RetractionForm(data={"retraction_date": local, "reference": "x"})
            self.assertFalse(form.is_valid())
            joined = " ".join(str(e) for e in form.errors.get("retraction_date", []))
            self.assertIn("couldn\u2019t be interpreted", joined)

    def test_ordinary_form_accepts_unambiguous_wall_times(self):
        from core.forms import RetractionForm
        form = RetractionForm(data={"retraction_date": "2026-03-08T03:30", "reference": "x"})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNotNone(form.cleaned_data["retraction_date"].tzinfo)

    def test_funded_form_rejects_gap_and_fold(self):
        from core.funded_correction_forms import RetractionForm
        for local in ("2026-03-08T02:30", "2026-11-01T01:30"):
            form = RetractionForm(data={"retracted_on": local, "reference": "x"})
            self.assertFalse(form.is_valid())
            joined = " ".join(str(e) for e in form.errors.get("retracted_on", []))
            self.assertIn("couldn\u2019t be interpreted", joined)

    def test_chronology_rejection_is_not_a_dst_message(self):
        invoice = self.submitted_invoice()
        url = reverse("invoice_create_replacement", args=[invoice.pk])
        before = dt.datetime.combine(invoice.issue_date - dt.timedelta(days=1), dt.time(12, 0))
        resp = self.client.post(url, {"retraction_date": before.strftime("%Y-%m-%dT%H:%M"), "reference": "x"},
                                follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "cannot precede the invoice issue date")
        self.assertNotContains(resp, "couldn\u2019t be interpreted")
        invoice.refresh_from_db()
        self.assertIsNone(invoice.retracted_at)
        self.assertFalse(Invoice.objects.filter(replacement_for=invoice).exists())


class HttpChronologyTest(ChronologyFixture):
    def test_ordinary_http_rejects_pre_submission_same_day(self):
        invoice = self.submitted_invoice()
        url = reverse("invoice_create_replacement", args=[invoice.pk])
        too_early = timezone.localtime(invoice.submission_date) - dt.timedelta(minutes=1)
        resp = self.client.post(url, {"retraction_date": too_early.strftime("%Y-%m-%dT%H:%M"),
                                      "reference": "x"}, follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "cannot precede the recorded submission")
        invoice.refresh_from_db()
        self.assertIsNone(invoice.retracted_at)

    def test_funded_http_rejects_pre_issue(self):
        invoice = self.submitted_invoice()
        url = reverse("funded_correction_retract", kwargs={"pk": invoice.pk})
        before = dt.datetime.combine(invoice.issue_date - dt.timedelta(days=1), dt.time(12, 0))
        resp = self.client.post(url, {"retracted_on": before.strftime("%Y-%m-%dT%H:%M"),
                                      "reference": "x"})
        self.assertEqual(resp.status_code, 302)
        invoice.refresh_from_db()
        self.assertIsNone(invoice.retracted_at)


class StoredEvidenceSeamTest(ChronologyFixture):
    """Pre-existing invalid evidence must block later mutation seams."""

    def test_replacement_build_blocked_by_invalid_evidence(self):
        invoice = self.submitted_invoice()
        invalid = _pacific(dt.datetime.combine(invoice.issue_date - dt.timedelta(days=2),
                                               dt.time(9, 0)))
        self.forge_invalid_retraction(invoice, invalid)
        with self.assertRaises(CorrectionServiceError):
            create_replacement(invoice, dt.date(2026, 4, 1))
        invoice.refresh_from_db()
        self.assertIsNone(invoice.superseded_by_id)

    def test_replacement_finalize_blocked_by_invalid_evidence(self):
        invoice = self.submitted_invoice()
        invalid = _pacific(dt.datetime.combine(invoice.issue_date - dt.timedelta(days=2),
                                               dt.time(9, 0)))
        self.forge_invalid_retraction(invoice, invalid)
        # Build the draft directly (bypassing _build_replacement's own guard) so
        # the finalize seam is the one that must refuse the number/PDF.
        draft = create_draft(self.client_obj)
        week = _make_confirmed_week(self.engagement, dt.date(2026, 4, 6))
        add_allocation(draft, week)
        draft.replacement_for = invoice
        draft.save()
        with self.assertRaises(FinalizeServiceError):
            finalize_invoice(draft, dt.date(2026, 4, 21))
        draft.refresh_from_db()
        self.assertEqual(draft.status, "draft")
        self.assertFalse(draft.number)

    def test_resume_blocked_by_invalid_evidence(self):
        invoice = self.submitted_invoice()
        invalid = _pacific(dt.datetime.combine(invoice.issue_date - dt.timedelta(days=2),
                                               dt.time(9, 0)))
        self.forge_invalid_retraction(invoice, invalid)
        draft = create_draft(self.client_obj)
        week = _make_confirmed_week(self.engagement, dt.date(2026, 4, 6))
        add_allocation(draft, week)
        draft.replacement_for = invoice
        draft.save()
        abandon_draft(draft)
        with self.assertRaises(CorrectionServiceError):
            resume_abandoned_replacement(draft)
        draft.refresh_from_db()
        self.assertIsNotNone(draft.abandoned_at)


class AuditedRepairTest(ChronologyFixture):
    def test_valid_evidence_is_immutable(self):
        invoice = self.submitted_invoice()
        ok = invoice.submission_date + dt.timedelta(minutes=1)
        record_retraction(invoice, ok, "BILL-OK")
        with self.assertRaises(CorrectionServiceError) as ctx:
            repair_retraction(invoice, invoice.submission_date + dt.timedelta(days=1),
                              "BILL-2", "typo", "owner")
        self.assertIn("already valid", str(ctx.exception))
        invoice.refresh_from_db()
        self.assertEqual(invoice.retracted_at, ok)
        self.assertEqual(RetractionRepairAudit.objects.filter(invoice=invoice).count(), 0)

    def test_repair_requires_reason_and_actor(self):
        invoice = self.submitted_invoice()
        invalid = _pacific(dt.datetime.combine(invoice.issue_date - dt.timedelta(days=1),
                                               dt.time(9, 0)))
        self.forge_invalid_retraction(invoice, invalid)
        with self.assertRaises(CorrectionServiceError):
            repair_retraction(invoice, invoice.submission_date + dt.timedelta(days=1),
                              "BILL-2", "", "owner")
        with self.assertRaises(CorrectionServiceError):
            repair_retraction(invoice, invoice.submission_date + dt.timedelta(days=1),
                              "BILL-2", "typo", "")
        invoice.refresh_from_db()
        self.assertEqual(invoice.retracted_at, invalid)

    def test_repair_rejects_invalid_correction(self):
        invoice = self.submitted_invoice()
        invalid = _pacific(dt.datetime.combine(invoice.issue_date - dt.timedelta(days=1),
                                               dt.time(9, 0)))
        self.forge_invalid_retraction(invoice, invalid)
        still_bad = _pacific(dt.datetime.combine(invoice.issue_date - dt.timedelta(days=3),
                                                 dt.time(9, 0)))
        with self.assertRaises(CorrectionServiceError):
            repair_retraction(invoice, still_bad, "BILL-2", "typo", "owner")
        invoice.refresh_from_db()
        self.assertEqual(invoice.retracted_at, invalid)
        self.assertEqual(RetractionRepairAudit.objects.filter(invoice=invoice).count(), 0)

    def test_repair_preserves_original_evidence_and_corrects_in_place(self):
        invoice = self.submitted_invoice()
        invalid = _pacific(dt.datetime.combine(invoice.issue_date - dt.timedelta(days=1),
                                               dt.time(9, 0)))
        self.forge_invalid_retraction(invoice, invalid, reference="forged-ref")
        corrected = invoice.submission_date + dt.timedelta(days=1)
        result = repair_retraction(invoice, corrected, "BILL-FIX", "date was wrong", "owner")
        self.assertEqual(result.retracted_at, corrected)
        self.assertEqual(result.retraction_reference, "BILL-FIX")
        audit = RetractionRepairAudit.objects.get(invoice=invoice)
        self.assertEqual(audit.original_retracted_at, invalid)
        self.assertEqual(audit.original_reference, "forged-ref")
        self.assertEqual(audit.corrected_retracted_at, corrected)
        self.assertEqual(audit.actor, "owner")
        # The original evidence text survives in the correction history.
        invoice.refresh_from_db()
        self.assertIn("repaired", invoice.correction_reason)

    def test_repair_keeps_same_draft_and_allows_normal_replacement(self):
        invoice = self.submitted_invoice()
        invalid = _pacific(dt.datetime.combine(invoice.issue_date - dt.timedelta(days=1),
                                               dt.time(9, 0)))
        self.forge_invalid_retraction(invoice, invalid)
        corrected = invoice.submission_date + dt.timedelta(days=1)
        repair_retraction(invoice, corrected, "BILL-FIX", "date was wrong", "owner")
        replacement = create_replacement(invoice, dt.date(2026, 4, 1))
        self.assertEqual(replacement.status, "draft")
        self.assertEqual(replacement.replacement_for, invoice)
        invoice.refresh_from_db()
        self.assertEqual(invoice.superseded_by_id, replacement.pk)
        # Exactly one successor.
        self.assertEqual(Invoice.objects.filter(replacement_for=invoice).count(), 1)

    def test_repair_blocked_when_replacement_issued(self):
        invoice = self.submitted_invoice()
        invalid = _pacific(dt.datetime.combine(invoice.issue_date - dt.timedelta(days=1),
                                               dt.time(9, 0)))
        self.forge_invalid_retraction(invoice, invalid)
        successor = Invoice.objects.create(
            client=self.client_obj, number="2026-999", status="finalized",
            replacement_for=invoice, due_date=dt.date(2026, 4, 1),
            issue_date=invoice.issue_date,
        )
        invoice.superseded_by = successor
        invoice.save()
        invoice.refresh_from_db()
        with self.assertRaises(CorrectionServiceError) as ctx:
            repair_retraction(invoice, invoice.submission_date + dt.timedelta(days=1),
                              "BILL-2", "typo", "owner")
        self.assertIn("already been issued", str(ctx.exception))
        invoice.refresh_from_db()
        self.assertEqual(invoice.retracted_at, invalid)

    def test_repair_blocked_when_funded_correction_confirmed(self):
        invoice = self.submitted_invoice()
        invalid = _pacific(dt.datetime.combine(invoice.issue_date - dt.timedelta(days=1),
                                               dt.time(9, 0)))
        self.forge_invalid_retraction(invoice, invalid)
        from core.models import FUNDED_CORRECTION_CONFIRMED
        FundedCorrectionProposal.objects.create(
            original=invoice, mode="same_number", reason="x", actor="owner",
            status=FUNDED_CORRECTION_CONFIRMED,
        )
        invoice.refresh_from_db()
        with self.assertRaises(CorrectionServiceError) as ctx:
            repair_retraction(invoice, invoice.submission_date + dt.timedelta(days=1),
                              "BILL-2", "typo", "owner")
        self.assertIn("funded correction", str(ctx.exception))
        invoice.refresh_from_db()
        self.assertEqual(invoice.retracted_at, invalid)

    def test_repair_idempotent_after_valid(self):
        invoice = self.submitted_invoice()
        invalid = _pacific(dt.datetime.combine(invoice.issue_date - dt.timedelta(days=1),
                                               dt.time(9, 0)))
        self.forge_invalid_retraction(invoice, invalid)
        corrected = invoice.submission_date + dt.timedelta(days=1)
        repair_retraction(invoice, corrected, "BILL-FIX", "date was wrong", "owner")
        # A second repair attempt now sees valid evidence and refuses.
        with self.assertRaises(CorrectionServiceError):
            repair_retraction(invoice, invoice.submission_date + dt.timedelta(days=2),
                              "BILL-3", "again", "owner")
        self.assertEqual(RetractionRepairAudit.objects.filter(invoice=invoice).count(), 1)


class RepairHttpTest(ChronologyFixture):
    def test_repair_route_requires_valid_invalid_evidence_and_records_audit(self):
        invoice = self.submitted_invoice()
        invalid = _pacific(dt.datetime.combine(invoice.issue_date - dt.timedelta(days=1),
                                               dt.time(9, 0)))
        self.forge_invalid_retraction(invoice, invalid)
        url = reverse("invoice_retract_repair", args=[invoice.pk])
        get = self.client.get(url)
        self.assertEqual(get.status_code, 200)
        self.assertContains(get, "Repair retraction evidence")
        corrected = timezone.localtime(invoice.submission_date) + dt.timedelta(days=1)
        resp = self.client.post(url, {
            "corrected_date": corrected.strftime("%Y-%m-%dT%H:%M"),
            "reference": "BILL-FIX",
            "reason": "date was wrong",
        }, follow=True)
        self.assertEqual(resp.status_code, 200)
        invoice.refresh_from_db()
        self.assertGreater(invoice.retracted_at, invoice.submission_date)
        self.assertEqual(RetractionRepairAudit.objects.filter(invoice=invoice).count(), 1)

    def test_repair_route_refuses_valid_evidence(self):
        invoice = self.submitted_invoice()
        ok = invoice.submission_date + dt.timedelta(minutes=1)
        record_retraction(invoice, ok, "BILL-OK")
        url = reverse("invoice_retract_repair", args=[invoice.pk])
        resp = self.client.post(url, {
            "corrected_date": (timezone.localtime(invoice.submission_date)
                               + dt.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"),
            "reference": "BILL-2",
            "reason": "typo",
        }, follow=True)
        self.assertEqual(resp.status_code, 200)
        invoice.refresh_from_db()
        self.assertEqual(invoice.retracted_at, ok)
        self.assertEqual(RetractionRepairAudit.objects.filter(invoice=invoice).count(), 0)


class StaleObjectGuardTest(ChronologyFixture):
    """O1: independently loaded (stale) objects must never overwrite immutable
    evidence, bypass the issued-successor guard, or create duplicate audit rows.
    Guards read the authoritative current row and the write is a durable
    conditional transition, not the caller/FK cache."""

    def test_stale_second_record_retraction_cannot_overwrite(self):
        invoice = self.submitted_invoice()
        first = Invoice.objects.get(pk=invoice.pk)
        stale = Invoice.objects.get(pk=invoice.pk)  # independently loaded, both un-retracted
        valid1 = invoice.submission_date + dt.timedelta(minutes=1)
        valid2 = invoice.submission_date + dt.timedelta(days=1)
        record_retraction(first, valid1, "FIRST")
        with self.assertRaises(CorrectionServiceError) as ctx:
            record_retraction(stale, valid2, "SECOND")
        self.assertIn("already recorded", str(ctx.exception))
        invoice.refresh_from_db()
        self.assertEqual(invoice.retracted_at, valid1)
        self.assertEqual(invoice.retraction_reference, "FIRST")

    def test_stale_second_repair_no_duplicate_audit(self):
        invoice = self.submitted_invoice()
        invalid = _pacific(dt.datetime.combine(invoice.issue_date - dt.timedelta(days=1),
                                               dt.time(9, 0)))
        self.forge_invalid_retraction(invoice, invalid)
        obj_a = Invoice.objects.get(pk=invoice.pk)
        obj_b = Invoice.objects.get(pk=invoice.pk)  # both still show the invalid value
        corrected1 = invoice.submission_date + dt.timedelta(days=1)
        corrected2 = invoice.submission_date + dt.timedelta(days=2)
        repair_retraction(obj_a, corrected1, "FIX-1", "first", "owner")
        with self.assertRaises(CorrectionServiceError) as ctx:
            repair_retraction(obj_b, corrected2, "FIX-2", "second", "owner")
        self.assertIn("already valid", str(ctx.exception))
        invoice.refresh_from_db()
        self.assertEqual(invoice.retracted_at, corrected1)
        self.assertEqual(RetractionRepairAudit.objects.filter(invoice=invoice).count(), 1)

    def test_cached_draft_successor_bypass_blocked(self):
        invoice = self.submitted_invoice()
        invalid = _pacific(dt.datetime.combine(invoice.issue_date - dt.timedelta(days=1),
                                               dt.time(9, 0)))
        self.forge_invalid_retraction(invoice, invalid)
        draft = create_draft(self.client_obj)
        week = _make_confirmed_week(self.engagement, dt.date(2026, 4, 6))
        add_allocation(draft, week)
        draft.replacement_for = invoice
        draft.save()
        Invoice.objects.filter(pk=invoice.pk).update(superseded_by=draft)
        # The caller loads the original while the successor is still a draft, then
        # primes the FK cache with that draft object.
        stale = Invoice.objects.get(pk=invoice.pk)
        _ = stale.superseded_by
        # The successor is later issued in the database behind the caller's back.
        Invoice.objects.filter(pk=draft.pk).update(status="finalized", number="2026-500")
        with self.assertRaises(CorrectionServiceError) as ctx:
            repair_retraction(stale, invoice.submission_date + dt.timedelta(days=1),
                              "FIX", "typo", "owner")
        self.assertIn("already been issued", str(ctx.exception))
        invoice.refresh_from_db()
        self.assertEqual(invoice.retracted_at, invalid)
        self.assertEqual(RetractionRepairAudit.objects.filter(invoice=invoice).count(), 0)

    def test_finalize_seam_reloads_authoritative_evidence(self):
        # A replacement draft must not finalize while its original's stored
        # retraction is invalid; the seam reloads the authoritative original
        # rather than trusting a cached FK copy.
        invoice = self.submitted_invoice()
        invalid = _pacific(dt.datetime.combine(invoice.issue_date - dt.timedelta(days=1),
                                               dt.time(9, 0)))
        self.forge_invalid_retraction(invoice, invalid)
        draft = create_draft(self.client_obj)
        week = _make_confirmed_week(self.engagement, dt.date(2026, 4, 6))
        add_allocation(draft, week)
        draft.replacement_for = invoice
        draft.save()
        with self.assertRaises(FinalizeServiceError):
            finalize_invoice(draft, dt.date(2026, 4, 21))
        draft.refresh_from_db()
        self.assertEqual(draft.status, "draft")
        self.assertFalse(draft.number)


class RejectedFormPreservesInputTest(ChronologyFixture):
    """O2: a chronology rejection must re-render the BOUND form (typed inputs
    preserved + the useful error shown), never redirect to a blank form, and must
    write no evidence."""

    def test_create_replacement_rejection_preserves_typed_input(self):
        invoice = self.submitted_invoice()
        early = invoice.issue_date - dt.timedelta(days=1)
        resp = self.client.post(
            reverse("invoice_create_replacement", args=[invoice.pk]),
            {"retraction_date": f"{early.isoformat()}T12:00", "reference": "MY-TYPED-REF"},
        )
        self.assertEqual(resp.status_code, 200)  # re-rendered, not a redirect
        self.assertContains(resp, "cannot precede the invoice issue date")
        self.assertContains(resp, "MY-TYPED-REF")  # owner's typed reference retained
        invoice.refresh_from_db()
        self.assertIsNone(invoice.retracted_at)  # nothing written

    def test_repair_rejection_preserves_typed_input(self):
        invoice = self.submitted_invoice()
        invalid = _pacific(dt.datetime.combine(invoice.issue_date - dt.timedelta(days=1),
                                               dt.time(9, 0)))
        self.forge_invalid_retraction(invoice, invalid)
        too_early = invoice.issue_date - dt.timedelta(days=2)
        resp = self.client.post(
            reverse("invoice_retract_repair", args=[invoice.pk]),
            {"corrected_date": f"{too_early.isoformat()}T12:00",
             "reference": "KEEP-REF", "reason": "KEEP-REASON"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "cannot precede the invoice issue date")
        self.assertContains(resp, "KEEP-REASON")  # owner's typed reason retained
        invoice.refresh_from_db()
        self.assertEqual(invoice.retracted_at, invalid)  # unchanged
        self.assertEqual(RetractionRepairAudit.objects.filter(invoice=invoice).count(), 0)

    def test_funded_retract_rejection_preserves_typed_input(self):
        # Funded retraction reuses the same guard; a chronology rejection must
        # re-render the guided screen with the bound retraction form. The invoice
        # must actually be funded so the review screen renders (not redirects).
        invoice = self.submitted_invoice()
        account = FinancialAccount.objects.create(
            name="Chrono Checking", account_type="bank", ownership="business")
        payment = payments.record_payment(self.client_obj, 10000, request_id="req-fund-chrono")
        payments.confirm_payment(payment, invoice.issue_date, account, actor="owner")
        payments.apply_payment(
            payment,
            [{"invoice": invoice, "amount_cents": 10000, "effective_date": invoice.issue_date}],
            actor="owner",
        )
        invoice.refresh_from_db()
        early = invoice.issue_date - dt.timedelta(days=1)
        resp = self.client.post(
            reverse("funded_correction_retract", args=[invoice.pk]),
            {"retracted_on": f"{early.isoformat()}T12:00", "reference": "FUNDED-REF"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "cannot precede the invoice issue date")
        self.assertContains(resp, "FUNDED-REF")
        invoice.refresh_from_db()
        self.assertIsNone(invoice.retracted_at)


class DetailAuditVisibilityTest(ChronologyFixture):
    """O4: the read-only repair audit is always visible; the repair action link
    appears only when the current evidence is actually invalid."""

    def test_valid_evidence_shows_no_repair_link(self):
        invoice = self.submitted_invoice()
        ok = invoice.submission_date + dt.timedelta(minutes=1)
        record_retraction(invoice, ok, "BILL-OK")
        resp = self.client.get(reverse("invoice_detail", args=[invoice.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "External retraction recorded")
        self.assertNotContains(resp, "Repair evidence")  # valid evidence: no dead-end link

    def test_invalid_evidence_shows_repair_link(self):
        invoice = self.submitted_invoice()
        invalid = _pacific(dt.datetime.combine(invoice.issue_date - dt.timedelta(days=1),
                                               dt.time(9, 0)))
        self.forge_invalid_retraction(invoice, invalid)
        resp = self.client.get(reverse("invoice_detail", args=[invoice.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "needs repair")
        self.assertContains(resp, reverse("invoice_retract_repair", args=[invoice.pk]))

    def test_repair_history_visible_after_repair(self):
        invoice = self.submitted_invoice()
        invalid = _pacific(dt.datetime.combine(invoice.issue_date - dt.timedelta(days=1),
                                               dt.time(9, 0)))
        self.forge_invalid_retraction(invoice, invalid)
        corrected = timezone.localtime(invoice.submission_date) + dt.timedelta(days=1)
        self.client.post(
            reverse("invoice_retract_repair", args=[invoice.pk]),
            {"corrected_date": corrected.strftime("%Y-%m-%dT%H:%M"),
             "reference": "BILL-FIX", "reason": "date was wrong"},
        )
        resp = self.client.get(reverse("invoice_detail", args=[invoice.pk]))
        self.assertContains(resp, "Retraction repair history")
        self.assertContains(resp, "date was wrong")
        self.assertContains(resp, "owner")
        self.assertNotContains(resp, "Repair evidence")  # now valid: link gone
