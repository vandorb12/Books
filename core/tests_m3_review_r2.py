"""M3 code-review remediation R2: current payment/target facts at the boundary.

Controlling document: M3_CODE_REVIEW.md R2 (P1). A stale instance must not
resurrect a reversed receipt, bypass the invoice cap after a corrected total, or
let separate writers over-apply to one invoice. Guards are durable
compare-and-set transitions and current-row reloads (SQLite-safe).
"""

import datetime
import threading

from django.db import connections
from django.db.utils import OperationalError
from django.test import TestCase, TransactionTestCase

from . import payments
from .finalize import finalize_invoice, mark_submitted
from .invoices import add_allocation, create_draft
from .models import (
    CLIENT_PAYMENT_PENDING,
    CLIENT_PAYMENT_RECEIVED,
    CLIENT_PAYMENT_REVERSED,
    Business,
    Client,
    ClientPayment,
    EffectiveRate,
    Engagement,
    FinancialAccount,
    Invoice,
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


def _invoice(client, engagement, week_start, due_date, hours=10):
    week = WorkWeek.objects.create(
        engagement=engagement, service_start_date=week_start,
        service_end_date=week_start + datetime.timedelta(days=4),
        baseline_hours=hours, status=WORK_WEEK_CONFIRMED,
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


class StalePaymentLifecycleTests(TestCase):
    def test_stale_pending_instance_cannot_resurrect_reversed_receipt(self):
        client, engagement, account = _base()
        payment = payments.record_payment(client, 10000, request_id="req-r2-1")
        stale_pending = ClientPayment.objects.get(pk=payment.pk)
        self.assertEqual(stale_pending.status, CLIENT_PAYMENT_PENDING)
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), account)
        payments.reverse_payment(payment, "bad receipt")
        # Confirming through the stale pending instance must not resurrect it.
        with self.assertRaises(payments.PaymentServiceError):
            payments.confirm_payment(stale_pending, datetime.date(2026, 3, 21), account)
        fresh = ClientPayment.objects.get(pk=payment.pk)
        self.assertEqual(fresh.status, CLIENT_PAYMENT_REVERSED)

    def test_reverse_payment_twice_is_idempotent_single_audit(self):
        client, engagement, account = _base()
        payment = _received(client, account, 10000, "req-r2-2")
        stale = ClientPayment.objects.get(pk=payment.pk)
        payments.reverse_payment(payment, "first")
        payments.reverse_payment(stale, "second attempt")
        fresh = ClientPayment.objects.get(pk=payment.pk)
        self.assertEqual(fresh.status, CLIENT_PAYMENT_REVERSED)
        from .models import PaymentCorrection
        self.assertEqual(
            PaymentCorrection.objects.filter(payment=payment, field="payment.status").count(), 1
        )


class StaleTargetCapTests(TestCase):
    def test_stale_invoice_total_cannot_overapply_after_correction(self):
        client, engagement, account = _base()
        invoice = _invoice(client, engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 30))
        self.assertEqual(payments.invoice_total_cents(invoice), 100000)
        stale_invoice = Invoice.objects.get(pk=invoice.pk)
        # Correct the total in the database to 2000 cents.
        Invoice.objects.filter(pk=invoice.pk).update(frozen_total_cents=2000)
        payment = _received(client, account, 10000, "req-r2-3")
        with self.assertRaises(payments.PaymentServiceError) as ctx:
            payments.apply_payment(
                payment, [{"invoice": stale_invoice, "amount_cents": 5000, "effective_date": datetime.date(2026, 3, 20)}],
                actor="owner",
            )
        self.assertIn("remaining", str(ctx.exception))
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 0)

    def test_separate_receipt_writers_cannot_overapply_one_invoice(self):
        client, engagement, account = _base()
        invoice = _invoice(client, engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 30))  # 100000
        pay1 = _received(client, account, 80000, "req-r2-4a")
        pay2 = _received(client, account, 80000, "req-r2-4b")
        payments.apply_payment(
            pay1, [{"invoice": invoice, "amount_cents": 80000, "effective_date": datetime.date(2026, 3, 20)}],
            actor="owner",
        )
        # Remaining is 20000; a second writer cannot apply 80000.
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(
                pay2, [{"invoice": invoice, "amount_cents": 80000, "effective_date": datetime.date(2026, 3, 20)}],
                actor="owner",
            )
        # The exact remaining is allowed.
        payments.apply_payment(
            pay2, [{"invoice": invoice, "amount_cents": 20000, "effective_date": datetime.date(2026, 3, 20)}],
            actor="owner",
        )
        self.assertEqual(payments.invoice_applied_cents(invoice), 100000)

    def test_one_receipt_used_twice_cannot_exceed_available(self):
        client, engagement, account = _base()
        inv_a = _invoice(client, engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 30))
        inv_b = _invoice(client, engagement, datetime.date(2026, 3, 9), datetime.date(2026, 3, 30))
        payment = _received(client, account, 10000, "req-r2-5")
        payments.apply_payment(
            payment, [{"invoice": inv_a, "amount_cents": 6000, "effective_date": datetime.date(2026, 3, 20)}],
            actor="owner",
        )
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(
                payment, [{"invoice": inv_b, "amount_cents": 6000, "effective_date": datetime.date(2026, 3, 20)}],
                actor="owner",
            )
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 6000)


class StaleCorrectPaymentFactTests(TestCase):
    def test_correcting_a_reversed_payment_is_rejected(self):
        client, engagement, account = _base()
        payment = _received(client, account, 10000, "req-r2-6")
        stale = ClientPayment.objects.get(pk=payment.pk)
        payments.reverse_payment(payment, "reversed")
        with self.assertRaises(payments.PaymentServiceError):
            payments.correct_payment_fact(stale, "reference", "CHANGED", "attempt")
        fresh = ClientPayment.objects.get(pk=payment.pk)
        self.assertNotEqual(fresh.reference, "CHANGED")


class ConcurrentSeparateWriterTests(TransactionTestCase):
    """R2 follow-up: two real simultaneous SQLite connections (threads) must not
    over-apply to one invoice, and the losing writer must get a plain
    PaymentServiceError, not a raw database lock (OperationalError).

    TransactionTestCase is used (not TestCase) so each writer's commit is visible
    to the other's separate connection; each thread gets its own SQLite connection.
    """

    def test_separate_connections_cannot_overapply_one_invoice(self):
        client, engagement, account = _base()
        invoice = _invoice(
            client, engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 30)
        )  # frozen total 100000
        pay1 = _received(client, account, 80000, "req-r2-7a")
        pay2 = _received(client, account, 80000, "req-r2-7b")

        barrier = threading.Barrier(2)
        outcomes: list[tuple[str, object]] = []
        lock = threading.Lock()

        def writer(payment_id: int, label: str) -> None:
            try:
                payment = ClientPayment.objects.get(pk=payment_id)
                fresh_invoice = Invoice.objects.get(pk=invoice.pk)
                barrier.wait(timeout=10)
                try:
                    payments.apply_payment(
                        payment,
                        [{"invoice": fresh_invoice, "amount_cents": 80000, "effective_date": datetime.date(2026, 3, 20)}],
                        actor="owner",
                    )
                    result = ("ok", None)
                except Exception as exc:  # noqa: BLE001 - classify below
                    result = ("err", exc)
            finally:
                connections.close_all()
            with lock:
                outcomes.append((label, result))

        threads = [
            threading.Thread(target=writer, args=(pay1.pk, "pay1")),
            threading.Thread(target=writer, args=(pay2.pk, "pay2")),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(len(outcomes), 2)
        kinds = [status for _label, (status, _exc) in outcomes]
        exceptions = [exc for _label, (_status, exc) in outcomes if exc is not None]

        # No raw database lock may escape to the caller.
        for exc in exceptions:
            self.assertNotIsInstance(exc, OperationalError)

        # Exactly one 80000 application lands; the other is a domain error.
        self.assertEqual(kinds.count("ok"), 1)
        self.assertEqual(kinds.count("err"), 1)
        self.assertTrue(
            all(isinstance(exc, payments.PaymentServiceError) for exc in exceptions),
            "the losing writer must get a PaymentServiceError",
        )

        invoice.refresh_from_db()
        applied = payments.invoice_applied_cents(Invoice.objects.get(pk=invoice.pk))
        self.assertLessEqual(applied, payments.invoice_total_cents(Invoice.objects.get(pk=invoice.pk)))
        self.assertEqual(applied, 80000)
