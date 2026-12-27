"""M3 round-4 D1–D4: aggregate target cap across all sources, independent
before-operation pool guards, fact-validated credit replay, and a real PDF
storage failure surfaced as a recoverable service error.

Controlling documents: M3_CODE_REVIEW.md round-4 findings D1–D5;
M3_IMPLEMENTATION_HANDOFF.md (atomic funded operations, funding provenance);
M0_ACCOUNTING_CONTRACT.md / M0_POSTING_RULES.md (an economic event posts once;
a receipt's ordinary money and its correction credits are distinct pools).
Money is integer USD cents. These tests exercise the accounting invariants, not
merely a UI path.
"""

import datetime
from pathlib import Path
from unittest import mock

from django.test import TestCase

from . import funds, payments
from .finalize import FinalizeServiceError
from .models import (
    APPLICATION_APPLIED,
    CorrectionCredit,
    FUNDING_KIND_CREDIT,
    FUNDING_KIND_DIRECT,
    InvoicePDF,
    PaymentApplication,
)
from .tests_m3_004 import _apply, _finalize, _make_base, _received


class D1AggregateTargetCapTest(TestCase):
    """D1: a target's cap is the SUM of every source drawn on it, so two credit
    rows (or an ordinary row plus a credit row) can never together exceed the
    target's total, even though each source stays under its own cap."""

    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "1")
        self.assertEqual(self.invoice.total_cents, 10000)
        self.payment = _received(self.client_obj, self.account, 100000, "req-d1-pay")

    def test_two_credit_rows_on_one_target_cannot_exceed_the_total(self):
        credit_a = CorrectionCredit.objects.create(payment=self.payment, amount_cents=60000, remaining_cents=60000)
        credit_b = CorrectionCredit.objects.create(payment=self.payment, amount_cents=60000, remaining_cents=60000)
        items = [
            {"invoice": self.invoice, "amount_cents": 6000, "effective_date": datetime.date(2026, 4, 1), "funding_kind": FUNDING_KIND_CREDIT, "source_credit": credit_a},
            {"invoice": self.invoice, "amount_cents": 6000, "effective_date": datetime.date(2026, 4, 1), "funding_kind": FUNDING_KIND_CREDIT, "source_credit": credit_b},
        ]
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(self.payment, items, actor="owner", request_id="req-d1-over")
        self.assertEqual(PaymentApplication.objects.filter(payment=self.payment).count(), 0)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.consumed_cents, 0)

    def test_two_credit_rows_exactly_filling_the_target_are_allowed(self):
        credit_a = CorrectionCredit.objects.create(payment=self.payment, amount_cents=60000, remaining_cents=60000)
        credit_b = CorrectionCredit.objects.create(payment=self.payment, amount_cents=60000, remaining_cents=60000)
        items = [
            {"invoice": self.invoice, "amount_cents": 6000, "effective_date": datetime.date(2026, 4, 1), "funding_kind": FUNDING_KIND_CREDIT, "source_credit": credit_a},
            {"invoice": self.invoice, "amount_cents": 4000, "effective_date": datetime.date(2026, 4, 1), "funding_kind": FUNDING_KIND_CREDIT, "source_credit": credit_b},
        ]
        created = payments.apply_payment(self.payment, items, actor="owner", request_id="req-d1-exact")
        self.assertEqual(len(created), 2)
        self.assertEqual(sum(a.amount_cents for a in created), 10000)

    def test_ordinary_plus_credit_on_one_target_is_aggregate_capped(self):
        credit = CorrectionCredit.objects.create(payment=self.payment, amount_cents=60000, remaining_cents=60000)
        over = [
            {"invoice": self.invoice, "amount_cents": 6000, "effective_date": datetime.date(2026, 4, 1), "funding_kind": FUNDING_KIND_DIRECT},
            {"invoice": self.invoice, "amount_cents": 6000, "effective_date": datetime.date(2026, 4, 1), "funding_kind": FUNDING_KIND_CREDIT, "source_credit": credit},
        ]
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(self.payment, over, actor="owner", request_id="req-d1-mix-over")
        ok = [
            {"invoice": self.invoice, "amount_cents": 4000, "effective_date": datetime.date(2026, 4, 1), "funding_kind": FUNDING_KIND_DIRECT},
            {"invoice": self.invoice, "amount_cents": 6000, "effective_date": datetime.date(2026, 4, 1), "funding_kind": FUNDING_KIND_CREDIT, "source_credit": credit},
        ]
        created = payments.apply_payment(self.payment, ok, actor="owner", request_id="req-d1-mix-ok")
        self.assertEqual(sum(a.amount_cents for a in created), 10000)


class D2IndependentPoolGuardsTest(TestCase):
    """D2: the ordinary pool and each credit pool are checked against ONE common
    before-operation state. A mixed batch can no longer count a credit draw twice
    to overdraw the ordinary headroom."""

    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice1 = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "1")
        self.invoice2 = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 9), datetime.date(2026, 3, 24), "1")
        # Receipt 100.00 with a 60.00 correction credit → ordinary headroom 40.00.
        self.payment = _received(self.client_obj, self.account, 10000, "req-d2-pay")
        self.credit = CorrectionCredit.objects.create(payment=self.payment, amount_cents=6000, remaining_cents=6000)

    def test_ordinary_draw_beyond_headroom_is_rejected_despite_credit_draw(self):
        # ordinary 60.00 (> 40.00 headroom) + credit 20.00; total 80.00 <= 100.00
        # so only the independent ordinary-pool guard can stop it.
        items = [
            {"invoice": self.invoice1, "amount_cents": 6000, "effective_date": datetime.date(2026, 4, 1), "funding_kind": FUNDING_KIND_DIRECT},
            {"invoice": self.invoice2, "amount_cents": 2000, "effective_date": datetime.date(2026, 4, 1), "funding_kind": FUNDING_KIND_CREDIT, "source_credit": self.credit},
        ]
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(self.payment, items, actor="owner", request_id="req-d2-over")
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.consumed_cents, 0)

    def test_within_every_pool_is_allowed(self):
        items = [
            {"invoice": self.invoice1, "amount_cents": 4000, "effective_date": datetime.date(2026, 4, 1), "funding_kind": FUNDING_KIND_DIRECT},
            {"invoice": self.invoice2, "amount_cents": 2000, "effective_date": datetime.date(2026, 4, 1), "funding_kind": FUNDING_KIND_CREDIT, "source_credit": self.credit},
        ]
        created = payments.apply_payment(self.payment, items, actor="owner", request_id="req-d2-ok")
        self.assertEqual(sum(a.amount_cents for a in created), 6000)

    def test_filling_both_pools_exactly_is_allowed(self):
        items = [
            {"invoice": self.invoice1, "amount_cents": 4000, "effective_date": datetime.date(2026, 4, 1), "funding_kind": FUNDING_KIND_DIRECT},
            {"invoice": self.invoice2, "amount_cents": 6000, "effective_date": datetime.date(2026, 4, 1), "funding_kind": FUNDING_KIND_CREDIT, "source_credit": self.credit},
        ]
        created = payments.apply_payment(self.payment, items, actor="owner", request_id="req-d2-full")
        self.assertEqual(sum(a.amount_cents for a in created), 10000)
        self.payment.refresh_from_db()
        self.assertEqual(payments.available_funds_cents(self.payment), 0)


class D3FactValidatedCreditReplayTest(TestCase):
    """D3: a replayed credit operation returns its preserved original history only
    when the immutable facts match. A changed target/amount/date/selected-source
    under the same identity is a conflicting new operation and is rejected — never
    re-planned against current balances."""

    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice_a = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "1")
        self.invoice_b = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 9), datetime.date(2026, 3, 24), "1")
        self.payment = _received(self.client_obj, self.account, 100000, "req-d3-pay")
        self.credit_a = CorrectionCredit.objects.create(payment=self.payment, amount_cents=4000, remaining_cents=4000)
        self.credit_b = CorrectionCredit.objects.create(payment=self.payment, amount_cents=4000, remaining_cents=4000)

    def _first(self):
        return funds.apply_correction_credit(
            self.payment, self.invoice_a, 4000, datetime.date(2026, 4, 1),
            actor="owner", request_id="req-d3-apply", source_credit=self.credit_a,
        )

    def test_same_facts_replay_returns_original_rows(self):
        first = self._first()
        again = funds.apply_correction_credit(
            self.payment, self.invoice_a, 4000, datetime.date(2026, 4, 1),
            actor="owner", request_id="req-d3-apply", source_credit=self.credit_a,
        )
        self.assertEqual({a.pk for a in first}, {a.pk for a in again})
        self.assertEqual(PaymentApplication.objects.filter(payment=self.payment).count(), 1)

    def test_changed_amount_is_rejected(self):
        self._first()
        with self.assertRaises(funds.FundsServiceError):
            funds.apply_correction_credit(
                self.payment, self.invoice_a, 5000, datetime.date(2026, 4, 1),
                actor="owner", request_id="req-d3-apply", source_credit=self.credit_a,
            )

    def test_changed_target_is_rejected(self):
        self._first()
        with self.assertRaises(funds.FundsServiceError):
            funds.apply_correction_credit(
                self.payment, self.invoice_b, 4000, datetime.date(2026, 4, 1),
                actor="owner", request_id="req-d3-apply", source_credit=self.credit_a,
            )

    def test_changed_date_is_rejected(self):
        self._first()
        with self.assertRaises(funds.FundsServiceError):
            funds.apply_correction_credit(
                self.payment, self.invoice_a, 4000, datetime.date(2026, 5, 1),
                actor="owner", request_id="req-d3-apply", source_credit=self.credit_a,
            )

    def test_changed_selected_source_is_rejected(self):
        self._first()
        with self.assertRaises(funds.FundsServiceError):
            funds.apply_correction_credit(
                self.payment, self.invoice_a, 4000, datetime.date(2026, 4, 1),
                actor="owner", request_id="req-d3-apply", source_credit=self.credit_b,
            )

    def test_rejected_replay_leaves_no_new_rows(self):
        first = self._first()
        with self.assertRaises(funds.FundsServiceError):
            funds.apply_correction_credit(
                self.payment, self.invoice_a, 5000, datetime.date(2026, 4, 1),
                actor="owner", request_id="req-d3-apply", source_credit=self.credit_a,
            )
        self.assertEqual({a.pk for a in PaymentApplication.objects.filter(payment=self.payment)}, {a.pk for a in first})


class D4StorageFailureDomainRecoveryTest(TestCase):
    """D4: a real PDF storage write failure is a recoverable service error, not a
    500. The original PDF stays current, no new version is recorded, and the
    caller can retry once storage is available."""

    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "4", submit=False)
        self.current_version = InvoicePDF.objects.get(invoice=self.invoice, is_current=True)

    def test_storage_write_failure_raises_domain_error_and_keeps_original(self):
        # Point the PDF directory at a non-directory so the actual write raises OSError.
        with mock.patch("core.corrections._pdf_dir", return_value=Path(__file__)):
            from .corrections import correct_finalized_invoice
            with self.assertRaises(FinalizeServiceError):
                correct_finalized_invoice(self.invoice, self.invoice.due_date)
        self.invoice.refresh_from_db()
        current = InvoicePDF.objects.filter(invoice=self.invoice, is_current=True)
        self.assertEqual(current.count(), 1)
        self.assertEqual(current.first().pk, self.current_version.pk)
        self.assertEqual(InvoicePDF.objects.filter(invoice=self.invoice).count(), 1)
