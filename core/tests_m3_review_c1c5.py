"""M3 round-3 C1–C5: unified atomic apply, kind-scoped source keys, durable
multi-source replay, ordinary-pool caps, and guided finalize-failure recovery.

Controlling documents: M3_CODE_REVIEW.md round-3 findings C1–C5;
M3_IMPLEMENTATION_HANDOFF.md (atomic funded operations, funding provenance);
M0_ACCOUNTING_CONTRACT.md / M0_POSTING_RULES.md (an economic event posts once;
transfers/credits are not income). Money is integer USD cents. These tests
exercise the accounting invariants (one operation commits atomically, a replay
never double-applies, an ordinary draw never consumes a distinct credit pool,
and a PDF/storage failure leaves the proposal open with nothing moved), not
merely a UI path.
"""

import datetime
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from . import funded_corrections, funds, payments
from .finalize import FinalizeServiceError
from .models import (
    APPLICATION_APPLIED,
    CLIENT_PAYMENT_RECEIVED,
    CorrectionCredit,
    FUNDED_CORRECTION_MODE_SAME_NUMBER,
    FUNDED_CORRECTION_OPEN,
    FUNDING_KIND_CREDIT,
    FUNDING_KIND_DIRECT,
    Invoice,
    LegacyInvoice,
    PaymentApplication,
)
from .payment_forms import PaymentApplyForm
from .tests_m3_004 import _apply, _finalize, _make_base, _received


class C1UnifiedAtomicApplyTest(TestCase):
    """C1: a mixed ordinary + distinct-credit batch is one atomic operation under
    one durable identity; a failing batch commits nothing."""

    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice1 = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "5")
        self.invoice2 = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 9), datetime.date(2026, 3, 24), "2")
        self.payment = _received(self.client_obj, self.account, 100000, "req-c1-pay")
        self.credit = CorrectionCredit.objects.create(payment=self.payment, amount_cents=20000, remaining_cents=20000)

    def test_mixed_sources_commit_atomically_under_one_identity(self):
        items = [
            {"invoice": self.invoice1, "amount_cents": 50000, "effective_date": datetime.date(2026, 4, 1), "funding_kind": FUNDING_KIND_DIRECT},
            {"invoice": self.invoice2, "amount_cents": 20000, "effective_date": datetime.date(2026, 4, 1), "funding_kind": FUNDING_KIND_CREDIT, "source_credit": self.credit},
        ]
        created = payments.apply_payment(self.payment, items, actor="owner", request_id="req-c1-apply")
        self.assertEqual(len(created), 2)
        self.assertEqual({a.request_id for a in created}, {"req-c1-apply"})
        direct = PaymentApplication.objects.get(invoice=self.invoice1, status=APPLICATION_APPLIED)
        credit_app = PaymentApplication.objects.get(invoice=self.invoice2, status=APPLICATION_APPLIED)
        self.assertEqual(direct.funding_kind, FUNDING_KIND_DIRECT)
        self.assertIsNone(direct.correction_credit_id)
        self.assertEqual(credit_app.funding_kind, FUNDING_KIND_CREDIT)
        self.assertEqual(credit_app.correction_credit_id, self.credit.pk)
        self.credit.refresh_from_db()
        self.assertEqual(payments.correction_credit_remaining(self.credit), 0)

    def test_replay_of_mixed_operation_is_idempotent(self):
        items = [
            {"invoice": self.invoice1, "amount_cents": 50000, "effective_date": datetime.date(2026, 4, 1), "funding_kind": FUNDING_KIND_DIRECT},
            {"invoice": self.invoice2, "amount_cents": 20000, "effective_date": datetime.date(2026, 4, 1), "funding_kind": FUNDING_KIND_CREDIT, "source_credit": self.credit},
        ]
        first = payments.apply_payment(self.payment, items, actor="owner", request_id="req-c1-replay")
        again = payments.apply_payment(self.payment, items, actor="owner", request_id="req-c1-replay")
        self.assertEqual(len(first), 2)
        self.assertEqual({a.pk for a in first}, {a.pk for a in again})
        self.assertEqual(PaymentApplication.objects.filter(payment=self.payment).count(), 2)

    def test_failing_batch_commits_nothing(self):
        other_payment = _received(self.client_obj, self.account, 10000, "req-c1-other")
        foreign_credit = CorrectionCredit.objects.create(payment=other_payment, amount_cents=10000, remaining_cents=10000)
        items = [
            {"invoice": self.invoice1, "amount_cents": 50000, "effective_date": datetime.date(2026, 4, 1), "funding_kind": FUNDING_KIND_DIRECT},
            {"invoice": self.invoice2, "amount_cents": 10000, "effective_date": datetime.date(2026, 4, 1), "funding_kind": FUNDING_KIND_CREDIT, "source_credit": foreign_credit},
        ]
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(self.payment, items, actor="owner", request_id="req-c1-bad")
        self.assertEqual(PaymentApplication.objects.filter(payment=self.payment).count(), 0)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.consumed_cents, 0)


class C1ApplyViewAtomicTest(TestCase):
    """C1 (view): the guided apply screen commits the whole reviewed batch in one
    operation and replays idempotently."""

    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice1 = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "5")
        self.invoice2 = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 9), datetime.date(2026, 3, 24), "2")
        self.payment = _received(self.client_obj, self.account, 100000, "req-c1v-pay")
        self.credit = CorrectionCredit.objects.create(payment=self.payment, amount_cents=20000, remaining_cents=20000)
        User.objects.create_user("owner", "o@example.com", "test-password-12345")
        self.client.login(username="owner", password="test-password-12345")

    def _post(self, request_id):
        return self.client.post(
            reverse("payment_apply", kwargs={"pk": self.payment.pk}),
            {
                "effective_date": "2026-04-01",
                f"apply_{self.invoice1.pk}": "500.00",
                f"source_invoice_{self.invoice1.pk}": "other",
                f"apply_{self.invoice2.pk}": "200.00",
                f"source_invoice_{self.invoice2.pk}": str(self.credit.pk),
                "request_id": request_id,
            },
        )

    def test_view_applies_both_sources_in_one_operation(self):
        resp = self._post("req-c1v-apply")
        self.assertEqual(resp.status_code, 302)
        apps = list(PaymentApplication.objects.filter(payment=self.payment))
        self.assertEqual(len(apps), 2)
        self.assertEqual({a.request_id for a in apps}, {"req-c1v-apply"})

    def test_view_replay_does_not_double_apply(self):
        self._post("req-c1v-replay")
        self._post("req-c1v-replay")
        self.assertEqual(PaymentApplication.objects.filter(payment=self.payment).count(), 2)


class C2KindScopedSourceKeysTest(TestCase):
    """C2: an invoice and a legacy archive that share the same numeric id must not
    collide — the source field and the durable per-target key carry the kind."""

    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "5")
        self.legacy = LegacyInvoice.objects.create(
            id=self.invoice.pk,
            client=self.client_obj, original_id="LEG-C2", number="",
            issue_date=datetime.date(2025, 9, 1), due_date=datetime.date(2025, 9, 16),
            original_total_cents=90000, known_balance_cents=50000,
            externally_settled=False, payment_history_unknown=True,
            reviewed_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc), reviewer="owner",
        )
        self.payment = _received(self.client_obj, self.account, 100000, "req-c2-pay")
        User.objects.create_user("owner", "o@example.com", "test-password-12345")
        self.client.login(username="owner", password="test-password-12345")

    def test_form_source_keys_are_kind_scoped(self):
        form = PaymentApplyForm(self.payment)
        keys = set(form.source_keys.keys())
        self.assertIn(("invoice", self.invoice.pk), keys)
        self.assertIn(("legacy", self.legacy.pk), keys)
        self.assertNotEqual(
            form.source_keys[("invoice", self.invoice.pk)],
            form.source_keys[("legacy", self.legacy.pk)],
        )

    def test_same_id_invoice_and_legacy_both_apply(self):
        resp = self.client.post(
            reverse("payment_apply", kwargs={"pk": self.payment.pk}),
            {
                "effective_date": "2026-04-01",
                f"apply_{self.invoice.pk}": "500.00",
                f"source_invoice_{self.invoice.pk}": "other",
                f"apply_legacy_{self.legacy.pk}": "500.00",
                f"source_legacy_{self.legacy.pk}": "other",
                "request_id": "req-c2-apply",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(PaymentApplication.objects.filter(invoice=self.invoice, status=APPLICATION_APPLIED).count(), 1)
        self.assertEqual(PaymentApplication.objects.filter(legacy_invoice=self.legacy, status=APPLICATION_APPLIED).count(), 1)


class C3MultiCreditReplayTest(TestCase):
    """C3: applying across several source credits in one operation is durable — a
    replay returns the original rows and never double-applies."""

    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "5")
        self.payment = _received(self.client_obj, self.account, 50000, "req-c3-pay")
        self.credit_a = CorrectionCredit.objects.create(payment=self.payment, amount_cents=20000, remaining_cents=20000)
        self.credit_b = CorrectionCredit.objects.create(payment=self.payment, amount_cents=30000, remaining_cents=30000)

    def test_replay_across_multiple_credits_is_durable(self):
        apps = funds.apply_correction_credit(
            self.payment, self.invoice, 50000, datetime.date(2026, 4, 1), actor="owner", request_id="req-c3-apply"
        )
        self.assertEqual(len(apps), 2)
        self.assertEqual({a.correction_credit_id for a in apps}, {self.credit_a.pk, self.credit_b.pk})
        again = funds.apply_correction_credit(
            self.payment, self.invoice, 50000, datetime.date(2026, 4, 1), actor="owner", request_id="req-c3-apply"
        )
        self.assertEqual({a.pk for a in apps}, {a.pk for a in again})
        self.assertEqual(PaymentApplication.objects.filter(payment=self.payment).count(), 2)
        self.credit_a.refresh_from_db()
        self.credit_b.refresh_from_db()
        self.assertEqual(payments.correction_credit_remaining(self.credit_a), 0)
        self.assertEqual(payments.correction_credit_remaining(self.credit_b), 0)


class C4OrdinaryPoolCapTest(TestCase):
    """C4: an ordinary refund or application is capped by the receipt's own
    (advance/other) headroom and can never consume a distinct credit pool."""

    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice1 = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "8")
        self.invoice2 = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 9), datetime.date(2026, 3, 24), "2")
        self.payment = _received(self.client_obj, self.account, 100000, "req-c4-pay")
        _apply(self.payment, self.invoice1, 80000, funding_kind=FUNDING_KIND_DIRECT)
        self.credit = CorrectionCredit.objects.create(payment=self.payment, amount_cents=20000, remaining_cents=20000)

    def test_blank_source_refund_beyond_ordinary_headroom_is_rejected(self):
        with self.assertRaises(funds.FundsServiceError):
            funds.create_refund_intent(self.client_obj, self.payment, 10000, request_id="req-c4-refund", actor="owner")

    def test_refund_sourced_from_credit_is_allowed(self):
        intent = funds.create_refund_intent(
            self.client_obj, self.payment, 10000, request_id="req-c4-credit-refund", actor="owner", correction_credit=self.credit
        )
        self.assertEqual(intent.amount_cents, 10000)

    def test_ordinary_application_cannot_consume_credit_pool(self):
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(
                self.payment,
                [{"invoice": self.invoice2, "amount_cents": 20000, "effective_date": datetime.date(2026, 4, 1), "funding_kind": FUNDING_KIND_DIRECT}],
                actor="owner",
            )


class C5FinalizeFailureGuidedRecoveryTest(TestCase):
    """C5: an expected PDF render/storage failure during a funded-correction
    confirmation rolls the whole operation back and guides a retry instead of a
    raw 500."""

    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "4", submit=False)
        self.payment = _received(self.client_obj, self.account, 40000, "req-c5-pay")
        self.app = _apply(self.payment, self.invoice, 40000)
        snapshot = __import__("core.invoice_documents", fromlist=["build_snapshot"]).build_snapshot(self.invoice)
        snapshot["service_lines"][0]["segments"][0]["hours"] = "3"
        self.proposal = funded_corrections.propose_funded_correction(
            self.invoice, mode=FUNDED_CORRECTION_MODE_SAME_NUMBER,
            reason="Reduce to $300.", actor="owner",
            proposed_snapshot=snapshot, request_id="req-c5-prop",
        )
        User.objects.create_user("owner", "o@example.com", "test-password-12345")
        self.client.login(username="owner", password="test-password-12345")

    def test_render_failure_leaves_proposal_open_and_nothing_moved(self):
        signature = funded_corrections.replacement_preview_signature(self.proposal) or ""
        with mock.patch("core.corrections.render_invoice_pdf", side_effect=FinalizeServiceError("storage down")):
            resp = self.client.post(
                reverse("funded_correction_confirm", kwargs={"pk": self.proposal.pk}),
                {"preview_signature": signature},
            )
        self.assertEqual(resp.status_code, 302)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.status, FUNDED_CORRECTION_OPEN)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.total_cents, 40000)
        self.app.refresh_from_db()
        self.assertEqual(self.app.status, APPLICATION_APPLIED)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.consumed_cents, 40000)
        follow = self.client.get(resp["Location"])
        self.assertContains(follow, "could not be produced")
