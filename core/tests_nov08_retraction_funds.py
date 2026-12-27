"""Isolated scratch regression for NOV08 F1/F2 (Codex runs the full suite).

F1: core/views.py invoice_create_replacement must check the unpaid guard against
    the fresh row BEFORE recording retraction evidence, on GET and POST, and
    guide a funded submitted invoice to its explicit funded-correction review.
    A rejected GET/POST (including a payment that arrives after the form opened)
    must leave the invoice, A/R membership, PDF, reservations and funds unchanged.
    The ordinary valid unpaid path and the invoice-detail action links stay correct.

F2: core/funds_views.py funds_list must read `correction_credits` through its
    related queryset (prefetched), not by iterating the RelatedManager. Mixed and
    ordinary-only receipts render with exact per-credit/ordinary amounts and no
    economic writes.

PDF-producing finalize runs under a temporary DATA_DIR override.
"""
import datetime
import tempfile
from pathlib import Path

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from core.tests_m3_004 import _make_base, _finalize, _received, _apply
from core.receivables import is_active_receivable
from core.payments import active_exposure_cents, available_funds_cents
from core.finalize import get_pdf_bytes
from core.models import (
    CorrectionCredit,
    Invoice,
    InvoicePDF,
    InvoiceWorkAllocation,
    PaymentApplication,
    Refund,
    RefundIntent,
)


def _owner():
    return User.objects.create_user("owner", "o@example.com", "test-password-12345")


class FundedReplacementGuardViewTest(TestCase):
    """F1: an unpaid replacement request must never withdraw a funded invoice."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="nov08-f1-")
        self.addCleanup(tmp.cleanup)
        settings = override_settings(DATA_DIR=Path(tmp.name))
        settings.enable()
        self.addCleanup(settings.disable)

        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.owner = _owner()
        self.client.force_login(self.owner)
        # 10h @ $100 => $1,000.00 submitted invoice (pinned Jan 1 issue / Jan 2 submit).
        self.invoice = _finalize(
            self.client_obj, self.engagement,
            datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10",
        )

    def _fund(self, request_id):
        payment = _received(self.client_obj, self.account, 40000, request_id)
        _apply(payment, self.invoice, 40000)
        return payment

    def _snapshot(self):
        self.invoice.refresh_from_db()
        pdf = self.invoice.pdf_versions.order_by("version").first()
        _, _, _ = get_pdf_bytes(self.invoice)
        return {
            "number": self.invoice.number,
            "status": self.invoice.status,
            "retracted_at": self.invoice.retracted_at,
            "superseded_by_id": self.invoice.superseded_by_id,
            "total_cents": self.invoice.frozen_total_cents,
            "pdf_count": InvoicePDF.objects.filter(invoice=self.invoice).count(),
            "pdf_sha": pdf.sha256_hex if pdf else None,
            "active_alloc": InvoiceWorkAllocation.objects.filter(
                invoice=self.invoice, is_active=True).count(),
            "applied_cents": active_exposure_cents(self.invoice),
            "replacements": Invoice.objects.filter(replacement_for=self.invoice).count(),
        }

    def _assert_unchanged(self, before, payment):
        after = self._snapshot()
        self.assertEqual(before, after)
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 40000)
        self.assertEqual(available_funds_cents(payment), 0)
        self.assertEqual(PaymentApplication.objects.filter(payment=payment).count(), 1)
        self.assertEqual(RefundIntent.objects.count(), 0)
        self.assertEqual(Refund.objects.count(), 0)
        # The funded invoice stays in active receivables: its $600 outstanding is not hidden.
        self.assertTrue(is_active_receivable(self.invoice))
        self.assertEqual(active_exposure_cents(self.invoice), 40000)

    def test_get_on_funded_invoice_redirects_without_evidence(self):
        payment = self._fund("req-f1-get")
        before = self._snapshot()
        response = self.client.get(reverse("invoice_create_replacement", args=[self.invoice.pk]))
        self.assertRedirects(
            response, reverse("funded_correction_review", args=[self.invoice.pk]))
        self._assert_unchanged(before, payment)

    def test_direct_post_on_funded_invoice_redirects_without_evidence(self):
        payment = self._fund("req-f1-post")
        before = self._snapshot()
        response = self.client.post(
            reverse("invoice_create_replacement", args=[self.invoice.pk]),
            {"retraction_date": "2026-03-25T09:30", "reference": "synthetic"},
        )
        self.assertRedirects(
            response, reverse("funded_correction_review", args=[self.invoice.pk]))
        self._assert_unchanged(before, payment)

    def test_payment_arriving_after_get_blocks_stale_post_without_evidence(self):
        # Form opened while the invoice was unpaid.
        open_form = self.client.get(reverse("invoice_create_replacement", args=[self.invoice.pk]))
        self.assertEqual(open_form.status_code, 200)
        self.assertIn("retraction_date", open_form.content.decode())

        # A payment arrives after the form was opened.
        payment = self._fund("req-f1-stale")
        before = self._snapshot()
        response = self.client.post(
            reverse("invoice_create_replacement", args=[self.invoice.pk]),
            {"retraction_date": "2026-03-25T09:30", "reference": "stale"},
        )
        self.assertRedirects(
            response, reverse("funded_correction_review", args=[self.invoice.pk]))
        self._assert_unchanged(before, payment)

    def test_ordinary_valid_unpaid_replacement_path_still_works(self):
        before = self._snapshot()
        self.assertEqual(before["applied_cents"], 0)
        response = self.client.post(
            reverse("invoice_create_replacement", args=[self.invoice.pk]),
            {"retraction_date": "2026-03-25T09:30", "reference": "A9-valid"},
        )
        self.assertEqual(response.status_code, 302)
        self.invoice.refresh_from_db()
        self.assertIsNotNone(self.invoice.retracted_at)
        self.assertTrue(Invoice.objects.filter(replacement_for=self.invoice).exists())

    def test_detail_page_suppresses_ordinary_action_only_when_funded(self):
        detail_url = reverse("invoice_detail", args=[self.invoice.pk])

        unpaid = self.client.get(detail_url)
        self.assertEqual(unpaid.status_code, 200)
        self.assertContains(unpaid, "Retract and replace")

        self._fund("req-f1-detail")
        funded = self.client.get(detail_url)
        self.assertEqual(funded.status_code, 200)
        self.assertNotContains(funded, "Retract and replace")
        self.assertContains(funded, "Correct this funded invoice")


class FundsListCreditRegressionTest(TestCase):
    """F2: the Funds page must render when a receipt carries a correction credit."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="nov08-f2-")
        self.addCleanup(tmp.cleanup)
        settings = override_settings(DATA_DIR=Path(tmp.name))
        settings.enable()
        self.addCleanup(settings.disable)

        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.owner = _owner()
        self.client.force_login(self.owner)

        # Mixed receipt: $100 available, $60 of it a correction-origin credit.
        self.mixed = _received(self.client_obj, self.account, 10000, "req-f2-mixed")
        self.credit = CorrectionCredit.objects.create(
            payment=self.mixed, amount_cents=6000, remaining_cents=6000)
        # Ordinary-only receipt: no correction credit.
        self.ordinary = _received(self.client_obj, self.account, 5000, "req-f2-ord")

    def _counts(self):
        return {
            "payments": PaymentApplication.objects.count(),
            "credits": CorrectionCredit.objects.count(),
            "intents": RefundIntent.objects.count(),
            "refunds": Refund.objects.count(),
        }

    def test_funds_page_renders_mixed_and_ordinary_without_500(self):
        self.assertEqual(self._counts()["intents"], 0)
        response = self.client.get(reverse("funds_list"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()

        # Exact per-credit and ordinary amounts for the mixed receipt.
        self.assertIn(f"Correction credit #{self.credit.pk} ($60.00)", body)
        self.assertIn("credits $60.00", body)
        self.assertIn("advance/other $40.00", body)
        # Exactly one credit option exists (the ordinary-only receipt has none).
        self.assertEqual(body.count("Correction credit #"), 1)

        # No economic writes from a read-only page load.
        self.assertEqual(self._counts(), {"payments": 0, "credits": 1, "intents": 0, "refunds": 0})
        self.mixed.refresh_from_db()
        self.ordinary.refresh_from_db()
        self.assertEqual(self.mixed.consumed_cents, 0)
        self.assertEqual(self.mixed.reserved_cents, 0)
        self.assertEqual(available_funds_cents(self.mixed), 10000)
        self.assertEqual(available_funds_cents(self.ordinary), 5000)
        self.assertEqual(self.credit.remaining_cents, 6000)
