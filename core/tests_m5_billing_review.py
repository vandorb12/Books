"""M5 final blocker: a linked reviewed expense that no longer stands as one wholly
business charge stops reimbursable-purchase billing, with the reason shown.

Covered behavior, in the order the owner meets it:

* a vendor refund recorded against the reviewed expense — before or after the
  expense was linked to a purchase;
* a latest correction that makes the expense mixed (or otherwise not the whole
  gross amount the purchase bills) — before or after linkage;
* an ambiguous posting chain behind the recorded basis;
* selection, allocation, and finalization all give the same answer, re-read from
  the database each time, so a draft assembled before the refund or correction
  cannot be issued afterwards;
* the original purchase, capture, review, issued invoice and its PDF are never
  changed by a blocker; an unreviewed historical M2 purchase keeps its accepted
  M2 billing behaviour.

Every record here is synthetic. No ledger posting is written by the blocker
itself: it is read-only.
"""

from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .expense_corrections import (
    ExpenseCorrectionError,
    confirm_expense_correction,
    prepare_expense_correction,
)
from .expense_refunds import ExpenseRefundError, confirm_expense_refund, prepare_expense_refund
from .expense_reimbursements import ExpenseReimbursementError, link_expense_to_purchase
from .expense_review import confirm_expense_review, prepare_expense_review
from .expenses import capture_expense, new_capture_token
from .finalize import FinalizeServiceError, finalize_invoice, get_pdf_bytes, mark_submitted
from .invoices import create_draft
from .ledger import ensure_chart
from .ledger_corrections import reverse_and_replace
from .models import (
    INVOICE_STATUS_DRAFT,
    INVOICE_STATUS_SUBMITTED,
    Business,
    Client,
    ExpenseCapture,
    ExpenseCorrection,
    ExpenseRefund,
    ExpenseReview,
    FinancialAccount,
    Invoice,
    InvoiceNumberReservation,
    InvoicePDF,
    LedgerAccount,
    ReimbursablePurchase,
)
from .purchases import (
    PurchaseServiceError,
    allocate_purchases_to_draft,
    check_purchase_billing_blockers,
    create_purchase,
    partition_unbilled_purchases,
    purchase_billing_blocker,
)


class PurchaseBillingBlockerTest(TestCase):
    """The blocker, and every billing path that must honour it."""

    @classmethod
    def setUpTestData(cls):
        Business.objects.create(name="Synthetic IT")
        cls.owner = get_user_model().objects.create_user(username="synthetic-owner", password="x")
        cls.customer = Client.objects.create(name="Synthetic customer")
        cls.card = FinancialAccount.objects.create(
            name="Business credit card", account_type="credit_card", ownership="business"
        )
        ensure_chart()
        cls.category = LedgerAccount.objects.get(code="5000")
        cls.card_ledger = LedgerAccount.objects.get(code=f"FA-{cls.card.pk}")

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        settings = self.settings(DATA_DIR=Path(directory.name))
        settings.enable()
        self.addCleanup(settings.disable)

    # --- synthetic fixtures ------------------------------------------------

    def expense(self, amount=20000):
        """A capture whose confirmed review says: wholly business, this card."""
        capture, _created = capture_expense(
            new_capture_token(), date(2026, 10, 12), amount,
            vendor="Synthetic supplier", business_purpose="Customer equipment",
        )
        facts = {
            "classification": "business", "funding_account_id": self.card.pk,
            "expense_ledger_id": self.category.pk,
            "business_cents": amount, "personal_cents": 0,
        }
        plan = prepare_expense_review(capture.pk, **facts)
        confirm_expense_review(capture.pk, **facts, actor="synthetic owner", expected_digest=plan.digest)
        return capture

    def refund(self, capture, *, amount_cents, business_cents, personal_cents=0):
        facts = {
            "request_id": uuid4(), "destination_account_id": self.card.pk,
            "received_on": date(2026, 10, 14), "amount_cents": amount_cents,
            "business_cents": business_cents, "personal_cents": personal_cents,
            "reason": "Vendor credited the returned item",
        }
        plan = prepare_expense_refund(capture.pk, **facts)
        return confirm_expense_refund(
            capture.pk, **facts, actor="synthetic owner", expected_digest=plan.digest
        )

    def correct_to_mixed(self, capture, *, business_cents, personal_cents):
        facts = {
            "classification": "mixed", "funding_account_id": self.card.pk,
            "expense_ledger_id": self.category.pk,
            "business_cents": business_cents, "personal_cents": personal_cents,
            "effective_date": date(2026, 11, 2),
            "reason": "The vendor invoice shows part of this was personal",
        }
        request_id = uuid4()
        plan = prepare_expense_correction(capture.pk, request_id=request_id, **facts)
        return confirm_expense_correction(
            capture.pk, request_id=request_id, actor="synthetic owner",
            expected_digest=plan.digest, **facts,
        )

    def draft_with(self, purchase):
        draft = create_draft(self.customer)
        allocate_purchases_to_draft(draft, [purchase])
        return draft

    # --- a clean reviewed purchase is not blocked --------------------------

    def test_a_wholly_business_reviewed_purchase_stays_billable(self):
        capture = self.expense()
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        self.assertIsNone(purchase_billing_blocker(purchase))

        billable, blocked = partition_unbilled_purchases(self.customer)
        self.assertEqual([p.pk for p in billable], [purchase.pk])
        self.assertEqual(blocked, [])

        draft = self.draft_with(purchase)
        self.assertEqual(check_purchase_billing_blockers(draft), [])
        issued = mark_submitted(
            finalize_invoice(draft, timezone.localdate() + timedelta(days=30)),
            reference="synthetic bill",
        )
        self.assertEqual(issued.status, INVOICE_STATUS_SUBMITTED)
        self.assertTrue(get_pdf_bytes(issued)[0])
        self.assertIsNone(purchase_billing_blocker(purchase))

    def test_an_unreviewed_historical_purchase_keeps_its_accepted_billing(self):
        # M2 purchases recorded before M5 review: no capture, no review row, so
        # nothing here infers a split they never recorded.
        purchase = create_purchase(
            client=self.customer, purchase_date=date(2026, 9, 4),
            description="Legacy synthetic monitor", amount_cents=15000,
        )
        self.assertIsNone(purchase_billing_blocker(purchase))
        draft = self.draft_with(purchase)
        self.assertEqual(check_purchase_billing_blockers(draft), [])
        issued = finalize_invoice(draft, timezone.localdate() + timedelta(days=30))
        self.assertEqual(issued.status, "finalized")

    # --- vendor refunds ----------------------------------------------------

    def test_a_full_refund_before_linking_refuses_to_create_a_purchase(self):
        capture = self.expense()
        self.refund(capture, amount_cents=20000, business_cents=20000)
        with self.assertRaises(ExpenseReimbursementError) as caught:
            link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        self.assertIn("vendor refund", str(caught.exception))
        capture.refresh_from_db()
        self.assertIsNone(capture.linked_purchase)
        self.assertEqual(ReimbursablePurchase.objects.count(), 0)
        self.assertEqual(ExpenseRefund.objects.count(), 1)

    def test_a_partial_refund_before_linking_refuses_to_create_a_purchase(self):
        capture = self.expense()
        self.refund(capture, amount_cents=5000, business_cents=5000)
        with self.assertRaises(ExpenseReimbursementError) as caught:
            link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        self.assertIn("Review the refunds first", str(caught.exception))
        self.assertEqual(ReimbursablePurchase.objects.count(), 0)

    def test_a_refund_after_linking_blocks_the_purchase_from_being_billed(self):
        capture = self.expense()
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        self.assertIsNone(purchase_billing_blocker(purchase))

        self.refund(capture, amount_cents=5000, business_cents=5000)

        reason = purchase_billing_blocker(purchase)
        self.assertIsNotNone(reason)
        self.assertIn("recorded vendor refund", reason)
        self.assertIn("Needs Review", reason)
        self.assertIn("cannot be added to an invoice", reason)

        billable, blocked = partition_unbilled_purchases(self.customer)
        self.assertEqual(billable, [])
        self.assertEqual([b["purchase"].pk for b in blocked], [purchase.pk])
        self.assertEqual(blocked[0]["reason"], reason)

        draft = create_draft(self.customer)
        with self.assertRaises(PurchaseServiceError) as caught:
            allocate_purchases_to_draft(draft, [purchase])
        self.assertIn(reason, str(caught.exception))
        self.assertFalse(draft.purchase_allocations.exists())

        # The original records are untouched by the blocker.
        purchase.refresh_from_db()
        capture.refresh_from_db()
        self.assertEqual(purchase.amount_cents, 20000)
        self.assertEqual(capture.linked_purchase_id, purchase.pk)
        self.assertEqual(ReimbursablePurchase.objects.count(), 1)

    def test_a_refund_recorded_while_a_draft_was_open_blocks_finalization(self):
        capture = self.expense()
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        draft = self.draft_with(purchase)
        self.assertEqual(draft.status, INVOICE_STATUS_DRAFT)

        self.refund(capture, amount_cents=3000, business_cents=3000)

        with self.assertRaises(FinalizeServiceError) as caught:
            finalize_invoice(draft, timezone.localdate() + timedelta(days=30))
        self.assertIn("recorded vendor refund", str(caught.exception))

        draft.refresh_from_db()
        self.assertEqual(draft.status, INVOICE_STATUS_DRAFT)
        self.assertIsNone(draft.number)
        self.assertFalse(draft.document_snapshot)
        self.assertEqual(InvoicePDF.objects.filter(invoice=draft).count(), 0)
        # Refused before any number was taken, so no reservation gap is burned.
        self.assertEqual(InvoiceNumberReservation.objects.count(), 0)
        self.assertEqual(draft.purchase_allocations.count(), 1)

    # --- corrections -------------------------------------------------------

    def test_a_correction_to_mixed_before_linking_refuses_to_create_a_purchase(self):
        capture = self.expense()
        self.correct_to_mixed(capture, business_cents=14000, personal_cents=6000)
        with self.assertRaises(ExpenseReimbursementError) as caught:
            link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        self.assertIn("wholly business", str(caught.exception))
        self.assertEqual(ReimbursablePurchase.objects.count(), 0)

    def test_a_correction_to_mixed_after_linking_blocks_the_purchase(self):
        capture = self.expense()
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        review = ExpenseReview.objects.get(capture=capture)

        self.correct_to_mixed(capture, business_cents=14000, personal_cents=6000)

        reason = purchase_billing_blocker(purchase)
        self.assertIsNotNone(reason)
        self.assertIn("6000 cents personal", reason)
        self.assertIn("Needs Review", reason)

        billable, blocked = partition_unbilled_purchases(self.customer)
        self.assertEqual(billable, [])
        self.assertEqual([b["purchase"].pk for b in blocked], [purchase.pk])

        draft = create_draft(self.customer)
        with self.assertRaises(PurchaseServiceError) as caught:
            allocate_purchases_to_draft(draft, [purchase])
        self.assertIn(reason, str(caught.exception))

        # The immutable reviewed decision and the purchase are both preserved;
        # the correction is a new row, exactly as M5-004 records it.
        review.refresh_from_db()
        purchase.refresh_from_db()
        self.assertEqual((review.business_cents, review.personal_cents), (20000, 0))
        self.assertEqual(purchase.amount_cents, 20000)
        self.assertEqual(ExpenseCorrection.objects.count(), 1)

    def test_a_correction_cannot_re_split_a_purchase_a_draft_already_reserves(self):
        # The accepted M5-004 guard still owns the already-reserved direction: a
        # correction that would change what a draft or issued invoice recovers is
        # refused, so a reserved purchase cannot be made blocked by a correction.
        # The new blocker owns the not-yet-billed direction (the tests above).
        capture = self.expense()
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        draft = self.draft_with(purchase)

        with self.assertRaises(ExpenseCorrectionError):
            self.correct_to_mixed(capture, business_cents=12000, personal_cents=8000)

        self.assertEqual(ExpenseCorrection.objects.count(), 0)
        self.assertIsNone(purchase_billing_blocker(purchase))
        self.assertEqual(check_purchase_billing_blockers(draft), [])
        issued = finalize_invoice(draft, timezone.localdate() + timedelta(days=30))
        self.assertEqual(issued.status, "finalized")
        self.assertEqual(issued.frozen_reimbursements_cents, 20000)

    # --- ambiguous posting chain -------------------------------------------

    def test_a_posting_that_moved_without_a_recorded_correction_blocks_billing(self):
        capture = self.expense()
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        review = ExpenseReview.objects.get(capture=capture)

        # An out-of-band ledger correction (no ExpenseCorrection row) leaves the
        # reviewed basis standing on a revision the event chain has moved past.
        reverse_and_replace(
            review.event_key,
            target_revision=1,
            replacement_lines=[
                {"account_id": self.category.pk, "direction": "debit", "amount_cents": 20000},
                {"account_id": self.card_ledger.pk, "direction": "credit", "amount_cents": 20000},
            ],
            actor="synthetic owner",
            reason="Synthetic out-of-band re-post for the blocker check",
            economic_date=date(2026, 11, 2),
        )
        self.assertEqual(ExpenseCorrection.objects.count(), 0)

        reason = purchase_billing_blocker(purchase)
        self.assertIsNotNone(reason)
        self.assertIn("without a recorded correction", reason)
        self.assertIn("posting chain is reviewed", reason)

        draft = create_draft(self.customer)
        with self.assertRaises(PurchaseServiceError) as caught:
            allocate_purchases_to_draft(draft, [purchase])
        self.assertIn("posting chain", str(caught.exception))

    # --- issued billing is never rewritten ---------------------------------

    def test_a_later_refund_leaves_an_issued_invoice_and_its_pdf_untouched(self):
        capture = self.expense()
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        draft = self.draft_with(purchase)
        issued = mark_submitted(
            finalize_invoice(draft, timezone.localdate() + timedelta(days=30)),
            reference="synthetic bill",
        )
        pdf_before, name_before, _type = get_pdf_bytes(issued)
        allocation = issued.purchase_allocations.get()
        version_before = issued.pdf_versions.get(is_current=True)

        refund = self.refund(capture, amount_cents=5000, business_cents=5000)

        # The refund is recorded and marked for billing review; nothing about the
        # issued invoice is adjusted, and no new billing is opened for it.
        self.assertTrue(refund.billing_review_required)
        issued.refresh_from_db()
        self.assertEqual(issued.status, INVOICE_STATUS_SUBMITTED)
        self.assertEqual(issued.frozen_reimbursements_cents, 20000)
        allocation.refresh_from_db()
        self.assertEqual(allocation.amount_cents_snapshot, 20000)
        self.assertEqual(issued.pdf_versions.get(is_current=True).pk, version_before.pk)
        self.assertEqual(get_pdf_bytes(issued)[0], pdf_before)
        self.assertEqual(get_pdf_bytes(issued)[1], name_before)
        self.assertEqual(InvoicePDF.objects.filter(invoice=issued).count(), 1)

        # And the same purchase cannot be re-billed on a new draft.
        purchase.refresh_from_db()
        with self.assertRaises(PurchaseServiceError):
            allocate_purchases_to_draft(create_draft(self.customer), [purchase])

    # --- the reason is shown, not hidden -----------------------------------

    def test_the_draft_page_names_the_blocked_expense_instead_of_hiding_it(self):
        # One purchase was chosen for this draft before the vendor money arrived;
        # another is still unbilled. Both must be named, neither may be hidden.
        first_capture = self.expense()
        first = link_expense_to_purchase(first_capture.pk, client_id=self.customer.pk)
        draft = self.draft_with(first)

        second_capture = self.expense(12000)
        second = link_expense_to_purchase(second_capture.pk, client_id=self.customer.pk)

        self.refund(first_capture, amount_cents=5000, business_cents=5000)
        self.refund(second_capture, amount_cents=2000, business_cents=2000)

        self.client.force_login(self.owner)
        url = reverse("invoice_draft_detail", args=[draft.pk])
        response = self.client.get(url, {"step": "expenses"})

        # Reserved on this draft: named as a review item, and finalization is refused.
        self.assertContains(response, "an expense on this draft can no longer be billed")
        # Still unbilled: named instead of being offered as a selectable box.
        self.assertContains(response, "Needs review before these expenses can be billed")
        self.assertContains(response, "recorded vendor refund")
        self.assertNotContains(response, f'name="purchase" value="{second.pk}"')

        with self.assertRaises(FinalizeServiceError):
            finalize_invoice(draft, timezone.localdate() + timedelta(days=30))
        draft.refresh_from_db()
        self.assertEqual(draft.status, INVOICE_STATUS_DRAFT)
        self.assertEqual(draft.purchase_allocations.count(), 1)
        self.assertEqual(InvoiceNumberReservation.objects.count(), 0)

    def test_the_expense_capture_stays_a_needs_review_item_after_a_refund(self):
        capture = self.expense()
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        self.refund(capture, amount_cents=5000, business_cents=5000)
        capture.refresh_from_db()
        # The capture keeps its linked purchase and its reviewed state: the blocker
        # stops billing, it does not undo anything the owner confirmed.
        self.assertEqual(capture.linked_purchase_id, purchase.pk)
        self.assertTrue(ExpenseReview.objects.filter(capture=capture).exists())
        self.assertEqual(ExpenseRefund.objects.filter(review__capture=capture).count(), 1)
        self.assertEqual(ExpenseCapture.objects.get(pk=capture.pk).review_status, "reviewed")
