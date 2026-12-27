"""M3 code-review remediation R7/R7b: funded correction detail and preview binding.

Controlling document: M3_CODE_REVIEW.md R7 (P2) and R7b (P1). The detail view
must show original vs proposed totals, retained funding, planned applications,
remaining balance and excess credit before the consequential confirm button. A
confirmed same-number copy must not call the original historical.

R7b: the detail GET is read-only (it never writes the proposal or any economic
record), and a replacement confirmation must carry the exact preview identity the
page rendered. A missing or stale identity is rejected, so a changed target is
never approved merely because some other page viewed it. Rule: M3-004 integration
design 3.
"""

import datetime
import re
from decimal import Decimal

from django.test import TestCase

from . import funded_corrections
from .funded_corrections import StaleCorrectionError
from .finalize import finalize_invoice
from .invoice_documents import build_snapshot
from .models import (
    FUNDED_CORRECTION_CONFIRMED,
    FUNDED_CORRECTION_MODE_REPLACEMENT,
    FUNDED_CORRECTION_MODE_SAME_NUMBER,
    FUNDED_CORRECTION_OPEN,
    InvoicePDF,
)
from .corrections import record_retraction
from .tests_m3_004 import _apply, _confirm_replacement, _finalize, _make_base, _owner, _received, _set_draft_hours


class CorrectionPlanTest(TestCase):
    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10", submit=False)
        self.payment = _received(self.client_obj, self.account, 40000, "req-r7-plan")
        _apply(self.payment, self.invoice, 40000)

    def _same_number_proposal(self, hours):
        snapshot = build_snapshot(self.invoice)
        for line in snapshot["service_lines"]:
            for seg in line["segments"]:
                seg["hours"] = str(hours)
        return funded_corrections.propose_funded_correction(
            self.invoice, mode=FUNDED_CORRECTION_MODE_SAME_NUMBER,
            reason="Overbilled.", actor="owner", proposed_snapshot=snapshot,
            request_id=f"req-r7-{hours}",
        )

    def test_plan_shows_retained_and_remaining_when_applied_below_total(self):
        proposal = self._same_number_proposal("9")  # $900 total, $400 applied
        plan = funded_corrections.correction_plan(proposal)
        self.assertEqual(plan["original_total_cents"], 100000)
        self.assertEqual(plan["proposed_total_cents"], 90000)
        self.assertEqual(plan["retained_cents"], 40000)
        self.assertEqual(plan["remaining_balance_cents"], 50000)
        self.assertEqual(plan["excess_cents"], 0)

    def test_plan_shows_excess_when_applied_above_total(self):
        extra = _received(self.client_obj, self.account, 60000, "req-r7-extra")
        _apply(extra, self.invoice, 60000)  # total applied 100000
        proposal = self._same_number_proposal("9")  # $900 total
        plan = funded_corrections.correction_plan(proposal)
        self.assertEqual(plan["proposed_total_cents"], 90000)
        self.assertEqual(plan["retained_cents"], 90000)
        self.assertEqual(plan["remaining_balance_cents"], 0)
        self.assertEqual(plan["excess_cents"], 10000)


class ConfirmedCopyTest(TestCase):
    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.client.force_login(_owner())

    def test_same_number_confirmed_copy_not_historical(self):
        invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10", submit=False)
        payment = _received(self.client_obj, self.account, 40000, "req-r7-same")
        _apply(payment, invoice, 40000)
        snapshot = build_snapshot(invoice)
        for line in snapshot["service_lines"]:
            for seg in line["segments"]:
                seg["hours"] = "9"
        proposal = funded_corrections.propose_funded_correction(
            invoice, mode=FUNDED_CORRECTION_MODE_SAME_NUMBER, reason="Overbilled.",
            actor="owner", proposed_snapshot=snapshot, request_id="req-r7-same-prop",
        )
        funded_corrections.confirm_funded_correction(proposal, actor="owner")
        response = self.client.get(f"/corrections/funded/{proposal.pk}/")
        body = response.content.decode()
        self.assertContains(response, "not historical")
        self.assertNotIn("The original invoice is now historical.", body)

    def test_replacement_confirmed_copy_says_historical(self):
        invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10")
        payment = _received(self.client_obj, self.account, 40000, "req-r7-repl")
        _apply(payment, invoice, 40000)
        record_retraction(invoice, datetime.datetime(2026, 3, 25, tzinfo=datetime.timezone.utc), "BILL-RETRACT")
        proposal = funded_corrections.propose_funded_correction(
            invoice, mode=FUNDED_CORRECTION_MODE_REPLACEMENT, reason="Overbilled.",
            actor="owner", due_date=datetime.date(2026, 4, 1), request_id="req-r7-repl-prop",
        )
        _set_draft_hours(proposal.replacement, "9")
        finalize_invoice(proposal.replacement, datetime.date(2026, 4, 1))
        _confirm_replacement(proposal)  # owner reviewed the current finalized replacement
        response = self.client.get(f"/corrections/funded/{proposal.pk}/")
        self.assertContains(response, "now historical")


class ReplacementReReviewTest(TestCase):
    """R7b: confirmation is bound to the exact preview the page rendered."""

    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10")
        self.payment = _received(self.client_obj, self.account, 40000, "req-r7-rereview")
        _apply(self.payment, self.invoice, 40000)
        record_retraction(self.invoice, datetime.datetime(2026, 3, 25, tzinfo=datetime.timezone.utc), "BILL-RETRACT")
        self.client.force_login(_owner())

    def _open_proposal(self):
        proposal = funded_corrections.propose_funded_correction(
            self.invoice, mode=FUNDED_CORRECTION_MODE_REPLACEMENT, reason="Overbilled.",
            actor="owner", due_date=datetime.date(2026, 4, 1), request_id="req-r7-rereview-prop",
        )
        _set_draft_hours(proposal.replacement, "9")
        finalize_invoice(proposal.replacement, datetime.date(2026, 4, 1))
        return proposal

    def _mutate_replacement(self, proposal, hours, cents):
        from .models import InvoiceRateSegment
        seg = proposal.replacement.allocations.first().segments.filter(is_current=True).first()
        InvoiceRateSegment.objects.filter(pk=seg.pk).update(allocated_hours=Decimal(hours), line_cents=cents)

    def test_confirm_succeeds_with_current_preview(self):
        proposal = self._open_proposal()
        result = _confirm_replacement(proposal)
        self.assertEqual(result["corrected_total_cents"], 90000)

    def test_confirm_rejects_missing_preview(self):
        proposal = self._open_proposal()
        with self.assertRaises(StaleCorrectionError):
            funded_corrections.confirm_funded_correction(proposal, actor="owner")  # no preview identity
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, FUNDED_CORRECTION_OPEN)

    def test_confirm_rejects_stale_preview(self):
        proposal = self._open_proposal()
        stale = funded_corrections.replacement_preview_signature(proposal)
        self._mutate_replacement(proposal, "8", 80000)  # target changes after the preview
        with self.assertRaises(StaleCorrectionError):
            funded_corrections.confirm_funded_correction(proposal, actor="owner", preview_signature=stale)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, FUNDED_CORRECTION_OPEN)

    def test_confirm_accepts_refreshed_preview_after_change(self):
        proposal = self._open_proposal()
        stale = funded_corrections.replacement_preview_signature(proposal)
        self._mutate_replacement(proposal, "8", 80000)
        with self.assertRaises(StaleCorrectionError):
            funded_corrections.confirm_funded_correction(proposal, actor="owner", preview_signature=stale)
        # Re-reviewing the changed target yields a fresh identity that confirms.
        result = funded_corrections.confirm_funded_correction(
            proposal, actor="owner",
            preview_signature=funded_corrections.replacement_preview_signature(proposal),
        )
        self.assertEqual(result["corrected_total_cents"], 90000)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, FUNDED_CORRECTION_CONFIRMED)

    def test_detail_get_writes_nothing(self):
        proposal = self._open_proposal()
        proposal.refresh_from_db()
        before = (proposal.status, proposal.replacement_signature, proposal.updated_at)
        self.client.get(f"/corrections/funded/{proposal.pk}/")
        proposal.refresh_from_db()
        self.assertEqual((proposal.status, proposal.replacement_signature, proposal.updated_at), before)

    def test_http_confirm_requires_rendered_preview(self):
        proposal = self._open_proposal()
        # An omitted identity is rejected through the HTTP boundary.
        resp = self.client.post(f"/corrections/funded/{proposal.pk}/confirm/", {})
        self.assertEqual(resp.status_code, 302)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, FUNDED_CORRECTION_OPEN)
        # The rendered page's identity confirms successfully.
        detail = self.client.get(f"/corrections/funded/{proposal.pk}/")
        token = re.search(r'name="preview_signature" value="([^"]+)"', detail.content.decode()).group(1)
        self.assertEqual(token, funded_corrections.replacement_preview_signature(proposal))
        self.client.post(f"/corrections/funded/{proposal.pk}/confirm/", {"preview_signature": token})
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, FUNDED_CORRECTION_CONFIRMED)

    def test_same_content_reissued_version_requires_re_review(self):
        """B4: identical content issued as a different PDF/version is a new reviewed
        identity; the previously rendered preview no longer confirms."""
        proposal = self._open_proposal()
        reviewed = funded_corrections.replacement_preview_signature(proposal)
        target = proposal.replacement
        current = target.pdf_versions.filter(is_current=True).first()
        InvoicePDF.objects.create(
            invoice=target,
            version=(current.version if current else 0) + 1,
            sha256_hex="b" * 64,
            byte_length=1,
            storage_path=target.number or str(target.pk),
            snapshot=current.snapshot if current else {},
            is_current=True,
        )
        InvoicePDF.objects.filter(invoice=target).exclude(version=(current.version if current else 0) + 1).update(is_current=False)
        with self.assertRaises(StaleCorrectionError):
            funded_corrections.confirm_funded_correction(proposal, actor="owner", preview_signature=reviewed)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, FUNDED_CORRECTION_OPEN)
        # Re-reviewing the re-issued version yields a fresh identity that confirms.
        fresh = funded_corrections.replacement_preview_signature(proposal)
        result = funded_corrections.confirm_funded_correction(
            proposal, actor="owner",
            preview_signature=fresh,
        )
        proposal.refresh_from_db()
        self.assertEqual(result["corrected_total_cents"], 90000)
        self.assertEqual(proposal.status, FUNDED_CORRECTION_CONFIRMED)
        self.assertEqual(proposal.replacement_signature, fresh)
