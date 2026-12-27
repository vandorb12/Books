"""Synthetic checkpoints for the expense-to-invoice reimbursement workflow."""

from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .expense_reimbursements import (
    ExpenseReimbursementError,
    get_purchase_recovery,
    link_expense_to_purchase,
)
from .expense_review import ExpenseReviewError, confirm_expense_review, prepare_expense_review
from .expenses import capture_expense, ensure_capture_for_purchase, new_capture_token, upload_capture_receipt
from .finalize import finalize_invoice, get_pdf_bytes, mark_submitted
from .invoice_packets import build_invoice_packet
from .invoices import create_draft
from .ledger import ensure_chart
from .ledger_cutover import record_opening_position
from .models import Business, Client, Engagement, FinancialAccount, JournalEntry, LedgerAccount, LegacyInvoice
from .payments import apply_payment, confirm_payment, record_payment
from .posting import post_event
from .purchases import allocate_purchases_to_draft, create_purchase, upload_receipt
from .receipt_review import confirm_receipt_review, prepare_receipt_review
from .tests_invoice_packets import sample_pdf


class ExpenseReimbursementTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        Business.objects.create(name="Synthetic IT")
        cls.customer = Client.objects.create(name="Synthetic customer")
        cls.other_customer = Client.objects.create(name="Other synthetic customer")
        cls.card = FinancialAccount.objects.create(
            name="Personal card", account_type="credit_card", ownership="personal"
        )
        cls.bank = FinancialAccount.objects.create(
            name="Business checking", account_type="checking", ownership="business"
        )
        ensure_chart()
        cls.category = LedgerAccount.objects.get(code="5000")

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        settings = self.settings(DATA_DIR=Path(directory.name))
        settings.enable()
        self.addCleanup(settings.disable)

    def expense(self, amount=20000, *, mixed=False):
        capture, _created = capture_expense(
            new_capture_token(), date(2026, 10, 12), amount,
            vendor="Synthetic supplier", business_purpose="Customer equipment",
        )
        facts = {
            "classification": "mixed" if mixed else "business",
            "funding_account_id": self.card.pk,
            "expense_ledger_id": self.category.pk,
            "business_cents": amount - 1 if mixed else amount,
            "personal_cents": 1 if mixed else 0,
        }
        plan = prepare_expense_review(capture.pk, **facts)
        confirm_expense_review(capture.pk, **facts, actor="synthetic owner", expected_digest=plan.digest)
        return capture

    def invoice(self, purchases):
        invoice = create_draft(self.customer)
        allocate_purchases_to_draft(invoice, purchases)
        self.assertEqual(get_purchase_recovery(purchases[0])["state"], "reserved")
        finalized = finalize_invoice(invoice, timezone.localdate() + timedelta(days=30))
        return mark_submitted(finalized, reference="synthetic bill")

    def receive(self, invoice, cents, *, review=True):
        payment = confirm_payment(record_payment(self.customer, cents), timezone.localdate(), self.bank)
        apply_payment(
            payment, [{"invoice": invoice, "amount_cents": cents, "effective_date": timezone.localdate()}]
        )
        if review:
            facts = {"service_cents": 0, "reimbursement_cents": cents, "credit_cents": 0, "advance_cents": 0}
            plan = prepare_receipt_review(payment, facts)
            confirm_receipt_review(payment, facts, actor="synthetic owner", reason="customer reimbursement",
                                   expected_signature=plan.signature)
        return payment

    def test_link_issue_and_recover_one_personally_funded_purchase(self):
        capture = self.expense()
        payload = sample_pdf("Synthetic hardware receipt")
        original_receipt = upload_capture_receipt(capture, payload, "hardware.pdf", "application/pdf")
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        self.assertEqual(link_expense_to_purchase(capture.pk, client_id=self.customer.pk).pk, purchase.pk)
        self.assertEqual(purchase.current_receipt.storage_path, original_receipt.storage_path)
        self.assertEqual(purchase.current_receipt.sha256_hex, original_receipt.sha256_hex)
        self.assertEqual(get_purchase_recovery(purchase)["state"], "unbilled")
        invoice = self.invoice([purchase])
        issued, _filename, _content_type = get_pdf_bytes(invoice)
        combined, _name = build_invoice_packet(invoice)
        self.assertGreater(len(combined), len(issued))
        self.assertEqual(invoice.frozen_reimbursements_cents, 20000)
        self.assertEqual(get_purchase_recovery(purchase)["state"], "billed")
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.receive(invoice, 20000)
        recovery = get_purchase_recovery(purchase)
        self.assertEqual((recovery["state"], recovery["recovered_cents"]), ("resolved", 20000))
        self.assertEqual(JournalEntry.objects.filter(event_key=capture.derived_event_key).count(), 1)
        self.assertEqual(JournalEntry.objects.count(), 2)
        self.assertTrue(JournalEntry.objects.filter(lines__account__code="4100", lines__amount_cents=20000).exists())
        self.assertFalse(JournalEntry.objects.filter(lines__account__code="4000").exists())
        self.assertEqual(get_pdf_bytes(invoice)[0], issued)

    def test_optional_receipt_and_mixed_or_cross_client_refusal(self):
        capture = self.expense()
        wrong_engagement = Engagement.objects.create(client=self.other_customer, description="Other engagement")
        with self.assertRaises(ExpenseReimbursementError):
            link_expense_to_purchase(capture.pk, client_id=self.customer.pk, engagement_id=wrong_engagement.pk)
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        self.assertIsNone(purchase.current_receipt)
        with self.assertRaises(ExpenseReimbursementError):
            link_expense_to_purchase(capture.pk, client_id=self.other_customer.pk)
        mixed = self.expense(mixed=True)
        with self.assertRaises(ExpenseReimbursementError):
            link_expense_to_purchase(mixed.pk, client_id=self.customer.pk)

    def test_receipt_uploaded_after_link_updates_the_existing_purchase(self):
        capture = self.expense()
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        # The object predates the link, as an in-flight upload request can.
        self.assertIsNone(capture.linked_purchase_id)
        first = upload_capture_receipt(capture, sample_pdf("First file"), "first.pdf", "application/pdf")
        second = upload_capture_receipt(capture, sample_pdf("Second file"), "second.pdf", "application/pdf")
        self.assertEqual(purchase.current_receipt.storage_path, second.storage_path)
        self.assertEqual(purchase.receipts.count(), 2)
        self.assertTrue(purchase.receipts.filter(storage_path=first.storage_path, is_current=False).exists())
        self.assertTrue(Path(first.storage_path).is_file())
        self.assertEqual(JournalEntry.objects.count(), 1)

    def test_partial_grouped_and_unreviewed_money_require_review(self):
        purchases = [
            link_expense_to_purchase(self.expense(amount).pk, client_id=self.customer.pk)
            for amount in (8000, 12000)
        ]
        invoice = self.invoice(purchases)
        self.receive(invoice, 6000)
        for purchase in purchases:
            recovery = get_purchase_recovery(purchase)
            self.assertEqual(recovery["state"], "needs_review")
            self.assertEqual(recovery["invoice_recovered_cents"], 6000)
            self.assertIsNone(recovery["recovered_cents"])
        self.receive(invoice, 1000, review=False)
        self.assertEqual(get_purchase_recovery(purchases[0])["state"], "needs_review")

    def test_link_route_and_historical_coverage_without_payment_evidence(self):
        capture = self.expense()
        detail_url = reverse("expense_capture_detail", args=[capture.pk])
        link_url = reverse("expense_reimbursement", args=[capture.pk])
        self.assertEqual(self.client.get(link_url).status_code, 302)
        self.client.force_login(get_user_model().objects.create_user("reimbursement-owner"))
        self.assertContains(self.client.get(detail_url), link_url)
        self.assertContains(self.client.get(link_url), "Client")
        request = {"client": self.customer.pk, "link_expense": "1"}
        response = self.client.post(link_url, request, follow=True)
        capture.refresh_from_db()
        purchase = capture.linked_purchase
        self.assertIsNotNone(purchase)
        self.assertContains(response, "Not billed")
        self.assertContains(response, detail_url)
        self.client.post(link_url, request)
        self.assertEqual(self.customer.purchases.count(), 1)

        legacy = LegacyInvoice.objects.create(
            client=self.customer, original_id="synthetic legacy", evidence_source="synthetic",
            reviewed_at=timezone.now(),
        )
        legacy.covered_purchases.add(purchase)
        recovery = get_purchase_recovery(purchase)
        self.assertEqual(recovery["state"], "needs_review")
        self.assertIsNone(recovery["recovered_cents"])

    def test_existing_unbilled_purchase_can_be_reviewed_with_its_original_receipt(self):
        purchase = create_purchase(
            self.customer, date(2026, 10, 12), "Synthetic original", 20000, business_purpose="Customer equipment"
        )
        receipt = upload_receipt(purchase, sample_pdf("Retained receipt"), "original.pdf", "application/pdf")
        capture, _created = ensure_capture_for_purchase(purchase)
        facts = {
            "classification": "business", "funding_account_id": self.card.pk,
            "expense_ledger_id": self.category.pk, "business_cents": 20000, "personal_cents": 0,
        }
        plan = prepare_expense_review(capture.pk, **facts)
        review = confirm_expense_review(capture.pk, **facts, actor="synthetic owner", expected_digest=plan.digest)
        references = {(ref["kind"], ref["ref"]) for ref in review.posting_record.entry.source_refs}
        self.assertIn(("reimbursable_purchase", str(purchase.pk)), references)
        self.assertIn(("purchase_receipt", str(receipt.pk)), references)
        self.assertEqual(self.customer.purchases.count(), 1)
        self.assertEqual(purchase.current_receipt.pk, receipt.pk)

    def test_legacy_billing_evidence_keeps_unreviewed_purchase_in_review(self):
        purchase = create_purchase(
            self.customer, date(2026, 10, 12), "Synthetic original", 20000, business_purpose="Customer equipment"
        )
        legacy = LegacyInvoice.objects.create(
            client=self.customer, original_id="historic billing", evidence_source="synthetic",
            reviewed_at=timezone.now(),
        )
        legacy.covered_purchases.add(purchase)
        capture, _created = ensure_capture_for_purchase(purchase)
        with self.assertRaises(ExpenseReviewError):
            prepare_expense_review(
                capture.pk, classification="business", funding_account_id=self.card.pk,
                expense_ledger_id=self.category.pk, business_cents=20000, personal_cents=0,
            )
        self.assertFalse(JournalEntry.objects.exists())

    def test_late_opening_checkpoint_blocks_an_older_preview(self):
        captured_on = date(2026, 10, 12)
        capture, _created = capture_expense(
            new_capture_token(), captured_on, 20000,
            vendor="Synthetic supplier", business_purpose="Customer equipment",
        )
        facts = {
            "classification": "business", "funding_account_id": self.bank.pk,
            "expense_ledger_id": self.category.pk, "business_cents": 20000, "personal_cents": 0,
        }
        before = prepare_expense_review(capture.pk, **facts)
        record_opening_position(
            account=self.bank, closing_balance_cents=50000, economic_date=captured_on,
            source_ref={"kind": "statement", "ref": "synthetic checkpoint"}, reviewer="synthetic owner",
        )
        with self.assertRaisesRegex(ExpenseReviewError, "backfill"):
            confirm_expense_review(capture.pk, **facts, actor="synthetic owner", expected_digest=before.digest)
        self.assertFalse(JournalEntry.objects.filter(event_key=capture.derived_event_key).exists())

    def test_historical_posting_with_capture_reference_blocks_second_review(self):
        when = date(2026, 10, 12)
        purchase = create_purchase(self.customer, when, "Synthetic original", 20000, business_purpose="Equipment")
        capture, _created = ensure_capture_for_purchase(purchase)
        post_event(
            event_key="synthetic-prior-review", currency="USD", economic_date=when,
            actor="synthetic owner", reason="older review identity", lines=[], no_business_posting=True,
            source_refs=[{"kind": "expense_capture", "ref": str(capture.pk)}],
        )
        with self.assertRaises(ExpenseReviewError):
            prepare_expense_review(
                capture.pk, classification="business", funding_account_id=self.card.pk,
                expense_ledger_id=self.category.pk, business_cents=20000, personal_cents=0,
            )
        self.assertFalse(JournalEntry.objects.exists())
