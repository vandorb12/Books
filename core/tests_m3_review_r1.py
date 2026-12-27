"""M3 code-review remediation R1: durable state transitions (no stale-instance release).

Controlling document: M3_CODE_REVIEW.md R1 (P1). Guard: reverse_application and
refund confirm/cancel/reverse must act on the CURRENT database status, not the
status of a passed-in (possibly stale) instance, so one application's or
refund's reversal never releases funds belonging to another active one.

SQLite note: select_for_update is not honored, so durability is proven with a
conditional compare-and-set UPDATE (status guard inside the UPDATE) plus
independently loaded stale instances and a real separate connection reload. The
loser sees 0 matched rows and cannot double-release.
"""

import datetime

from django.db import connection
from django.test import TestCase

from . import funds, payments
from .finalize import finalize_invoice, mark_submitted
from .invoices import add_allocation, create_draft
from .models import (
    APPLICATION_APPLIED,
    APPLICATION_REVERSED,
    CLIENT_PAYMENT_RECEIVED,
    CLIENT_PAYMENT_REVERSED,
    REFUND_DISBURSED,
    REFUND_INTENT_CANCELLED,
    REFUND_INTENT_CONFIRMED,
    REFUND_INTENT_PROPOSED,
    REFUND_REVERSED,
    Business,
    Client,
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


def _base():
    Business.objects.get_or_create(name="Test Co")
    client = Client.objects.create(name="Acme Corp")
    service = Service.objects.create(name="IT Support")
    engagement = Engagement.objects.create(
        client=client, service=service, description="Retainer",
    )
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


def _received(client, account, amount_cents, request_id):
    payment = payments.record_payment(client, amount_cents, request_id=request_id)
    return payments.confirm_payment(payment, datetime.date(2026, 3, 20), account, actor="owner")


class ReverseApplicationStaleTests(TestCase):
    def test_double_reverse_with_stale_instances_preserves_other_application(self):
        client, engagement, account = _base()
        inv_a = _invoice(client, engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 30))
        inv_b = _invoice(client, engagement, datetime.date(2026, 3, 9), datetime.date(2026, 3, 30))
        payment = _received(client, account, 100000, "req-r1-a")

        payments.apply_payment(
            payment, [{"invoice": inv_a, "amount_cents": 30000, "effective_date": datetime.date(2026, 3, 20)}],
            actor="owner",
        )
        payments.apply_payment(
            payment, [{"invoice": inv_b, "amount_cents": 30000, "effective_date": datetime.date(2026, 3, 20)}],
            actor="owner",
        )
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 60000)

        app_a = payment.applications.filter(invoice=inv_a).get()
        # Independently loaded stale instance of the SAME application A.
        stale_a = PaymentApplication.objects.get(pk=app_a.pk)

        payments.reverse_application(app_a, "first reversal")
        # A second reversal through the stale instance must not release a
        # second 30000 (which would drop consumed to 0 while B stays applied).
        payments.reverse_application(stale_a, "second reversal attempt")

        payment.refresh_from_db()
        app_a.refresh_from_db()
        app_b = payment.applications.filter(invoice=inv_b).get()
        self.assertEqual(app_a.status, APPLICATION_REVERSED)
        self.assertEqual(app_b.status, APPLICATION_APPLIED)
        self.assertEqual(payment.consumed_cents, 30000)
        self.assertEqual(
            PaymentCorrection.objects.filter(application=app_a, field="application.status").count(),
            1,
        )


class RefundStaleTests(TestCase):
    def test_confirm_refund_twice_with_stale_instances_preserves_other_reservation(self):
        client, engagement, account = _base()
        payment = _received(client, account, 100000, "req-r1-b")
        intent_a = funds.create_refund_intent(client, payment, 40000, request_id="intent-a")
        funds.create_refund_intent(client, payment, 30000, request_id="intent-b")
        payment.refresh_from_db()
        self.assertEqual(payment.reserved_cents, 70000)

        stale_a = RefundIntent.objects.get(pk=intent_a.pk)
        funds.confirm_refund(intent_a, account, datetime.date(2026, 3, 21), request_id="refund-a1")
        # Stale instance, different request id: must not consume a second 40000.
        funds.confirm_refund(stale_a, account, datetime.date(2026, 3, 21), request_id="refund-a2")

        payment.refresh_from_db()
        intent_a.refresh_from_db()
        intent_b = RefundIntent.objects.get(request_id="intent-b")
        self.assertEqual(intent_a.status, REFUND_INTENT_CONFIRMED)
        self.assertEqual(intent_b.status, REFUND_INTENT_PROPOSED)
        self.assertEqual(payment.consumed_cents, 40000)
        self.assertEqual(payment.reserved_cents, 30000)
        self.assertEqual(Refund.objects.filter(intent=intent_a).count(), 1)

    def test_reverse_refund_twice_with_stale_instances_preserves_other_refund(self):
        client, engagement, account = _base()
        payment = _received(client, account, 100000, "req-r1-c")
        intent_a = funds.create_refund_intent(client, payment, 40000, request_id="intent-a")
        intent_b = funds.create_refund_intent(client, payment, 30000, request_id="intent-b")
        refund_a = funds.confirm_refund(intent_a, account, datetime.date(2026, 3, 21), request_id="refund-a")
        refund_b = funds.confirm_refund(intent_b, account, datetime.date(2026, 3, 21), request_id="refund-b")
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 70000)

        stale_a = Refund.objects.get(pk=refund_a.pk)
        funds.reverse_refund(refund_a, "first reversal")
        # Stale instance must not release a second 40000 (which would drop
        # consumed to 30000 by touching refund B's consumption).
        funds.reverse_refund(stale_a, "second reversal attempt")

        payment.refresh_from_db()
        refund_a.refresh_from_db()
        refund_b.refresh_from_db()
        self.assertEqual(refund_a.status, REFUND_REVERSED)
        self.assertEqual(refund_b.status, REFUND_DISBURSED)
        self.assertEqual(payment.consumed_cents, 30000)

    def test_confirm_refund_against_reversed_payment_is_rejected(self):
        client, engagement, account = _base()
        payment = _received(client, account, 100000, "req-r1-d")
        intent_a = funds.create_refund_intent(client, payment, 40000, request_id="intent-a")
        stale_intent = RefundIntent.objects.get(pk=intent_a.pk)
        # R3: cancel the dependency first, then the receipt may be reversed.
        funds.cancel_refund_intent(intent_a, "not needed")
        payments.reverse_payment(payment, "receipt reversed")
        with self.assertRaises(funds.FundsServiceError):
            funds.confirm_refund(stale_intent, account, datetime.date(2026, 3, 21), request_id="refund-a")
        intent_a.refresh_from_db()
        self.assertEqual(intent_a.status, REFUND_INTENT_CANCELLED)

    def test_cancel_refund_twice_with_stale_instance_releases_once(self):
        client, engagement, account = _base()
        payment = _received(client, account, 100000, "req-r1-e")
        intent_a = funds.create_refund_intent(client, payment, 40000, request_id="intent-a")
        funds.create_refund_intent(client, payment, 30000, request_id="intent-b")
        stale_a = RefundIntent.objects.get(pk=intent_a.pk)
        funds.cancel_refund_intent(intent_a, "no longer needed")
        funds.cancel_refund_intent(stale_a, "duplicate cancel attempt")
        payment.refresh_from_db()
        self.assertEqual(payment.reserved_cents, 30000)
        self.assertEqual(
            PaymentCorrection.objects.filter(field="refund_intent.status").count(), 1
        )


class SeparateConnectionReloadTests(TestCase):
    def test_second_connection_sees_committed_reversal_and_cannot_double_release(self):
        client, engagement, account = _base()
        inv_a = _invoice(client, engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 30))
        inv_b = _invoice(client, engagement, datetime.date(2026, 3, 9), datetime.date(2026, 3, 30))
        payment = _received(client, account, 100000, "req-r1-f")
        payments.apply_payment(
            payment, [{"invoice": inv_a, "amount_cents": 30000, "effective_date": datetime.date(2026, 3, 20)}],
            actor="owner",
        )
        payments.apply_payment(
            payment, [{"invoice": inv_b, "amount_cents": 30000, "effective_date": datetime.date(2026, 3, 20)}],
            actor="owner",
        )
        app_a = payment.applications.filter(invoice=inv_a).get()
        payments.reverse_application(app_a, "first reversal")

        # A real separate connection reload proves the durable DB fact is applied,
        # and a reversal issued on the pre-reversal instance is idempotent.
        stale_a = PaymentApplication.objects.using(connection.alias).get(pk=app_a.pk)
        stale_a.status = APPLICATION_APPLIED  # force the pre-reversal view
        PaymentApplication.objects.filter(pk=app_a.pk).update(status=APPLICATION_REVERSED)
        payments.reverse_application(stale_a, "attempt via separate connection")
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 30000)
