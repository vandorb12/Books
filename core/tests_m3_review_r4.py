"""M3 code-review remediation R4: stable operation identity for browser submissions.

Controlling document: M3_CODE_REVIEW.md R4 (P1). A replayed POST must reuse the
rendered operation identity (idempotent durable result), reuse with different
facts must be rejected, and legitimate separate equal operations with new ids
must stay possible. Covers record, apply, refund create/confirm and funded
proposal identities.
"""

import datetime

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from . import funds, payments
from .finalize import finalize_invoice, mark_submitted
from .invoices import add_allocation, create_draft
from .models import (
    Business,
    Client,
    ClientPayment,
    EffectiveRate,
    Engagement,
    FUNDING_KIND_CREDIT,
    FUNDING_KIND_DIRECT,
    FinancialAccount,
    PaymentApplication,
    RefundIntent,
    Service,
    WorkWeek,
    WORK_WEEK_CONFIRMED,
)


def _base():
    Business.objects.get_or_create(name="Test Co")
    client = Client.objects.create(name="Acme Corp")
    service = Service.objects.create(name="IT Support")
    engagement = Engagement.objects.create(client=client, service=service, description="Retainer")
    EffectiveRate.objects.create(
        engagement=engagement, effective_from=datetime.date(2026, 1, 1), hourly_cents=10000
    )
    account = FinancialAccount.objects.create(
        name="Business Checking", account_type="bank", ownership="business"
    )
    return client, engagement, account


def _invoice(client, engagement, week_start, due_date):
    week = WorkWeek.objects.create(
        engagement=engagement, service_start_date=week_start,
        service_end_date=week_start + datetime.timedelta(days=4),
        baseline_hours=10, status=WORK_WEEK_CONFIRMED,
        confirmed_at=datetime.datetime(2026, 3, 1, 12, 0, tzinfo=datetime.timezone.utc),
    )
    draft = create_draft(client)
    add_allocation(draft, week)
    invoice = finalize_invoice(draft, due_date)
    mark_submitted(invoice, f"BILL-{invoice.pk}")
    return invoice


class ServiceIdentityTests(TestCase):
    def test_record_payment_replay_same_id_rejected_if_facts_differ(self):
        client, engagement, account = _base()
        first = payments.record_payment(client, 10000, request_id="rec-1")
        again = payments.record_payment(client, 10000, request_id="rec-1")
        self.assertEqual(first.pk, again.pk)
        self.assertEqual(ClientPayment.objects.count(), 1)
        # Reusing the identity with a different amount is rejected.
        with self.assertRaises(payments.PaymentServiceError):
            payments.record_payment(client, 20000, request_id="rec-1")
        self.assertEqual(ClientPayment.objects.count(), 1)

    def test_record_payment_separate_equal_payments_allowed(self):
        client, engagement, account = _base()
        payments.record_payment(client, 10000, notice_date=datetime.date(2026, 3, 20), request_id="rec-a")
        payments.record_payment(client, 10000, notice_date=datetime.date(2026, 3, 20), request_id="rec-b")
        self.assertEqual(ClientPayment.objects.count(), 2)

    def test_apply_payment_replay_same_id_is_idempotent(self):
        client, engagement, account = _base()
        invoice = _invoice(client, engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 30))
        payment = payments.record_payment(client, 100000, request_id="pay-1")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), account)
        created = payments.apply_payment(
            payment, [{"invoice": invoice, "amount_cents": 40000, "effective_date": datetime.date(2026, 3, 20)}],
            actor="owner", request_id="apply-1",
        )
        replay = payments.apply_payment(
            payment, [{"invoice": invoice, "amount_cents": 40000, "effective_date": datetime.date(2026, 3, 20)}],
            actor="owner", request_id="apply-1",
        )
        self.assertEqual(PaymentApplication.objects.count(), 1)
        self.assertEqual({a.pk for a in created}, {a.pk for a in replay})
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 40000)  # not double-consumed

    def test_apply_payment_same_id_different_facts_rejected(self):
        client, engagement, account = _base()
        invoice = _invoice(client, engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 30))
        payment = payments.record_payment(client, 100000, request_id="pay-2")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), account)
        payments.apply_payment(
            payment, [{"invoice": invoice, "amount_cents": 40000, "effective_date": datetime.date(2026, 3, 20)}],
            actor="owner", request_id="apply-2",
        )
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(
                payment, [{"invoice": invoice, "amount_cents": 50000, "effective_date": datetime.date(2026, 3, 20)}],
                actor="owner", request_id="apply-2",
            )
        self.assertEqual(PaymentApplication.objects.count(), 1)

    def test_record_payment_replay_differs_on_notice_or_evidence_rejected(self):
        client, engagement, account = _base()
        payments.record_payment(
            client, 10000, notice_date=datetime.date(2026, 3, 20),
            reference="BANK-1", evidence_note="wire", request_id="rec-ev",
        )
        # Same identity but a different evidence reference is a different fact.
        with self.assertRaises(payments.PaymentServiceError):
            payments.record_payment(
                client, 10000, notice_date=datetime.date(2026, 3, 20),
                reference="BANK-2", evidence_note="wire", request_id="rec-ev",
            )
        # Same identity but a different notice date is rejected too.
        with self.assertRaises(payments.PaymentServiceError):
            payments.record_payment(
                client, 10000, notice_date=datetime.date(2026, 3, 21),
                reference="BANK-1", evidence_note="wire", request_id="rec-ev",
            )
        self.assertEqual(ClientPayment.objects.count(), 1)

    def test_apply_payment_replay_differs_on_effective_date_rejected(self):
        client, engagement, account = _base()
        invoice = _invoice(client, engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 30))
        payment = payments.record_payment(client, 100000, request_id="pay-ed")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), account)
        payments.apply_payment(
            payment, [{"invoice": invoice, "amount_cents": 40000, "effective_date": datetime.date(2026, 3, 20)}],
            actor="owner", request_id="apply-ed",
        )
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(
                payment, [{"invoice": invoice, "amount_cents": 40000, "effective_date": datetime.date(2026, 3, 21)}],
                actor="owner", request_id="apply-ed",
            )
        self.assertEqual(PaymentApplication.objects.count(), 1)

    def test_apply_payment_replay_differs_on_funding_kind_rejected(self):
        client, engagement, account = _base()
        invoice = _invoice(client, engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 30))
        payment = payments.record_payment(client, 100000, request_id="pay-fk")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), account)
        payments.apply_payment(
            payment,
            [{"invoice": invoice, "amount_cents": 40000, "effective_date": datetime.date(2026, 3, 20),
              "funding_kind": FUNDING_KIND_DIRECT}],
            actor="owner", request_id="apply-fk",
        )
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(
                payment,
                [{"invoice": invoice, "amount_cents": 40000, "effective_date": datetime.date(2026, 3, 20),
                  "funding_kind": FUNDING_KIND_CREDIT}],
                actor="owner", request_id="apply-fk",
            )
        self.assertEqual(PaymentApplication.objects.count(), 1)

    def test_refund_identity_replay_differs_on_source_or_note_rejected(self):
        client, engagement, account = _base()
        personal = FinancialAccount.objects.create(name="Personal", account_type="bank", ownership="personal")
        payment = payments.record_payment(client, 100000, request_id="pay-ref")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), account)
        funds.create_refund_intent(
            client, payment, 30000, request_id="ref-intent",
            intended_source_account=account, note="overpaid", actor="owner",
        )
        with self.assertRaises(funds.FundsServiceError):
            funds.create_refund_intent(
                client, payment, 30000, request_id="ref-intent",
                intended_source_account=personal, note="overpaid", actor="owner",
            )
        with self.assertRaises(funds.FundsServiceError):
            funds.create_refund_intent(
                client, payment, 30000, request_id="ref-intent",
                intended_source_account=account, note="different reason", actor="owner",
            )
        self.assertEqual(RefundIntent.objects.count(), 1)

    def test_refund_confirm_replay_differs_on_evidence_rejected(self):
        client, engagement, account = _base()
        payment = payments.record_payment(client, 100000, request_id="pay-ref2")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), account)
        intent = funds.create_refund_intent(client, payment, 30000, request_id="ref-intent2", actor="owner")
        funds.confirm_refund(
            intent, account, datetime.date(2026, 3, 22), request_id="ref-confirm",
            evidence_reference="BANK-1", evidence_note="seen in statement", actor="owner",
        )
        with self.assertRaises(funds.FundsServiceError):
            funds.confirm_refund(
                intent, account, datetime.date(2026, 3, 22), request_id="ref-confirm",
                evidence_reference="BANK-2", evidence_note="seen in statement", actor="owner",
            )
        self.assertEqual(RefundIntent.objects.count(), 1)


class HttpIdentityTests(TestCase):
    def setUp(self):
        self.client_obj, self.engagement, self.account = _base()
        self.invoice = _invoice(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 30))
        User.objects.create_user(username="owner", password="pw-12345")
        self.client.login(username="owner", password="pw-12345")

    def test_payment_record_replay_same_request_id_creates_one_payment(self):
        payload = {
            "client": self.client_obj.pk, "amount": "150.00",
            "notice_date": "2026-03-19", "reference": "X", "request_id": "http-rec-1",
        }
        self.client.post(reverse("payment_record"), payload)
        self.client.post(reverse("payment_record"), payload)
        self.assertEqual(ClientPayment.objects.count(), 1)

    def test_payment_apply_replay_same_request_id_creates_one_application(self):
        payment = payments.record_payment(self.client_obj, 100000, request_id="http-pay-1")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), self.account)
        payload = {
            "effective_date": "2026-03-20", f"apply_{self.invoice.pk}": "400.00", "request_id": "http-apply-1",
        }
        self.client.post(reverse("payment_apply", kwargs={"pk": payment.pk}), payload)
        self.client.post(reverse("payment_apply", kwargs={"pk": payment.pk}), payload)
        self.assertEqual(PaymentApplication.objects.count(), 1)
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 40000)

    def test_refund_create_replay_same_request_id_creates_one_intent(self):
        payment = payments.record_payment(self.client_obj, 100000, request_id="http-pay-2")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), self.account)
        payload = {"amount": "60.00", "request_id": "http-ref-1"}
        self.client.post(reverse("refund_create", kwargs={"pk": payment.pk}), payload)
        self.client.post(reverse("refund_create", kwargs={"pk": payment.pk}), payload)
        self.assertEqual(RefundIntent.objects.count(), 1)
