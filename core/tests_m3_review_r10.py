"""M3 code-review remediation R10: correction credit stays distinct from
pre-existing advance funds.

Controlling document: M3_CODE_REVIEW.md R10 (P2). A funded correction that frees
an excess on a receipt already classified as an advance must preserve the
correction-origin amount/identity separately from the existing purpose and
availability, with shared consumption caps and no fabricated receipt. Projections
and later application/refund keep the two portions distinguishable. Rule:
M3-004 design4/F3; M3_M4_HANDOFF.md line 20/23.
"""

import datetime

from django.test import TestCase

from . import corrections, funded_corrections, funds, payments
from .finalize import finalize_invoice
from .funds import FundsServiceError
from .models import (
    APPLICATION_APPLIED,
    CorrectionCredit,
    FUNDING_KIND_ADVANCE,
    FUNDING_KIND_CREDIT,
    FUND_PURPOSE_SERVICE_ADVANCE,
    FUNDED_CORRECTION_MODE_REPLACEMENT,
)
from .tests_m3_004 import _apply, _confirm_replacement, _finalize, _make_base, _received, _set_draft_hours


class CorrectionCreditDistinctTest(TestCase):
    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10")
        self.payment = _received(self.client_obj, self.account, 100000, "req-r10")
        funds.classify_funds(self.payment, FUND_PURPOSE_SERVICE_ADVANCE, note="Advance", actor="owner")
        self.advance_app = _apply(self.payment, self.invoice, 70000, funding_kind=FUNDING_KIND_ADVANCE)
        # Correct down to $500 -> $200 freed becomes a distinct correction credit.
        corrections.record_retraction(self.invoice, datetime.datetime(2026, 3, 25, tzinfo=datetime.timezone.utc), "BILL-RETRACT")
        proposal = funded_corrections.propose_funded_correction(
            self.invoice, mode=FUNDED_CORRECTION_MODE_REPLACEMENT, reason="Overbilled.",
            actor="owner", due_date=datetime.date(2026, 4, 1), request_id="req-r10-prop",
        )
        _set_draft_hours(proposal.replacement, "5")
        finalize_invoice(proposal.replacement, datetime.date(2026, 4, 1))
        _confirm_replacement(proposal)
        self.payment.refresh_from_db()

    def test_freed_credit_is_distinct_from_advance_remainder(self):
        self.payment.refresh_from_db()
        summary = funds.payment_funds_summary(self.payment)
        self.assertEqual(summary["correction_credit_cents"], 20000)
        self.assertEqual(summary["other_available_cents"], 30000)
        self.assertEqual(summary["available_cents"], 50000)
        # The receipt keeps its advance classification; the correction origin is a
        # separate record, not a reclassification of the whole receipt.
        self.assertEqual(funds.funding_kind_for(self.payment), FUNDING_KIND_ADVANCE)
        credit = CorrectionCredit.objects.get(payment=self.payment)
        self.assertEqual(credit.amount_cents, 20000)
        self.assertEqual(credit.remaining_cents, 20000)

    def test_each_portion_applies_distinguishably(self):
        invoice2 = _finalize(self.client_obj, self.engagement, datetime.date(2026, 4, 6), datetime.date(2026, 4, 21), "3")
        invoice3 = _finalize(self.client_obj, self.engagement, datetime.date(2026, 4, 13), datetime.date(2026, 4, 28), "2")
        # Advance remainder (300) applied as an advance, not linked to the credit.
        advance_apps = funds.apply_available_funds(
            self.payment, [{"invoice": invoice2, "amount_cents": 30000, "effective_date": datetime.date(2026, 4, 20)}], actor="owner"
        )
        # Correction credit (200) applied as a linked credit application.
        credit = CorrectionCredit.objects.get(payment=self.payment)
        credit_apps = funds.apply_correction_credit(self.payment, invoice3, 20000, datetime.date(2026, 4, 27), actor="owner")

        self.assertEqual(advance_apps[0].funding_kind, FUNDING_KIND_ADVANCE)
        self.assertIsNone(advance_apps[0].correction_credit_id)
        self.assertEqual(credit_apps[0].funding_kind, FUNDING_KIND_CREDIT)
        self.assertEqual(credit_apps[0].correction_credit_id, credit.pk)
        credit.refresh_from_db()
        self.assertEqual(credit.remaining_cents, 0)
        self.payment.refresh_from_db()
        self.assertEqual(funds.correction_credit_remaining_cents(self.payment), 0)

    def test_apply_correction_credit_rejects_overdraw_with_no_partial_write(self):
        invoice2 = _finalize(self.client_obj, self.engagement, datetime.date(2026, 4, 6), datetime.date(2026, 4, 21), "10")
        with self.assertRaises(FundsServiceError):
            funds.apply_correction_credit(self.payment, invoice2, 25000, datetime.date(2026, 4, 20), actor="owner")
        self.payment.refresh_from_db()
        self.assertEqual(funds.correction_credit_remaining_cents(self.payment), 20000)
        self.assertEqual(PaymentApplicationCount(invoice2), 0)


class CorrectionCreditRefundTest(TestCase):
    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10")
        self.payment = _received(self.client_obj, self.account, 100000, "req-r10-refund")
        funds.classify_funds(self.payment, FUND_PURPOSE_SERVICE_ADVANCE, note="Advance", actor="owner")
        _apply(self.payment, self.invoice, 70000, funding_kind=FUNDING_KIND_ADVANCE)
        corrections.record_retraction(self.invoice, datetime.datetime(2026, 3, 25, tzinfo=datetime.timezone.utc), "BILL-RETRACT")
        proposal = funded_corrections.propose_funded_correction(
            self.invoice, mode=FUNDED_CORRECTION_MODE_REPLACEMENT, reason="Overbilled.",
            actor="owner", due_date=datetime.date(2026, 4, 1), request_id="req-r10-refund-prop",
        )
        _set_draft_hours(proposal.replacement, "5")
        finalize_invoice(proposal.replacement, datetime.date(2026, 4, 1))
        _confirm_replacement(proposal)
        self.payment.refresh_from_db()
        self.credit = CorrectionCredit.objects.get(payment=self.payment)

    def test_refund_consumes_correction_credit_once(self):
        intent = funds.create_refund_intent(
            self.client_obj, self.payment, 20000, request_id="req-r10-refund-intent",
            intended_source_account=self.account, correction_credit=self.credit,
        )
        funds.confirm_refund(intent, self.account, datetime.date(2026, 4, 2), request_id="req-r10-refund-confirm", actor="owner")
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.remaining_cents, 0)
        self.assertEqual(funds.correction_credit_remaining_cents(self.payment), 0)

    def test_refund_rejects_more_than_credit_remaining(self):
        with self.assertRaises(FundsServiceError):
            funds.create_refund_intent(
                self.client_obj, self.payment, 25000, request_id="req-r10-refund-intent2",
                intended_source_account=self.account, correction_credit=self.credit,
            )


def PaymentApplicationCount(invoice):
    from .models import PaymentApplication
    return PaymentApplication.objects.filter(invoice=invoice, status=APPLICATION_APPLIED).count()
