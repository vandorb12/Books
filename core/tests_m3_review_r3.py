"""M3 code-review remediation R3: reversed receipts cannot fund refund disbursement.

Controlling document: M3_CODE_REVIEW.md R3 (P1). A receipt with active refund
dependencies (proposed intents or disbursed refunds) must not be reversed out
from under them; the owner must cancel intents or reverse refunds first, and a
reversal must not imply cash moved. confirm_refund requires a live received
payment (delivered with R1).
"""

import datetime

from django.test import TestCase

from . import funds, payments
from .models import (
    CLIENT_PAYMENT_RECEIVED,
    CLIENT_PAYMENT_REVERSED,
    REFUND_DISBURSED,
    REFUND_INTENT_CANCELLED,
    REFUND_INTENT_PROPOSED,
    REFUND_REVERSED,
    Business,
    Client,
    ClientPayment,
    FinancialAccount,
    Refund,
    RefundIntent,
)


def _base():
    Business.objects.get_or_create(name="Test Co")
    client = Client.objects.create(name="Acme Corp")
    account = FinancialAccount.objects.create(
        name="Business Checking", account_type="bank", ownership="business"
    )
    return client, account


def _received(client, account, amount_cents, request_id):
    payment = payments.record_payment(client, amount_cents, request_id=request_id)
    return payments.confirm_payment(payment, datetime.date(2026, 3, 20), account, actor="owner")


class ReversePaymentRefundDependencyTests(TestCase):
    def test_reversal_blocked_while_proposed_intent_open(self):
        client, account = _base()
        payment = _received(client, account, 100000, "req-r3-1")
        funds.create_refund_intent(client, payment, 40000, request_id="intent-a")
        with self.assertRaises(payments.PaymentServiceError):
            payments.reverse_payment(payment, "attempt")
        payment.refresh_from_db()
        intent = RefundIntent.objects.get(request_id="intent-a")
        self.assertEqual(payment.status, CLIENT_PAYMENT_RECEIVED)
        self.assertEqual(intent.status, REFUND_INTENT_PROPOSED)

    def test_reversal_blocked_while_disbursed_refund_open(self):
        client, account = _base()
        payment = _received(client, account, 100000, "req-r3-2")
        intent = funds.create_refund_intent(client, payment, 40000, request_id="intent-a")
        funds.confirm_refund(intent, account, datetime.date(2026, 3, 21), request_id="refund-a")
        with self.assertRaises(payments.PaymentServiceError):
            payments.reverse_payment(payment, "attempt")
        payment.refresh_from_db()
        refund = Refund.objects.get(request_id="refund-a")
        self.assertEqual(payment.status, CLIENT_PAYMENT_RECEIVED)
        self.assertEqual(refund.status, REFUND_DISBURSED)

    def test_reversal_allowed_after_cancelling_intent(self):
        client, account = _base()
        payment = _received(client, account, 100000, "req-r3-3")
        intent = funds.create_refund_intent(client, payment, 40000, request_id="intent-a")
        funds.cancel_refund_intent(intent, "not needed")
        payments.reverse_payment(payment, "bad receipt")
        payment.refresh_from_db()
        intent.refresh_from_db()
        self.assertEqual(payment.status, CLIENT_PAYMENT_REVERSED)
        self.assertEqual(intent.status, REFUND_INTENT_CANCELLED)

    def test_reversal_allowed_after_reversing_refund(self):
        client, account = _base()
        payment = _received(client, account, 100000, "req-r3-4")
        intent = funds.create_refund_intent(client, payment, 40000, request_id="intent-a")
        refund = funds.confirm_refund(intent, account, datetime.date(2026, 3, 21), request_id="refund-a")
        funds.reverse_refund(refund, "refund was wrong")
        payments.reverse_payment(payment, "bad receipt")
        payment.refresh_from_db()
        refund.refresh_from_db()
        self.assertEqual(payment.status, CLIENT_PAYMENT_REVERSED)
        self.assertEqual(refund.status, REFUND_REVERSED)

    def test_confirm_refund_rejected_after_dependency_cancel_and_reversal(self):
        client, account = _base()
        payment = _received(client, account, 100000, "req-r3-5")
        intent = funds.create_refund_intent(client, payment, 40000, request_id="intent-a")
        stale_intent = RefundIntent.objects.get(pk=intent.pk)
        funds.cancel_refund_intent(intent, "not needed")
        payments.reverse_payment(payment, "bad receipt")
        with self.assertRaises(funds.FundsServiceError):
            funds.confirm_refund(stale_intent, account, datetime.date(2026, 3, 21), request_id="refund-a")
        payment.refresh_from_db()
        self.assertEqual(payment.status, CLIENT_PAYMENT_REVERSED)
        self.assertEqual(Refund.objects.filter(request_id="refund-a").count(), 0)
