"""M3 round-2 B6: durable request-fact comparison on retry.

propose_funded_correction and confirm_payment must only treat a repeated
submission as an idempotent retry when the durable facts match. A changed edit
(different invoice, mode, reason, due date, corrected snapshot, receipt date or
receiving account) is a conflicting operation, not a retry, and is rejected so the
owner is routed to cancel/review or the auditable correction flow.
"""

import datetime

from django.test import TestCase

from . import funded_corrections, payments
from .corrections import record_retraction
from .models import (
    CLIENT_PAYMENT_RECEIVED,
    FUNDED_CORRECTION_MODE_REPLACEMENT,
    FUNDED_CORRECTION_MODE_SAME_NUMBER,
    FundedCorrectionProposal,
)
from .payments import PaymentServiceError
from .tests_m3_004 import _apply, _finalize, _make_base, _received


class B6ProposalRetryTest(TestCase):
    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10")
        self.payment = _received(self.client_obj, self.account, 40000, "req-b6-pay")
        _apply(self.payment, self.invoice, 40000)
        record_retraction(self.invoice, datetime.datetime(2026, 3, 25, tzinfo=datetime.timezone.utc), "B6")

    def _propose(self, reason, request_id, mode=FUNDED_CORRECTION_MODE_REPLACEMENT):
        return funded_corrections.propose_funded_correction(
            self.invoice, mode=mode, reason=reason, actor="owner",
            request_id=request_id,
        )

    def test_identical_retry_returns_same_proposal(self):
        first = self._propose("Overbilled.", "req-b6-p1")
        again = self._propose("Overbilled.", "req-b6-p1")
        self.assertEqual(first.pk, again.pk)
        self.assertEqual(FundedCorrectionProposal.objects.count(), 1)

    def test_changed_reason_same_identity_rejected(self):
        self._propose("Overbilled.", "req-b6-p1")
        with self.assertRaises(funded_corrections.FundedCorrectionError):
            self._propose("Wrong period.", "req-b6-p1")
        self.assertEqual(FundedCorrectionProposal.objects.count(), 1)

    def test_new_identity_different_facts_rejected(self):
        self._propose("Overbilled.", "req-b6-p1")
        with self.assertRaises(funded_corrections.FundedCorrectionError):
            self._propose("Different reason.", "req-b6-p2")
        self.assertEqual(FundedCorrectionProposal.objects.count(), 1)

    def test_reused_identity_for_other_invoice_rejected(self):
        self._propose("Overbilled.", "req-b6-p1")
        other = _finalize(self.client_obj, self.engagement, datetime.date(2026, 4, 2), datetime.date(2026, 4, 17), "6")
        other_pay = _received(self.client_obj, self.account, 30000, "req-b6-other")
        _apply(other_pay, other, 30000)
        record_retraction(other, datetime.datetime(2026, 4, 25, tzinfo=datetime.timezone.utc), "B6o")
        with self.assertRaises(funded_corrections.FundedCorrectionError):
            funded_corrections.propose_funded_correction(
                other, mode=FUNDED_CORRECTION_MODE_REPLACEMENT, reason="Overbilled.",
                actor="owner", request_id="req-b6-p1",
            )  # reused id, different original
        self.assertEqual(FundedCorrectionProposal.objects.filter(original=other).count(), 0)


class B6ConfirmPaymentRetryTest(TestCase):
    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.payment = payments.record_payment(self.client_obj, 50000, request_id="req-b6-cp")

    def test_same_facts_idempotent(self):
        payments.confirm_payment(self.payment, datetime.date(2026, 3, 20), self.account, actor="owner")
        again = payments.confirm_payment(self.payment, datetime.date(2026, 3, 20), self.account, actor="owner")
        self.assertEqual(again.status, CLIENT_PAYMENT_RECEIVED)
        again.refresh_from_db()
        self.assertEqual(again.received_on, datetime.date(2026, 3, 20))

    def test_conflicting_facts_rejected(self):
        payments.confirm_payment(self.payment, datetime.date(2026, 3, 20), self.account, actor="owner")
        with self.assertRaises(PaymentServiceError):
            payments.confirm_payment(self.payment, datetime.date(2026, 3, 21), self.personal, actor="owner")
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.received_on, datetime.date(2026, 3, 20))
        self.assertEqual(self.payment.destination_account_id, self.account.pk)
