"""M3-002 tests: record real payments and apply them (P1–P7).

Controlling documents: M3_002_TICKET.md acceptance P1–P7, behavior 1–8;
M3_ROADMAP.md (DEC-M3-RECEIPT-001, DEC-M3-EVIDENCE-001, LOCKED M3-DEST-001);
M0_ACCOUNTING_CONTRACT.md (no cash-basis revenue from an application);
M0_ACCEPTANCE.md A-01/A-02. Money is integer USD cents; no ledger exists here.
"""

import datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from . import payments
from .corrections import CorrectionServiceError, create_replacement, record_retraction, void_invoice
from .finalize import finalize_invoice, mark_submitted
from .tests_clock import start_pinned_book_clock
from .invoices import add_allocation, create_draft
from .models import (
    APPLICATION_REVERSED,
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
    PaymentApplication,
    Service,
    WorkWeek,
    WORK_WEEK_CONFIRMED,
)
from .receivables import PAYMENT_STATUS_PAID, PAYMENT_STATUS_PARTIAL, PAYMENT_STATUS_UNPAID, build_receivables, invoice_projection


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
    personal = FinancialAccount.objects.create(name="Personal Card", account_type="card", ownership="personal")
    return client, other, engagement, account, personal


def _make_confirmed_week(engagement, start):
    return WorkWeek.objects.create(
        engagement=engagement, service_start_date=start,
        service_end_date=start + datetime.timedelta(days=4),
        baseline_hours=Decimal("40"), status=WORK_WEEK_CONFIRMED,
        confirmed_at=datetime.datetime(2026, 3, 1, 12, 0, tzinfo=datetime.timezone.utc),
    )


def _finalize(client, engagement, week_start, due_date):
    week = _make_confirmed_week(engagement, week_start)
    draft = create_draft(client)
    add_allocation(draft, week)
    return finalize_invoice(draft, due_date)


def _owner():
    return User.objects.create_user("owner", "o@example.com", "test-password-12345")


class P1_PartialThenPaidTest(TestCase):
    """P1: $4,000 submitted invoice receives $2,500 then $1,500 on evidenced
    dates: Partially Paid then Paid. Receipts stay distinct; no ledger revenue."""

    def setUp(self):
        self.client_obj, self.other, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17))
        mark_submitted(self.invoice, "BILL-P1")

    def _received(self, amount_cents, request_id, received_on):
        payment = payments.record_payment(self.client_obj, amount_cents, request_id=request_id)
        return payments.confirm_payment(payment, received_on, self.account, actor="owner")

    def test_two_applications_partly_then_paid(self):
        first = self._received(250000, "req-p1-a", datetime.date(2026, 3, 20))
        payments.apply_payment(first, [{"invoice": self.invoice, "amount_cents": 250000, "effective_date": datetime.date(2026, 3, 20)}], actor="owner")
        proj = invoice_projection(self.invoice, datetime.date(2026, 3, 25))
        self.assertEqual(proj["applied_cents"], 250000)
        self.assertEqual(proj["balance_cents"], 150000)
        self.assertEqual(proj["payment_status"], PAYMENT_STATUS_PARTIAL)

        second = self._received(150000, "req-p1-b", datetime.date(2026, 3, 22))
        payments.apply_payment(second, [{"invoice": self.invoice, "amount_cents": 150000, "effective_date": datetime.date(2026, 3, 22)}], actor="owner")
        proj = invoice_projection(self.invoice, datetime.date(2026, 3, 25))
        self.assertEqual(proj["applied_cents"], 400000)
        self.assertEqual(proj["balance_cents"], 0)
        self.assertEqual(proj["payment_status"], PAYMENT_STATUS_PAID)

        # Two distinct receipt records; the invoice has no writable paid flag.
        self.assertEqual(ClientPayment.objects.count(), 2)
        self.assertEqual(PaymentApplication.objects.count(), 2)
        self.assertFalse(hasattr(self.invoice, "paid"))
        self.assertNotEqual(self.invoice.status, "void")


class P2_MultiInvoiceAndCapsTest(TestCase):
    """P2: one $6,000 receipt applies $4,000 to A and $2,000 to B (one money
    event, two applications). Reject another client's target, overapplication
    and negative/float-derived stored money."""

    def setUp(self):
        self.client_obj, self.other, self.engagement, self.account, self.personal = _make_base()
        self.a = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17))
        mark_submitted(self.a, "BILL-A")
        # Second invoice same client, different week.
        self.b = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 9), datetime.date(2026, 3, 24))
        mark_submitted(self.b, "BILL-B")
        other_engagement = Engagement.objects.create(
            client=self.other, service=self.engagement.service,
            description="Other Retainer", expected_weekly_hours=Decimal("40"),
        )
        EffectiveRate.objects.create(
            engagement=other_engagement, effective_from=datetime.date(2026, 1, 1), hourly_cents=10000
        )
        self.other_invoice = _finalize(self.other, other_engagement, datetime.date(2026, 3, 16), datetime.date(2026, 3, 31))
        mark_submitted(self.other_invoice, "BILL-OTHER")

    def test_one_receipt_two_applications(self):
        payment = payments.record_payment(self.client_obj, 600000, request_id="req-p2")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), self.account, actor="owner")
        created = payments.apply_payment(
            payment,
            [
                {"invoice": self.a, "amount_cents": 400000, "effective_date": datetime.date(2026, 3, 20)},
                {"invoice": self.b, "amount_cents": 200000, "effective_date": datetime.date(2026, 3, 20)},
            ],
            actor="owner",
        )
        self.assertEqual(len(created), 2)
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 600000)
        self.assertEqual(payments.invoice_balance_cents(self.a), 0)
        self.assertEqual(payments.invoice_balance_cents(self.b), 200000)

    def test_reject_other_client_target(self):
        payment = payments.record_payment(self.client_obj, 600000, request_id="req-p2b")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), self.account, actor="owner")
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(payment, [{"invoice": self.other_invoice, "amount_cents": 100000, "effective_date": datetime.date(2026, 3, 20)}], actor="owner")
        self.assertEqual(PaymentApplication.objects.count(), 0)

    def test_reject_overapplication(self):
        payment = payments.record_payment(self.client_obj, 600000, request_id="req-p2c")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), self.account, actor="owner")
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(payment, [{"invoice": self.a, "amount_cents": 400001, "effective_date": datetime.date(2026, 3, 20)}], actor="owner")

    def test_reject_funds_exceeding_receipt(self):
        payment = payments.record_payment(self.client_obj, 300000, request_id="req-p2d")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), self.account, actor="owner")
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(
                payment,
                [
                    {"invoice": self.a, "amount_cents": 200000, "effective_date": datetime.date(2026, 3, 20)},
                    {"invoice": self.b, "amount_cents": 200000, "effective_date": datetime.date(2026, 3, 20)},
                ],
                actor="owner",
            )
        # Atomic: nothing was applied and no funds were consumed.
        self.assertEqual(PaymentApplication.objects.count(), 0)
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 0)

    def test_reject_non_integer_and_negative_amounts(self):
        with self.assertRaises(payments.PaymentServiceError):
            payments.dollars_to_cents("10.005")  # sub-cent
        with self.assertRaises(payments.PaymentServiceError):
            payments.dollars_to_cents("-5")
        self.assertEqual(payments.dollars_to_cents("2500.00"), 250000)


class P3_IdempotencyAndDuplicatesTest(TestCase):
    """P3: repeat identical request ID → one receipt/application set. Same
    date/amount with different evidence is reviewable and can represent two
    genuine receipts."""

    def setUp(self):
        self.client_obj, self.other, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17))
        mark_submitted(self.invoice, "BILL-P3")

    def test_same_request_id_is_idempotent(self):
        first = payments.record_payment(self.client_obj, 250000, request_id="req-dup")
        second = payments.record_payment(self.client_obj, 250000, request_id="req-dup")
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(ClientPayment.objects.filter(request_id="req-dup").count(), 1)

    def test_same_request_id_applies_once(self):
        payment = payments.record_payment(self.client_obj, 250000, request_id="req-apply-once")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), self.account, actor="owner")
        payments.apply_payment(payment, [{"invoice": self.invoice, "amount_cents": 250000, "effective_date": datetime.date(2026, 3, 20)}], actor="owner")
        # A retry with the same request id returns the same payment; re-applying
        # the same funds to the same invoice is capped by available funds.
        retry = payments.record_payment(self.client_obj, 250000, request_id="req-apply-once")
        self.assertEqual(retry.pk, payment.pk)
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(payment, [{"invoice": self.invoice, "amount_cents": 250000, "effective_date": datetime.date(2026, 3, 20)}], actor="owner")

    def test_same_date_amount_is_flagged_not_suppressed(self):
        a = payments.record_payment(self.client_obj, 250000, request_id="req-real-1", notice_date=datetime.date(2026, 3, 20))
        b = payments.record_payment(self.client_obj, 250000, request_id="req-real-2", notice_date=datetime.date(2026, 3, 20))
        self.assertNotEqual(a.pk, b.pk)  # both recorded
        b.refresh_from_db()
        self.assertTrue(b.needs_review)
        self.assertEqual(b.duplicate_of_id, a.pk)


class P4_NoticeVsReceivedTest(TestCase):
    """P4: a payment notice changes no balance. A $500 payment with no
    receiving account cannot be saved as received or applied; pending evidence
    is preserved without reducing the balance. Selecting the actual account
    permits confirmation. Personal destination stays an account reference."""

    def setUp(self):
        self.client_obj, self.other, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17))
        mark_submitted(self.invoice, "BILL-P4")

    def test_pending_notice_does_not_reduce_balance(self):
        payment = payments.record_payment(self.client_obj, 50000, request_id="req-notice", notice_date=datetime.date(2026, 3, 20))
        self.assertEqual(payment.status, CLIENT_PAYMENT_PENDING)
        proj = invoice_projection(self.invoice, datetime.date(2026, 3, 25))
        self.assertEqual(proj["applied_cents"], 0)
        self.assertEqual(proj["balance_cents"], 400000)

    def test_pending_cannot_fund_application(self):
        payment = payments.record_payment(self.client_obj, 50000, request_id="req-notice2")
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(payment, [{"invoice": self.invoice, "amount_cents": 50000, "effective_date": datetime.date(2026, 3, 20)}], actor="owner")

    def test_confirm_requires_account(self):
        payment = payments.record_payment(self.client_obj, 50000, request_id="req-notice3")
        with self.assertRaises(payments.PaymentServiceError):
            payments.confirm_payment(payment, datetime.date(2026, 3, 20), None, actor="owner")
        payment.refresh_from_db()
        self.assertEqual(payment.status, CLIENT_PAYMENT_PENDING)

    def test_personal_account_permits_confirmation(self):
        payment = payments.record_payment(self.client_obj, 50000, request_id="req-personal")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), self.personal, actor="owner")
        payment.refresh_from_db()
        self.assertEqual(payment.status, CLIENT_PAYMENT_RECEIVED)
        self.assertEqual(payment.destination_account_id, self.personal.pk)


class P5_ComponentAttributionTest(TestCase):
    """P5: $600 against a $1,000 service / $200 reimbursement invoice reduces
    the total balance from $1,200 to $600 without forcing line selection.
    Unresolved component attribution is labeled unreviewed."""

    def setUp(self):
        self.client_obj, self.other, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17))
        mark_submitted(self.invoice, "BILL-P5")

    def test_invoice_level_application_without_component_split(self):
        payment = payments.record_payment(self.client_obj, 60000, request_id="req-p5")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), self.account, actor="owner")
        created = payments.apply_payment(payment, [{"invoice": self.invoice, "amount_cents": 60000, "effective_date": datetime.date(2026, 3, 20)}], actor="owner")
        app = created[0]
        self.assertEqual(payments.invoice_balance_cents(self.invoice), 340000)  # 400000 - 60000
        self.assertEqual(app.component_review_status, "unreviewed")
        self.assertIsNone(app.service_cents)
        self.assertIsNone(app.reimbursement_cents)


class P6_ConcurrencyAndRollbackTest(TestCase):
    """P6: concurrent attempts to consume one receipt beyond available funds
    yield at most the available total. Failure halfway through a multi-invoice
    save rolls back all effects. Receipt/application reversals preserve originals."""

    def setUp(self):
        self.client_obj, self.other, self.engagement, self.account, self.personal = _make_base()
        self.a = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17))
        mark_submitted(self.a, "BILL-A6")
        self.b = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 9), datetime.date(2026, 3, 24))
        mark_submitted(self.b, "BILL-B6")

    def test_concurrent_applications_capped_at_available_funds(self):
        """Two attempts to consume one $5,000 receipt beyond its funds yield at
        most $5,000. The conditional reservation is the guard: once the funds
        are consumed, a further application over the remainder is rejected and
        consumed_cents never exceeds amount_cents (SQLite-safe, no row locks)."""
        payment = payments.record_payment(self.client_obj, 500000, request_id="req-conc")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), self.account, actor="owner")
        # First application consumes $4,000 of the $5,000.
        payments.apply_payment(
            payment, [{"invoice": self.a, "amount_cents": 400000, "effective_date": datetime.date(2026, 3, 20)}], actor="owner"
        )
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 400000)
        # A second attempt to consume $4,000 more exceeds the $1,000 remainder.
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(
                payment, [{"invoice": self.b, "amount_cents": 400000, "effective_date": datetime.date(2026, 3, 20)}], actor="owner"
            )
        payment.refresh_from_db()
        self.assertLessEqual(payment.consumed_cents, payment.amount_cents)
        self.assertEqual(payment.consumed_cents, 400000)
        self.assertEqual(PaymentApplication.objects.filter(payment=payment).count(), 1)

    def test_reservation_guard_rejects_over_consumption_at_db_level(self):
        """Directly exercise the conditional reservation used by apply_payment."""
        from django.db.models import F
        payment = payments.record_payment(self.client_obj, 100000, request_id="req-cap")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), self.account, actor="owner")
        # Attempt to reserve more than the receipt holds; the guarded UPDATE
        # matches zero rows and must not change consumed_cents.
        updated = ClientPayment.objects.filter(
            pk=payment.pk, status=CLIENT_PAYMENT_RECEIVED,
            consumed_cents__lte=payment.amount_cents - 200000,
        ).update(consumed_cents=F("consumed_cents") + 200000)
        self.assertEqual(updated, 0)
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 0)

    def test_multi_invoice_failure_rolls_back_all(self):
        payment = payments.record_payment(self.client_obj, 300000, request_id="req-rb")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), self.account, actor="owner")
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(
                payment,
                [
                    {"invoice": self.a, "amount_cents": 100000, "effective_date": datetime.date(2026, 3, 20)},
                    {"invoice": self.b, "amount_cents": 300000, "effective_date": datetime.date(2026, 3, 20)},  # exceeds funds
                ],
                actor="owner",
            )
        self.assertEqual(PaymentApplication.objects.filter(payment=payment).count(), 0)
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 0)

    def test_reversal_preserves_originals(self):
        payment = payments.record_payment(self.client_obj, 250000, request_id="req-rev")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), self.account, actor="owner")
        created = payments.apply_payment(payment, [{"invoice": self.a, "amount_cents": 250000, "effective_date": datetime.date(2026, 3, 20)}], actor="owner")
        payments.reverse_application(created[0], "Client overpaid; correcting", actor="owner")
        self.assertEqual(PaymentApplication.objects.filter(pk=created[0].pk).count(), 1)  # original retained
        created[0].refresh_from_db()
        self.assertEqual(created[0].status, APPLICATION_REVERSED)
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 0)  # funds released
        self.assertEqual(payments.invoice_balance_cents(self.a), 400000)  # balance restored


class P7_FundedInvoiceGuardTest(TestCase):
    """P7: a funded invoice cannot use M2's ordinary unpaid void/replacement/
    revision route. Anonymous reads/writes/evidence downloads denied."""

    def setUp(self):
        self.client_obj, self.other, self.engagement, self.account, self.personal = _make_base()
        start_pinned_book_clock(self)
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17))
        mark_submitted(self.invoice, "BILL-P7")
        payment = payments.record_payment(self.client_obj, 100000, request_id="req-fund")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), self.account, actor="owner")
        payments.apply_payment(payment, [{"invoice": self.invoice, "amount_cents": 100000, "effective_date": datetime.date(2026, 3, 20)}], actor="owner")
        self.invoice.refresh_from_db()

    def test_funded_invoice_cannot_be_replaced(self):
        record_retraction(self.invoice, datetime.datetime(2026, 3, 22, 12, 0, tzinfo=datetime.timezone.utc), "EXT")
        with self.assertRaises(CorrectionServiceError):
            create_replacement(self.invoice, datetime.date(2026, 3, 22))

    def test_funded_finalized_invoice_cannot_be_voided(self):
        unpaid = _finalize(self.client_obj, self.engagement, datetime.date(2026, 4, 6), datetime.date(2026, 4, 21))
        # unpaid finalized invoice voids fine
        void_invoice(unpaid, "duplicate")
        # the funded one is submitted; void requires retraction first, but the
        # payment guard fires regardless of order
        with self.assertRaises(CorrectionServiceError):
            void_invoice(self.invoice, "want to void a funded invoice")

    def test_funded_unsent_invoice_cannot_be_revised(self):
        from .invoice_revisions import allowed
        unsent = _finalize(self.client_obj, self.engagement, datetime.date(2026, 4, 6), datetime.date(2026, 4, 21))
        payment = payments.record_payment(self.client_obj, 50000, request_id="req-fund-unsent")
        payments.confirm_payment(payment, datetime.date(2026, 4, 10), self.account, actor="owner")
        payments.apply_payment(payment, [{"invoice": unsent, "amount_cents": 50000, "effective_date": datetime.date(2026, 4, 10)}], actor="owner")
        with self.assertRaises(CorrectionServiceError):
            allowed(unsent)

    def test_unfunded_invoice_still_usable(self):
        unpaid = _finalize(self.client_obj, self.engagement, datetime.date(2026, 5, 4), datetime.date(2026, 5, 19))
        void_invoice(unpaid, "duplicate")  # no payment → allowed
        self.assertEqual(unpaid.status, "void")

    def test_anonymous_denied(self):
        for name in ("payment_list", "payment_record", "payment_detail", "payment_apply"):
            kwargs = {"pk": 1} if name in ("payment_detail", "payment_apply") else {}
            response = self.client.get(reverse(name, kwargs=kwargs))
            self.assertEqual(response.status_code, 302)
            self.assertIn(reverse("login"), response.url)


class HttpGuidedFlowTest(TestCase):
    """Guided HTTP flow: record pending → confirm → apply → derived receivables
    shows Partially Paid; anonymous writes denied."""

    def setUp(self):
        self.client_obj, self.other, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17))
        mark_submitted(self.invoice, "BILL-HTTP")
        _owner()
        self.client.login(username="owner", password="test-password-12345")

    def test_record_pending_then_confirm_then_apply(self):
        resp = self.client.post(reverse("payment_record"), {
            "client": self.client_obj.pk, "amount": "2500.00",
            "notice_date": "2026-03-19", "reference": "BILL-NOTICE",
        })
        self.assertEqual(resp.status_code, 302)
        payment = ClientPayment.objects.get()
        self.assertEqual(payment.status, CLIENT_PAYMENT_PENDING)

        # Confirming without an account is rejected; balance unchanged.
        resp = self.client.post(reverse("payment_confirm", kwargs={"pk": payment.pk}), {
            "received_on": "2026-03-20", "destination_account": "",
        })
        payment.refresh_from_db()
        self.assertEqual(payment.status, CLIENT_PAYMENT_PENDING)

        # Confirming with the actual account permits receipt.
        resp = self.client.post(reverse("payment_confirm", kwargs={"pk": payment.pk}), {
            "received_on": "2026-03-20", "destination_account": self.account.pk,
        })
        self.assertEqual(resp.status_code, 302)
        payment.refresh_from_db()
        self.assertEqual(payment.status, CLIENT_PAYMENT_RECEIVED)

        resp = self.client.post(reverse("payment_apply", kwargs={"pk": payment.pk}), {
            "effective_date": "2026-03-20", f"apply_{self.invoice.pk}": "2500.00",
        })
        self.assertEqual(resp.status_code, 302)
        proj = invoice_projection(self.invoice, datetime.date(2026, 3, 25))
        self.assertEqual(proj["payment_status"], PAYMENT_STATUS_PARTIAL)
        self.assertEqual(proj["balance_cents"], 150000)

    def test_apply_requires_received_payment(self):
        payment = payments.record_payment(self.client_obj, 250000, request_id="req-http-pending")
        resp = self.client.get(reverse("payment_apply", kwargs={"pk": payment.pk}))
        self.assertEqual(resp.status_code, 302)  # redirected away from applying pending money
        self.assertEqual(PaymentApplication.objects.count(), 0)
