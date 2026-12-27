"""M3 code-review remediation R13: whole-cent service inputs are validated, not
truncated.

Controlling document: M3_CODE_REVIEW.md R13 (P2). record_payment, apply_payment and
create_refund_intent must reject fractional / non-finite / binary-float cent inputs
with a domain error and never write partial state; documented integer or exactly
integral decimal/str representations are accepted. Tests call the cent services
directly (not only dollars_to_cents). Rule: AGENTS.md exact money protocol;
M3-002 P2; M3-003 exact amounts.
"""

import datetime
from decimal import Decimal

from django.test import TestCase

from . import funds, payments
from .models import (
    APPLICATION_APPLIED,
    ClientPayment,
    PaymentApplication,
    RefundIntent,
)
from .payments import PaymentServiceError
from .funds import FundsServiceError
from .tests_m3_004 import _apply, _finalize, _make_base, _received

BAD = [1.5, Decimal("100.5"), float("nan"), float("inf"), 0, -100]


class RecordCentBoundaryTest(TestCase):
    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()

    def test_fractional_and_nonfinite_inputs_rejected_with_no_write(self):
        for bad in BAD:
            with self.assertRaises(PaymentServiceError):
                payments.record_payment(self.client_obj, bad, request_id=f"bad-{bad}")
        self.assertEqual(ClientPayment.objects.count(), 0)

    def test_integral_decimal_and_str_accepted(self):
        p1 = payments.record_payment(self.client_obj, Decimal("1200"), request_id="dec")
        p2 = payments.record_payment(self.client_obj, "2500", request_id="str")
        self.assertEqual(p1.amount_cents, 1200)
        self.assertEqual(p2.amount_cents, 2500)


class ApplyCentBoundaryTest(TestCase):
    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10")
        self.payment = _received(self.client_obj, self.account, 100000, "req-r13-apply")

    def test_fractional_application_amount_rejected_with_no_partial_write(self):
        with self.assertRaises(PaymentServiceError):
            payments.apply_payment(
                self.payment,
                [{"invoice": self.invoice, "amount_cents": 1.5, "effective_date": datetime.date(2026, 3, 20)}],
                actor="owner",
            )
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.consumed_cents, 0)
        self.assertEqual(PaymentApplication.objects.filter(invoice=self.invoice, status=APPLICATION_APPLIED).count(), 0)

    def test_mixed_valid_and_invalid_batch_rolls_back(self):
        with self.assertRaises(PaymentServiceError):
            payments.apply_payment(
                self.payment,
                [
                    {"invoice": self.invoice, "amount_cents": 10000, "effective_date": datetime.date(2026, 3, 20)},
                    {"invoice": self.invoice, "amount_cents": Decimal("50.5"), "effective_date": datetime.date(2026, 3, 20)},
                ],
                actor="owner",
            )
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.consumed_cents, 0)
        self.assertEqual(PaymentApplication.objects.count(), 0)


class RefundCentBoundaryTest(TestCase):
    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.payment = _received(self.client_obj, self.account, 100000, "req-r13-refund")

    def test_fractional_refund_rejected_with_no_reservation(self):
        for bad in [1.5, Decimal("10.5"), float("nan")]:
            with self.assertRaises(FundsServiceError):
                funds.create_refund_intent(self.client_obj, self.payment, bad, request_id=f"r-{bad}")
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.reserved_cents, 0)
        self.assertEqual(RefundIntent.objects.count(), 0)
