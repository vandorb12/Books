"""M3 round-5 E1–E2: storage-directory resolution/creation inside the recovery
boundary, and a fresh demo seed whose starting amounts match the published human
exercise (credit left unapplied) with the correct refund-before-apply sequence.

Controlling documents: M3_CODE_REVIEW.md round-5 findings E1–E2 (completing D4/D5);
M3_IMPLEMENTATION_HANDOFF.md (atomic funded operations, funding provenance);
M0_TECHNICAL_PLAN.md (protected document storage; a real storage failure is a
recoverable condition, not a crash). Money is integer USD cents. These tests
exercise the service boundary and the deterministic fresh-seed state, not merely a
UI path.
"""

import datetime
from unittest import mock

from django.core.management import call_command
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from . import funds, funded_corrections, payments
from .corrections import correct_finalized_invoice
from .finalize import FinalizeServiceError
from .invoice_documents import build_snapshot
from .models import (
    APPLICATION_APPLIED,
    CLIENT_PAYMENT_RECEIVED,
    CorrectionCredit,
    FUNDED_CORRECTION_CONFIRMED,
    FUNDED_CORRECTION_MODE_SAME_NUMBER,
    FUNDED_CORRECTION_OPEN,
    Invoice,
    InvoicePDF,
    ClientPayment,
    PaymentApplication,
)
from .tests_m3_004 import _apply, _finalize, _make_base, _received


class E1StorageDirectoryBoundaryTest(TestCase):
    """E1: creating/resolving the PDF storage directory is inside the same
    OSError→FinalizeServiceError recovery boundary as the file write, so a
    directory permission/create failure is recoverable (not a 500) and leaves the
    original PDF and every economic record intact."""

    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "4", submit=False)
        self.original = InvoicePDF.objects.get(invoice=self.invoice, is_current=True)

    def test_directory_create_failure_raises_domain_error_and_keeps_original(self):
        with mock.patch("core.corrections._pdf_dir", side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaises(FinalizeServiceError):
                correct_finalized_invoice(self.invoice, self.invoice.due_date)
        current = InvoicePDF.objects.filter(invoice=self.invoice, is_current=True)
        self.assertEqual(current.count(), 1)
        self.assertEqual(current.first().pk, self.original.pk)
        self.assertEqual(InvoicePDF.objects.filter(invoice=self.invoice).count(), 1)


class E1FundedConfirmDirectoryFailureTest(TestCase):
    """E1 (HTTP): a directory permission failure during a funded same-number
    confirmation is guided recovery, nothing moves, and a retry after storage is
    available succeeds while retaining the original PDF version."""

    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "4", submit=False)
        self.payment = _received(self.client_obj, self.account, 40000, "req-e1-pay")
        self.app = _apply(self.payment, self.invoice, 40000)
        snapshot = build_snapshot(self.invoice)
        snapshot["service_lines"][0]["segments"][0]["hours"] = "3"
        self.proposal = funded_corrections.propose_funded_correction(
            self.invoice, mode=FUNDED_CORRECTION_MODE_SAME_NUMBER,
            reason="Reduce to $300.", actor="owner",
            proposed_snapshot=snapshot, request_id="req-e1-prop",
        )
        User.objects.create_user("owner", "o@example.com", "test-password-12345")
        self.client.login(username="owner", password="test-password-12345")

    def _confirm(self):
        signature = funded_corrections.replacement_preview_signature(self.proposal) or ""
        return self.client.post(
            reverse("funded_correction_confirm", kwargs={"pk": self.proposal.pk}),
            {"preview_signature": signature},
        )

    def test_directory_failure_recovers_and_nothing_moved(self):
        with mock.patch("core.corrections._pdf_dir", side_effect=PermissionError(13, "Permission denied")):
            resp = self._confirm()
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

    def test_retry_after_directory_failure_succeeds_and_retains_original(self):
        with mock.patch("core.corrections._pdf_dir", side_effect=PermissionError(13, "Permission denied")):
            self._confirm()
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.status, FUNDED_CORRECTION_OPEN)
        original_pk = InvoicePDF.objects.get(invoice=self.invoice, is_current=True).pk

        resp = self._confirm()  # storage available this time
        self.assertEqual(resp.status_code, 302)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.status, FUNDED_CORRECTION_CONFIRMED)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.total_cents, 30000)
        versions = InvoicePDF.objects.filter(invoice=self.invoice)
        self.assertEqual(versions.count(), 2)
        self.assertTrue(versions.filter(pk=original_pk).exists())  # original retained
        self.assertEqual(versions.filter(is_current=True).count(), 1)
        self.assertNotEqual(versions.filter(is_current=True).first().pk, original_pk)


class E2FreshSeedStateTest(TestCase):
    """E2: a fresh seed yields exactly the published starting amounts — the mixed
    receipt has $60.00 available and a $60.00 unapplied credit, the credit target
    is unfunded, and the $400.00 invoice is fully paid and ready for a same-number
    correction."""

    def setUp(self):
        call_command("seed_m3_demo")

    def _mixed_receipt(self):
        return ClientPayment.objects.get(request_id="demo-req-5")

    def test_scenario9_starting_amounts(self):
        receipt = self._mixed_receipt()
        self.assertEqual(receipt.status, CLIENT_PAYMENT_RECEIVED)
        self.assertEqual(receipt.amount_cents, 10000)
        self.assertEqual(receipt.consumed_cents, 4000)
        self.assertEqual(payments.available_funds_cents(receipt), 6000)
        credit = CorrectionCredit.objects.get(payment=receipt)
        self.assertEqual(payments.correction_credit_remaining(credit), 6000)
        self.assertEqual(payments.correction_credit_spendable_cents(receipt), 6000)
        # ordinary headroom is available minus spendable credit = 0
        self.assertEqual(payments.available_funds_cents(receipt) - payments.correction_credit_spendable_cents(receipt), 0)
        target = Invoice.objects.get(frozen_service_cents=10000, submission_date__isnull=True)
        self.assertEqual(target.total_cents, 10000)
        self.assertEqual(PaymentApplication.objects.filter(invoice=target, status=APPLICATION_APPLIED).count(), 0)

    def test_scenario10_starting_amounts(self):
        correctable = Invoice.objects.get(frozen_service_cents=40000, submission_date__isnull=True)
        self.assertEqual(correctable.total_cents, 40000)
        applied = PaymentApplication.objects.filter(invoice=correctable, status=APPLICATION_APPLIED)
        self.assertEqual(sum(a.amount_cents for a in applied), 40000)
        receipt = ClientPayment.objects.get(request_id="demo-req-6")
        self.assertEqual(payments.available_funds_cents(receipt), 0)


class E2FreshSeedSequenceTest(TestCase):
    """E2: the published human sequence works on the fresh seed in order — refund
    from the ordinary source is rejected, a credit-sourced refund reserves then
    cancels cleanly, and only then is the $60.00 credit applied to the target."""

    def setUp(self):
        call_command("seed_m3_demo")
        self.receipt = ClientPayment.objects.get(request_id="demo-req-5")
        self.credit = CorrectionCredit.objects.get(payment=self.receipt)
        self.target = Invoice.objects.get(frozen_service_cents=10000, submission_date__isnull=True)
        self.client_obj = self.receipt.client

    def test_ordinary_refund_rejected_then_credit_refund_reserves_and_cancels(self):
        with self.assertRaises(funds.FundsServiceError):
            funds.create_refund_intent(self.client_obj, self.receipt, 1, request_id="e2-ord-refund", actor="owner")
        intent = funds.create_refund_intent(
            self.client_obj, self.receipt, 3000, request_id="e2-credit-refund", actor="owner", correction_credit=self.credit
        )
        self.receipt.refresh_from_db()
        self.assertEqual(self.receipt.reserved_cents, 3000)
        funds.cancel_refund_intent(intent, "not needed", actor="owner")
        self.receipt.refresh_from_db()
        self.assertEqual(self.receipt.reserved_cents, 0)
        self.assertEqual(payments.available_funds_cents(self.receipt), 6000)
        self.assertEqual(payments.correction_credit_remaining(self.credit), 6000)

    def test_credit_application_fills_target_exactly(self):
        funds.apply_correction_credit(
            self.receipt, self.target, 6000, datetime.date(2026, 6, 20), actor="owner", request_id="e2-apply"
        )
        self.credit.refresh_from_db()
        self.receipt.refresh_from_db()
        self.assertEqual(payments.correction_credit_remaining(self.credit), 0)
        self.assertEqual(payments.available_funds_cents(self.receipt), 0)
        applied = PaymentApplication.objects.filter(invoice=self.target, status=APPLICATION_APPLIED)
        self.assertEqual(sum(a.amount_cents for a in applied), 6000)
