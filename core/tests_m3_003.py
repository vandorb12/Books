"""M3-003 tests: available client funds, credits/advances and refunds (C1–C6).

Controlling documents: M3_003_TICKET.md acceptance C1–C6, behavior 1–5;
M3_ROADMAP.md (DEC-M3-RECEIPT-001); M3_M4_HANDOFF.md (funding provenance,
refund-vs-intent, correction atomicity); M0_ACCOUNTING_CONTRACT.md (overpayment
credit vs intentional advance vs refund). Money is integer USD cents; no ledger
posting exists in M3. Concurrency is proven through the shared reservation
counter (a conditional UPDATE), not parallel threads, so the SQLite single
connection stays valid.
"""

import datetime
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from . import funds, payments
from .finalize import finalize_invoice, mark_submitted
from .invoices import add_allocation, create_draft
from .models import (
    CLIENT_PAYMENT_RECEIVED,
    FUNDING_KIND_ADVANCE,
    FUNDING_KIND_CREDIT,
    FUNDING_KIND_DIRECT,
    FUND_PURPOSE_ACCIDENTAL_CREDIT,
    FUND_PURPOSE_NEEDS_REVIEW,
    FUND_PURPOSE_SERVICE_ADVANCE,
    REFUND_DISBURSED,
    REFUND_INTENT_CANCELLED,
    REFUND_INTENT_CONFIRMED,
    REFUND_INTENT_PROPOSED,
    REFUND_REVERSED,
    Business,
    Client,
    ClientFundClassification,
    ClientPayment,
    EffectiveRate,
    Engagement,
    FinancialAccount,
    PaymentApplication,
    PaymentCorrection,
    Refund,
    RefundIntent,
    Service,
    WorkWeek,
    WORK_WEEK_CONFIRMED,
)
from .receivables import available_client_funds, invoice_projection


def _make_base():
    Business.objects.get_or_create(name="Test Co")
    client = Client.objects.create(name="Acme Corp")
    other = Client.objects.create(name="Other Co")
    service = Service.objects.create(name="IT Support")
    engagement = Engagement.objects.create(
        client=client, service=service, description="IT Support Retainer",
        expected_weekly_hours=Decimal("40"),
    )
    EffectiveRate.objects.create(
        engagement=engagement, effective_from=datetime.date(2026, 1, 1), hourly_cents=10000
    )
    account = FinancialAccount.objects.create(name="Business Checking", account_type="bank", ownership="business")
    personal = FinancialAccount.objects.create(name="Personal Checking", account_type="bank", ownership="personal")
    return client, other, engagement, account, personal


def _finalize(client, engagement, week_start, due_date, hours="40"):
    week = WorkWeek.objects.create(
        engagement=engagement, service_start_date=week_start,
        service_end_date=week_start + datetime.timedelta(days=4),
        baseline_hours=Decimal(hours), status=WORK_WEEK_CONFIRMED,
        confirmed_at=datetime.datetime(2026, 3, 1, 12, 0, tzinfo=datetime.timezone.utc),
    )
    draft = create_draft(client)
    add_allocation(draft, week)
    invoice = finalize_invoice(draft, due_date)
    mark_submitted(invoice, f"BILL-{invoice.pk}")
    return invoice


def _received(client, account, amount_cents, request_id, received_on=datetime.date(2026, 3, 20)):
    payment = payments.record_payment(client, amount_cents, request_id=request_id)
    return payments.confirm_payment(payment, received_on, account, actor="owner")


def _owner():
    return User.objects.create_user("owner", "o@example.com", "test-password-12345")


class C1_CreditApplyRefundTest(TestCase):
    """C1: $4,200 receipt / $4,000 invoice → $200 credit. Apply $75 elsewhere →
    $125 left. Confirm $125 refund → zero. Original receipt stays $4,200."""

    def setUp(self):
        self.client_obj, self.other, self.engagement, self.account, self.personal = _make_base()
        self.invoice_a = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "40")
        self.invoice_b = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 9), datetime.date(2026, 3, 24), "2")

    def test_credit_then_apply_then_refund(self):
        payment = _received(self.client_obj, self.account, 420000, "req-c1")
        self.assertEqual(payments.invoice_total_cents(self.invoice_a), 400000)

        payments.apply_payment(
            payment, [{"invoice": self.invoice_a, "amount_cents": 400000, "effective_date": datetime.date(2026, 3, 20)}],
            actor="owner",
        )
        payment.refresh_from_db()
        self.assertEqual(payments.available_funds_cents(payment), 20000)

        funds.classify_funds(payment, FUND_PURPOSE_ACCIDENTAL_CREDIT, actor="owner")
        self.assertEqual(funds.funding_kind_for(payment), FUNDING_KIND_CREDIT)

        apps = funds.apply_available_funds(
            payment, [{"invoice": self.invoice_b, "amount_cents": 7500, "effective_date": datetime.date(2026, 3, 21)}],
            actor="owner",
        )
        self.assertEqual(apps[0].funding_kind, FUNDING_KIND_CREDIT)
        payment.refresh_from_db()
        self.assertEqual(payments.available_funds_cents(payment), 12500)

        intent = funds.create_refund_intent(self.client_obj, payment, 12500, request_id="req-c1-refund", actor="owner")
        payment.refresh_from_db()
        self.assertEqual(payments.available_funds_cents(payment), 0)
        self.assertEqual(payment.reserved_cents, 12500)

        refund = funds.confirm_refund(intent, self.personal, datetime.date(2026, 3, 22), request_id="req-c1-confirm", actor="owner")
        payment.refresh_from_db()
        self.assertEqual(payment.amount_cents, 420000)
        self.assertEqual(payment.reserved_cents, 0)
        self.assertEqual(payment.consumed_cents, 420000)
        self.assertEqual(payments.available_funds_cents(payment), 0)
        self.assertEqual(refund.status, REFUND_DISBURSED)
        # The original receipt was never replaced or duplicated.
        self.assertEqual(ClientPayment.objects.count(), 1)


class C2_AdvanceVsCreditTest(TestCase):
    """C2: an intentional service advance stays distinct from a credit; applying
    it reduces availability without a second cash receipt. Uncertain purpose
    remains Needs Review."""

    def setUp(self):
        self.client_obj, self.other, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10")

    def test_advance_application_is_not_a_second_receipt(self):
        payment = _received(self.client_obj, self.account, 10000, "req-c2")
        funds.classify_funds(payment, FUND_PURPOSE_SERVICE_ADVANCE, actor="owner")
        self.assertEqual(funds.funding_kind_for(payment), FUNDING_KIND_ADVANCE)

        apps = funds.apply_available_funds(
            payment, [{"invoice": self.invoice, "amount_cents": 10000, "effective_date": datetime.date(2026, 3, 20)}],
            actor="owner",
        )
        self.assertEqual(apps[0].funding_kind, FUNDING_KIND_ADVANCE)
        self.assertEqual(ClientPayment.objects.count(), 1)
        self.assertEqual(PaymentApplication.objects.count(), 1)
        payment.refresh_from_db()
        self.assertEqual(payments.available_funds_cents(payment), 0)

    def test_uncertain_purpose_stays_needs_review(self):
        payment = _received(self.client_obj, self.account, 10000, "req-c2b")
        self.assertFalse(hasattr(payment, "classification") and payment.classification is not None)
        self.assertEqual(funds.funding_kind_for(payment), FUNDING_KIND_DIRECT)
        cls = funds.classify_funds(payment, FUND_PURPOSE_NEEDS_REVIEW, actor="owner")
        self.assertEqual(cls.purpose, FUND_PURPOSE_NEEDS_REVIEW)


class C3_DistinctSourcesOneInvoiceTest(TestCase):
    """C3: an existing credit and a new receipt fund one invoice through distinct
    sources with exact sums and no double consumption."""

    def setUp(self):
        self.client_obj, self.other, self.engagement, self.account, self.personal = _make_base()
        self.small = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10")
        self.big = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 9), datetime.date(2026, 3, 24), "2")

    def test_credit_and_new_receipt_fund_same_invoice(self):
        # Payment 1: $200 receipt, $100 to a small invoice, $100 remainder becomes a credit.
        first = _received(self.client_obj, self.account, 20000, "req-c3-1")
        payments.apply_payment(first, [{"invoice": self.small, "amount_cents": 10000, "effective_date": datetime.date(2026, 3, 20)}], actor="owner")
        funds.classify_funds(first, FUND_PURPOSE_ACCIDENTAL_CREDIT, actor="owner")
        first.refresh_from_db()
        self.assertEqual(payments.available_funds_cents(first), 10000)

        # Payment 2: brand-new $100 receipt.
        second = _received(self.client_obj, self.account, 10000, "req-c3-2")

        # Fund the big invoice from two distinct sources.
        funds.apply_available_funds(first, [{"invoice": self.big, "amount_cents": 10000, "effective_date": datetime.date(2026, 3, 21)}], actor="owner")
        payments.apply_payment(second, [{"invoice": self.big, "amount_cents": 10000, "effective_date": datetime.date(2026, 3, 21)}], actor="owner")

        proj = invoice_projection(self.big, datetime.date(2026, 3, 25))
        self.assertEqual(proj["applied_cents"], 20000)
        self.assertEqual(proj["balance_cents"], 0)

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.consumed_cents, 20000)  # 100 to small + 100 credit to big
        self.assertEqual(second.consumed_cents, 10000)
        self.assertEqual(first.amount_cents, 20000)
        self.assertEqual(second.amount_cents, 10000)
        self.assertEqual(ClientPayment.objects.count(), 2)


class C4_RefundIntentVsDisbursementTest(TestCase):
    """C4: a refund proposal changes no actual money record. Confirming a
    personal-account refund keeps provenance and invents no business movement."""

    def setUp(self):
        self.client_obj, self.other, self.engagement, self.account, self.personal = _make_base()

    def test_intent_moves_no_money_confirm_records_provenance(self):
        payment = _received(self.client_obj, self.account, 20000, "req-c4")
        intent = funds.create_refund_intent(self.client_obj, payment, 20000, request_id="req-c4-i", actor="owner")
        payment.refresh_from_db()
        self.assertEqual(intent.status, REFUND_INTENT_PROPOSED)
        self.assertEqual(Refund.objects.count(), 0)
        self.assertEqual(payment.consumed_cents, 0)
        self.assertEqual(payment.reserved_cents, 20000)
        self.assertEqual(payments.available_funds_cents(payment), 0)

        refund = funds.confirm_refund(
            intent, self.personal, datetime.date(2026, 3, 22),
            evidence_reference="PERSONAL-REF-1", actor="owner",
        )
        payment.refresh_from_db()
        self.assertEqual(refund.status, REFUND_DISBURSED)
        self.assertEqual(refund.source_account, self.personal)
        self.assertEqual(refund.evidence_reference, "PERSONAL-REF-1")
        self.assertEqual(payment.reserved_cents, 0)
        self.assertEqual(payment.consumed_cents, 20000)
        # The refund was funded from the original business receipt; no new
        # ClientPayment and no business-bank movement is invented.
        self.assertEqual(ClientPayment.objects.count(), 1)


class C5_IdempotencyReservationFailureTest(TestCase):
    """C5: repeated request/confirm is idempotent; a $150 refund and a $150
    application against $200 cannot both consume $300; injected failure rolls
    back funds and the refund together."""

    def setUp(self):
        self.client_obj, self.other, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "20")

    def test_idempotent_intent_and_confirm(self):
        payment = _received(self.client_obj, self.account, 20000, "req-c5")
        a = funds.create_refund_intent(self.client_obj, payment, 20000, request_id="req-c5-i", actor="owner")
        b = funds.create_refund_intent(self.client_obj, payment, 20000, request_id="req-c5-i", actor="owner")
        self.assertEqual(a.pk, b.pk)
        self.assertEqual(RefundIntent.objects.filter(payment=payment).count(), 1)

        r1 = funds.confirm_refund(a, self.account, datetime.date(2026, 3, 22), request_id="req-c5-c", actor="owner")
        r2 = funds.confirm_refund(a, self.account, datetime.date(2026, 3, 22), request_id="req-c5-c", actor="owner")
        self.assertEqual(r1.pk, r2.pk)
        self.assertEqual(Refund.objects.count(), 1)

    def test_refund_and_application_cannot_overspend(self):
        payment = _received(self.client_obj, self.account, 20000, "req-c5-2")
        funds.create_refund_intent(self.client_obj, payment, 15000, request_id="req-c5-2i", actor="owner")
        payment.refresh_from_db()
        # Only $5,000 headroom remains after the refund reservation.
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(
                payment, [{"invoice": self.invoice, "amount_cents": 15000, "effective_date": datetime.date(2026, 3, 21)}],
                actor="owner",
            )
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 0)
        self.assertEqual(payment.reserved_cents, 15000)

    def test_application_then_refund_cannot_overspend(self):
        payment = _received(self.client_obj, self.account, 20000, "req-c5-3")
        payments.apply_payment(
            payment, [{"invoice": self.invoice, "amount_cents": 15000, "effective_date": datetime.date(2026, 3, 21)}],
            actor="owner",
        )
        with self.assertRaises(funds.FundsServiceError):
            funds.create_refund_intent(self.client_obj, payment, 15000, request_id="req-c5-3i", actor="owner")
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 15000)
        self.assertEqual(payment.reserved_cents, 0)

    def test_confirm_failure_rolls_back_reservation_and_refund(self):
        payment = _received(self.client_obj, self.account, 20000, "req-c5-4")
        intent = funds.create_refund_intent(self.client_obj, payment, 20000, request_id="req-c5-4i", actor="owner")
        with mock.patch.object(funds.Refund.objects, "create", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                funds.confirm_refund(intent, self.account, datetime.date(2026, 3, 22), request_id="req-c5-4c", actor="owner")
        payment.refresh_from_db()
        # The reserved→consumed move rolled back with the failed refund.
        self.assertEqual(payment.consumed_cents, 0)
        self.assertEqual(payment.reserved_cents, 20000)
        self.assertEqual(Refund.objects.count(), 0)
        intent.refresh_from_db()
        self.assertEqual(intent.status, REFUND_INTENT_PROPOSED)


class C6_DifferentClientOverRefundCorrectionTest(TestCase):
    """C6: different-client use and over-refund fail; original history survives a
    correction; auth and protected evidence hold."""

    def setUp(self):
        self.client_obj, self.other, self.engagement, self.account, self.personal = _make_base()

    def test_different_client_refund_fails(self):
        payment = _received(self.client_obj, self.account, 20000, "req-c6")
        with self.assertRaises(funds.FundsServiceError):
            funds.create_refund_intent(self.other, payment, 10000, request_id="req-c6-x", actor="owner")

    def test_over_refund_fails(self):
        payment = _received(self.client_obj, self.account, 20000, "req-c6-2")
        with self.assertRaises(funds.FundsServiceError):
            funds.create_refund_intent(self.client_obj, payment, 25000, request_id="req-c6-2i", actor="owner")
        payment.refresh_from_db()
        self.assertEqual(payment.reserved_cents, 0)

    def test_correction_reclassifies_with_audit(self):
        payment = _received(self.client_obj, self.account, 20000, "req-c6-3")
        funds.classify_funds(payment, FUND_PURPOSE_ACCIDENTAL_CREDIT, actor="owner")
        funds.classify_funds(payment, FUND_PURPOSE_SERVICE_ADVANCE, note="It was a contracted advance.", actor="owner")
        payment.refresh_from_db()
        classification = ClientFundClassification.objects.get(payment=payment)
        self.assertEqual(classification.purpose, FUND_PURPOSE_SERVICE_ADVANCE)
        correction = PaymentCorrection.objects.filter(payment=payment, field="classification.purpose").first()
        self.assertIsNotNone(correction)
        self.assertEqual(correction.previous_value, FUND_PURPOSE_ACCIDENTAL_CREDIT)
        self.assertEqual(correction.new_value, FUND_PURPOSE_SERVICE_ADVANCE)

    def test_reverse_refund_preserves_history_and_releases_funds(self):
        payment = _received(self.client_obj, self.account, 20000, "req-c6-4")
        intent = funds.create_refund_intent(self.client_obj, payment, 20000, request_id="req-c6-4i", actor="owner")
        refund = funds.confirm_refund(intent, self.account, datetime.date(2026, 3, 22), request_id="req-c6-4c", actor="owner")
        funds.reverse_refund(refund, reason="Refund was a mistake.", actor="owner")
        payment.refresh_from_db()
        refund.refresh_from_db()
        self.assertEqual(refund.status, REFUND_REVERSED)
        self.assertEqual(payment.consumed_cents, 0)
        self.assertEqual(payments.available_funds_cents(payment), 20000)
        self.assertTrue(PaymentCorrection.objects.filter(payment=payment, field="refund.status").exists())

    def test_anonymous_cannot_reach_funds_or_refund(self):
        payment = _received(self.client_obj, self.account, 20000, "req-c6-5")
        intent = funds.create_refund_intent(self.client_obj, payment, 5000, request_id="req-c6-5i", actor="owner")
        resp = self.client.get(reverse("funds_list"))
        self.assertEqual(resp.status_code, 302)
        self.assertIn("login", resp["Location"])
        resp = self.client.get(reverse("refund_detail", args=[intent.pk]))
        self.assertEqual(resp.status_code, 302)
        self.assertIn("login", resp["Location"])


class AvailableFundsProjectionTest(TestCase):
    """available_client_funds groups real receipts only and shows reserved funds."""

    def setUp(self):
        self.client_obj, self.other, self.engagement, self.account, self.personal = _make_base()

    def test_projection_groups_available_and_reserved(self):
        payment = _received(self.client_obj, self.account, 30000, "req-proj")
        funds.classify_funds(payment, FUND_PURPOSE_ACCIDENTAL_CREDIT, actor="owner")
        funds.create_refund_intent(self.client_obj, payment, 10000, request_id="req-proj-i", actor="owner")
        groups = available_client_funds()
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["client"], self.client_obj)
        self.assertEqual(groups[0]["reserved_cents"], 10000)
        self.assertEqual(groups[0]["available_cents"], 20000)


class GuidedFlowTest(TestCase):
    """HTTP guided flow: classify funds and propose/confirm a refund."""

    def setUp(self):
        self.client_obj, self.other, self.engagement, self.account, self.personal = _make_base()
        self.user = _owner()
        self.client.force_login(self.user)

    def test_classify_and_refund_via_http(self):
        payment = _received(self.client_obj, self.account, 20000, "req-flow")
        resp = self.client.post(
            reverse("funds_classify", args=[payment.pk]),
            {"purpose": FUND_PURPOSE_ACCIDENTAL_CREDIT, "note": "overpaid"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(hasattr(payment, "classification"))

        resp = self.client.post(reverse("refund_create", args=[payment.pk]), {"amount": "200.00", "note": "return excess"})
        self.assertEqual(resp.status_code, 302)
        intent = RefundIntent.objects.get(payment=payment)
        self.assertEqual(intent.status, REFUND_INTENT_PROPOSED)

        resp = self.client.post(
            reverse("refund_confirm", args=[intent.pk]),
            {"source_account": self.account.pk, "disbursed_on": "2026-03-22", "evidence_reference": "BANK-1"},
        )
        self.assertEqual(resp.status_code, 302)
        refund = Refund.objects.get(intent=intent)
        self.assertEqual(refund.status, REFUND_DISBURSED)
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 20000)
