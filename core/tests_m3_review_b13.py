"""M3 round-2 review B1/B2/B3: correction-origin credit source conservation.

Controlling document: M3_CODE_REVIEW.md B1 (ordinary funds may not consume a
distinct credit pool), B2 (whole-credit apply/refund/cancel/reversal is durable
and idempotent, never double-counting or losing the freed credit), B3 (multiple
credit origins keep per-source durable links and a refund intent reserves exact
pool headroom). Rules: M3_M4_HANDOFF.md line 20/23; M3-003 behaviors 2/4/5;
M3-004 design4/F3. Money is integer USD cents; no ledger posting in M3.
"""

import datetime

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from . import funds, payments
from .funds import FundsServiceError
from .models import (
    APPLICATION_APPLIED,
    CLIENT_PAYMENT_RECEIVED,
    CorrectionCredit,
    FUNDING_KIND_CREDIT,
    PaymentApplication,
    RefundIntent,
)
from .payments import PaymentServiceError
from .tests_m3_004 import _finalize, _make_base, _received


class _CreditFixture(TestCase):
    def _base(self, request_id):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice1 = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10")
        self.payment = _received(self.client_obj, self.account, 100000, request_id)
        payments.apply_payment(self.payment, [{"invoice": self.invoice1, "amount_cents": 80000, "effective_date": datetime.date(2026, 3, 20)}], actor="owner")
        self.payment.refresh_from_db()

    def _add_credit(self, amount_cents):
        return CorrectionCredit.objects.create(payment=self.payment, amount_cents=amount_cents, remaining_cents=amount_cents)

    def _invoice2(self, hours="3", start=datetime.date(2026, 4, 6)):
        return _finalize(self.client_obj, self.engagement, start, start + datetime.timedelta(days=15), hours)


class B1PoolBoundaryTest(_CreditFixture):
    def setUp(self):
        self._base("req-b1")
        self._add_credit(12000)
        self._add_credit(8000)
        self.payment.refresh_from_db()

    def test_ordinary_apply_cannot_consume_credit_pool(self):
        invoice2 = self._invoice2("3")
        with self.assertRaises(PaymentServiceError):
            funds.apply_available_funds(self.payment, [{"invoice": invoice2, "amount_cents": 20000, "effective_date": datetime.date(2026, 4, 20)}], actor="owner")
        self.payment.refresh_from_db()
        self.assertEqual(funds.correction_credit_remaining_cents(self.payment), 20000)
        self.assertEqual(PaymentApplication.objects.filter(invoice=invoice2, status=APPLICATION_APPLIED).count(), 0)

    def test_ordinary_apply_within_other_headroom_is_allowed(self):
        payment = _received(self.client_obj, self.account, 100000, "req-b1b")
        big_invoice = self._invoice2("10")
        payments.apply_payment(payment, [{"invoice": big_invoice, "amount_cents": 50000, "effective_date": datetime.date(2026, 3, 20)}], actor="owner")
        CorrectionCredit.objects.create(payment=payment, amount_cents=20000, remaining_cents=20000)
        payment.refresh_from_db()
        invoice2 = self._invoice2("3", start=datetime.date(2026, 5, 6))
        apps = funds.apply_available_funds(payment, [{"invoice": invoice2, "amount_cents": 30000, "effective_date": datetime.date(2026, 4, 20)}], actor="owner")
        self.assertIsNone(apps[0].correction_credit_id)
        self.assertNotEqual(apps[0].funding_kind, FUNDING_KIND_CREDIT)
        payment.refresh_from_db()
        self.assertEqual(funds.correction_credit_remaining_cents(payment), 20000)
        with self.assertRaises(PaymentServiceError):
            funds.apply_available_funds(payment, [{"invoice": self._invoice2("1", start=datetime.date(2026, 6, 6)), "amount_cents": 100, "effective_date": datetime.date(2026, 4, 20)}], actor="owner")


class B2CreditIdempotenceTest(_CreditFixture):
    def setUp(self):
        self._base("req-b2")
        self.credit = self._add_credit(20000)
        self.payment.refresh_from_db()

    def test_apply_correction_credit_replay_is_durable(self):
        invoice2 = self._invoice2("3")
        first = funds.apply_correction_credit(self.payment, invoice2, 20000, datetime.date(2026, 4, 20), actor="owner", request_id="req-b2-apply")
        self.payment.refresh_from_db()
        self.credit.refresh_from_db()
        consumed_after_first = int(self.payment.consumed_cents)
        again = funds.apply_correction_credit(self.payment, invoice2, 20000, datetime.date(2026, 4, 20), actor="owner", request_id="req-b2-apply")
        self.payment.refresh_from_db()
        self.credit.refresh_from_db()
        self.assertEqual([a.pk for a in again], [a.pk for a in first])
        self.assertEqual(int(self.payment.consumed_cents), consumed_after_first)
        self.assertEqual(self.credit.remaining_cents, 0)
        self.assertEqual(self.payment.consumed_cents, 100000)

    def test_reverse_credit_application_restores_credit(self):
        invoice2 = self._invoice2("3")
        app = funds.apply_correction_credit(self.payment, invoice2, 20000, datetime.date(2026, 4, 20), actor="owner", request_id="req-b2-rev")[0]
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.remaining_cents, 0)
        payments.reverse_application(app, "relocate", actor="owner")
        self.payment.refresh_from_db()
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.remaining_cents, 20000)
        self.assertEqual(funds.correction_credit_remaining_cents(self.payment), 20000)
        self.assertEqual(int(self.payment.consumed_cents), 80000)

    def test_refund_confirm_then_reverse_restores_credit_once(self):
        intent = funds.create_refund_intent(self.client_obj, self.payment, 20000, request_id="req-b2-intent", intended_source_account=self.account, correction_credit=self.credit)
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.remaining_cents, 0)  # reserved headroom (B3)
        refund = funds.confirm_refund(intent, self.account, datetime.date(2026, 4, 2), request_id="req-b2-confirm", actor="owner")
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.remaining_cents, 0)
        funds.reverse_refund(refund, "wrong refund", actor="owner")
        self.credit.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.credit.remaining_cents, 20000)
        self.assertEqual(int(self.payment.consumed_cents), 80000)

    def test_cancel_intent_restores_credit(self):
        funds.create_refund_intent(self.client_obj, self.payment, 20000, request_id="req-b2-cancel", intended_source_account=self.account, correction_credit=self.credit)
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.remaining_cents, 0)
        intent = self.payment.refund_intents.get(request_id="req-b2-cancel")
        funds.cancel_refund_intent(intent, "not needed", actor="owner")
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.remaining_cents, 20000)


class B3MultipleOriginsTest(_CreditFixture):
    def setUp(self):
        self._base("req-b3")
        self.credit_a = self._add_credit(12000)
        self.credit_b = self._add_credit(8000)
        self.payment.refresh_from_db()

    def test_multiple_origins_preserved_per_source(self):
        invoice2 = self._invoice2("3")
        apps = funds.apply_correction_credit(self.payment, invoice2, 20000, datetime.date(2026, 4, 20), actor="owner")
        self.assertEqual(len(apps), 2)
        linked = {a.correction_credit_id for a in apps}
        self.assertEqual(linked, {self.credit_a.pk, self.credit_b.pk})
        for app in apps:
            self.assertEqual(app.funding_kind, FUNDING_KIND_CREDIT)
            self.assertEqual(app.status, APPLICATION_APPLIED)
        self.credit_a.refresh_from_db()
        self.credit_b.refresh_from_db()
        self.assertEqual(self.credit_a.remaining_cents, 0)
        self.assertEqual(self.credit_b.remaining_cents, 0)

    def test_refund_intent_reserves_pool_headroom(self):
        funds.create_refund_intent(self.client_obj, self.payment, 12000, request_id="req-b3-intent", intended_source_account=self.account, correction_credit=self.credit_a)
        self.payment.refresh_from_db()
        self.assertEqual(funds.correction_credit_remaining_cents(self.payment), 8000)
        invoice2 = self._invoice2("3")
        with self.assertRaises(PaymentServiceError):
            funds.apply_available_funds(self.payment, [{"invoice": invoice2, "amount_cents": 12000, "effective_date": datetime.date(2026, 4, 20)}], actor="owner")
        intent = self.payment.refund_intents.get(request_id="req-b3-intent")
        funds.cancel_refund_intent(intent, "not needed", actor="owner")
        self.payment.refresh_from_db()
        self.assertEqual(funds.correction_credit_remaining_cents(self.payment), 20000)


class B1FundingSourceHttpTest(TestCase):
    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice1 = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10")
        self.payment = _received(self.client_obj, self.account, 100000, "req-b1http")
        payments.apply_payment(self.payment, [{"invoice": self.invoice1, "amount_cents": 80000, "effective_date": datetime.date(2026, 3, 20)}], actor="owner")
        self.credit = CorrectionCredit.objects.create(payment=self.payment, amount_cents=20000, remaining_cents=20000)
        self.payment.refresh_from_db()
        User.objects.create_user(username="owner", password="pw-12345")
        self.client.login(username="owner", password="pw-12345")

    def test_get_shows_funding_source_choice(self):
        resp = self.client.get(reverse("payment_apply", kwargs={"pk": self.payment.pk}))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Funding source")
        self.assertContains(resp, "Correction credit")

    def test_ordinary_source_cannot_consume_credit_pool(self):
        resp = self.client.post(
            reverse("payment_apply", kwargs={"pk": self.payment.pk}),
            {"effective_date": "2026-03-25", f"apply_{self.invoice1.pk}": "200.00", f"source_invoice_{self.invoice1.pk}": "other", "request_id": "apply-b1-ord"},
        )
        self.assertEqual(resp.status_code, 200)  # re-rendered with a form error
        self.assertContains(resp, "Advance/other funds have only")
        self.payment.refresh_from_db()
        self.assertEqual(PaymentApplication.objects.filter(invoice=self.invoice1, status=APPLICATION_APPLIED).count(), 1)
        self.assertEqual(funds.correction_credit_remaining_cents(self.payment), 20000)

    def test_chosen_credit_source_applies_and_links(self):
        resp = self.client.post(
            reverse("payment_apply", kwargs={"pk": self.payment.pk}),
            {"effective_date": "2026-03-25", f"apply_{self.invoice1.pk}": "200.00", f"source_invoice_{self.invoice1.pk}": str(self.credit.pk), "request_id": "apply-b1-cre"},
        )
        self.assertEqual(resp.status_code, 302)
        app = PaymentApplication.objects.filter(invoice=self.invoice1, status=APPLICATION_APPLIED).order_by("-pk").first()
        self.assertEqual(app.funding_kind, FUNDING_KIND_CREDIT)
        self.assertEqual(app.correction_credit_id, self.credit.pk)
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.remaining_cents, 0)

    def test_refund_can_choose_credit_source(self):
        resp = self.client.post(
            reverse("refund_create", kwargs={"pk": self.payment.pk}),
            {"amount": "150.00", "correction_credit": str(self.credit.pk), "request_id": "refund-b1-cre"},
        )
        self.assertEqual(resp.status_code, 302)
        intent = RefundIntent.objects.filter(payment=self.payment).order_by("-pk").first()
        self.assertEqual(intent.correction_credit_id, self.credit.pk)
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.remaining_cents, 5000)  # reserved headroom

    def test_refund_rejects_more_than_credit_remaining(self):
        resp = self.client.post(
            reverse("refund_create", kwargs={"pk": self.payment.pk}),
            {"amount": "250.00", "correction_credit": str(self.credit.pk), "request_id": "refund-b1-over"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(RefundIntent.objects.filter(request_id="refund-b1-over").exists())
        self.credit.refresh_from_db()
        self.assertEqual(self.credit.remaining_cents, 20000)
