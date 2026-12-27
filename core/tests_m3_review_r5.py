"""M3 code-review remediation R5: funded same-number hour corrections go through
the authorized source seam.

Controlling document: M3_CODE_REVIEW.md R5 (P1). A funded hour correction must
apply the reviewed source change through the same seam as ordinary revisions -
signed WorkAdjustment + week reconfirmation + InvoiceSourceChange + new PDF
version - so the linked current work week stays consistent with the invoice
(no invoice 38 vs. week 40), the source baseline/audit history is preserved, and
the unpaid guard is bypassed only for this one reviewed path, never globally.
Rule: M3_IMPLEMENTATION_HANDOFF source-work integration; M2 refinements.
"""

import datetime
from decimal import Decimal

from django.test import TestCase

from . import funded_corrections, payments
from .invoice_documents import build_snapshot
from .models import (
    APPLICATION_APPLIED,
    FUNDED_CORRECTION_MODE_SAME_NUMBER,
    InvoiceSourceChange,
    PaymentApplication,
    WorkAdjustment,
    WorkWeekEvent,
)
from .tests_m3_004 import _apply, _finalize, _make_base, _received


class FundedSourceHistoryTest(TestCase):
    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        # 10h * $100 = $1,000 finalized unsent invoice.
        self.invoice = _finalize(
            self.client_obj, self.engagement, datetime.date(2026, 3, 2),
            datetime.date(2026, 3, 17), "10", submit=False,
        )
        self.payment = _received(self.client_obj, self.account, 40000, "req-r5")
        _apply(self.payment, self.invoice, 40000)
        self.week = self.invoice.allocations.first().work_week

    def _confirm_lowered_to(self, hours, request_id):
        snapshot = build_snapshot(self.invoice)
        snapshot["service_lines"][0]["segments"][0]["hours"] = hours
        proposal = funded_corrections.propose_funded_correction(
            self.invoice, mode=FUNDED_CORRECTION_MODE_SAME_NUMBER,
            reason=f"Reduce service to {hours}h.", actor="owner",
            proposed_snapshot=snapshot, request_id=request_id,
        )
        return funded_corrections.confirm_funded_correction(proposal, actor="owner")

    def test_linked_week_and_invoice_stay_consistent(self):
        self._confirm_lowered_to("3", "req-r5-consistent")
        self.invoice.refresh_from_db()
        self.week.refresh_from_db()
        # Invoice and its linked current week agree (no 10 vs 3 drift).
        self.assertEqual(self.invoice.service_cents, 30000)
        self.assertEqual(self.week.effective_hours, Decimal("3"))

    def test_source_history_is_recorded(self):
        self._confirm_lowered_to("3", "req-r5-history")
        # A signed work adjustment reconfirms the source (baseline preserved).
        adjustment = WorkAdjustment.objects.get(work_week=self.week)
        self.assertEqual(adjustment.hours, Decimal("-7"))
        self.assertEqual(self.week.baseline_hours, Decimal("10"))
        # A reconfirmation event and an invoice source change are recorded.
        self.assertTrue(WorkWeekEvent.objects.filter(work_week=self.week).exists())
        change = InvoiceSourceChange.objects.get(kind="work", source_id=self.week.pk)
        self.assertEqual(Decimal(change.after["hours"]), Decimal("3"))

    def test_prior_pdf_version_preserved_and_number_unchanged(self):
        number_before = self.invoice.number
        self._confirm_lowered_to("3", "req-r5-pdf")
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.number, number_before)  # same number
        versions = list(self.invoice.pdf_versions.order_by("version"))
        self.assertGreaterEqual(len(versions), 2)
        self.assertFalse(versions[0].is_current)  # original v1 preserved, superseded
        self.assertTrue(versions[-1].is_current)

    def test_payment_application_survives_the_source_change(self):
        self._confirm_lowered_to("3", "req-r5-money")
        self.invoice.refresh_from_db()
        self.payment.refresh_from_db()
        # The $400 receipt is intact; $300 applied to the corrected invoice,
        # $100 becomes correction credit - no fabricated cash.
        applied = PaymentApplication.objects.filter(invoice=self.invoice, status=APPLICATION_APPLIED)
        self.assertEqual(sum(int(a.amount_cents) for a in applied), 30000)
        self.assertEqual(self.payment.amount_cents, 40000)
        self.assertEqual(payments.available_funds_cents(self.payment), 10000)
