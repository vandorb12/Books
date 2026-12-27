"""M5-006: the recorded refund, correction and blocked-billing facts are visible.

What this slice owns is visibility, not billing policy. The M5 billing guard
(``core.purchases.purchase_billing_blocker``) and the M5-004 refund and correction
services already record everything these pages show; this module proves that the
expense queue, one capture page, one client purchase page and the purchase list show
the same recorded answer, in plain language, wherever the owner is already looking.

Covered behavior, in the order the owner meets it:

* the expense queue names a recorded vendor refund, whether it touches client
  billing, and the linked purchase it currently blocks, with the reason;
* the capture page lists every recorded refund (with the current basis and the amount
  still unrefunded) and every appended correction, plus the billing answer;
* the client purchase page shows the same reason at the top and the whole linked
  expense history underneath it;
* the purchase list marks only the purchase its own records block, and leaves a clean
  or already-issued purchase looking like what it is;
* a purchase already standing on issued billing is shown as billed, never as blocked,
  and the refund that touches it is shown as a review item;
* reading every one of these pages posts nothing, corrects nothing, refunds nothing,
  reserves nothing, and leaves an issued invoice's frozen totals and rendered PDF bytes
  byte-identical.

Every record here is synthetic. No real amount, client or document is used.
"""

from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .expense_corrections import confirm_expense_correction, prepare_expense_correction
from .expense_refunds import confirm_expense_refund, prepare_expense_refund
from .expense_reimbursements import link_expense_to_purchase
from .expense_review import confirm_expense_review, prepare_expense_review
from .expense_visibility import (
    blocked_purchase_facts,
    blocked_unbilled_purchases,
    capture_expense_facts,
    purchase_expense_facts,
)
from .expenses import capture_expense, new_capture_token
from .finalize import finalize_invoice, get_pdf_bytes, mark_submitted
from .invoices import create_draft
from .ledger import ensure_chart
from .models import (
    INVOICE_STATUS_SUBMITTED,
    Business,
    Client,
    ExpenseCapture,
    ExpenseCorrection,
    ExpenseRefund,
    ExpenseReview,
    FinancialAccount,
    Invoice,
    InvoicePDF,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    PostingRecord,
    PurchaseAllocation,
    ReimbursablePurchase,
)
from .purchases import purchase_billing_blocker


class ExpenseBillingVisibilityTest(TestCase):
    """The recorded facts are shown where the owner is already looking."""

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

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        settings = self.settings(DATA_DIR=Path(directory.name))
        settings.enable()
        self.addCleanup(settings.disable)
        self.client.force_login(self.owner)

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

    def issued_with(self, purchase):
        draft = create_draft(self.customer)
        from .purchases import allocate_purchases_to_draft
        allocate_purchases_to_draft(draft, [purchase])
        return mark_submitted(
            finalize_invoice(draft, timezone.localdate() + timedelta(days=30)),
            reference="synthetic bill",
        )

    # --- the expense queue --------------------------------------------------

    def test_the_queue_names_the_refund_and_the_purchase_it_blocks(self):
        capture = self.expense()
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        self.refund(capture, amount_cents=5000, business_cents=5000)
        reason = purchase_billing_blocker(purchase)

        response = self.client.get(reverse("expense_capture_list"))
        self.assertEqual(response.context["billing_blocked_count"], 1)
        self.assertContains(response, "linked client purchase")
        self.assertContains(response, "cannot be billed yet")
        # The refund itself, on the row the owner already reads.
        self.assertContains(response, "$50.00")
        self.assertContains(response, "1 refund")
        # The blocked marker, the reason in full, and a way to open the purchase.
        self.assertContains(response, "billing blocked")
        self.assertContains(response, reason)
        self.assertContains(response, reverse("purchase_detail", args=[purchase.pk]))
        # The purchase is not hidden or removed from the queue.
        self.assertContains(response, reverse("expense_capture_detail", args=[capture.pk]))
        self.assertContains(response, "Blocked from billing")

    def test_the_queue_answer_is_the_same_answer_the_billing_guard_gives(self):
        blocked_capture = self.expense(20000)
        blocked = link_expense_to_purchase(blocked_capture.pk, client_id=self.customer.pk)
        self.refund(blocked_capture, amount_cents=3000, business_cents=3000)

        clean_capture = self.expense(12000)
        clean = link_expense_to_purchase(clean_capture.pk, client_id=self.customer.pk)

        rows = {row["capture"].pk: row for row in
                self.client.get(reverse("expense_capture_list")).context["rows"]}
        self.assertEqual(rows[blocked_capture.pk]["blocked_reason"],
                         purchase_billing_blocker(blocked))
        self.assertIsNone(rows[clean_capture.pk]["blocked_reason"])
        self.assertEqual(rows[blocked_capture.pk]["refund_count"], 1)
        self.assertEqual(rows[blocked_capture.pk]["refunded_cents"], 3000)
        self.assertEqual(rows[clean_capture.pk]["refund_count"], 0)

        # The same answer the invoice expense step uses, from the same records.
        self.assertEqual([b["purchase"].pk for b in blocked_unbilled_purchases()], [blocked.pk])
        self.assertEqual(blocked_purchase_facts([blocked, clean]),
                         {blocked.pk: purchase_billing_blocker(blocked)})

    def test_a_refund_touching_issued_billing_is_shown_as_a_review_item_not_a_block(self):
        capture = self.expense()
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        issued = self.issued_with(purchase)
        refund = self.refund(capture, amount_cents=5000, business_cents=5000)
        self.assertTrue(refund.billing_review_required)

        response = self.client.get(reverse("expense_capture_list"))
        self.assertEqual(response.context["billing_review_count"], 1)
        self.assertEqual(response.context["billing_blocked_count"], 0)
        self.assertContains(response, "reviewed expense")
        self.assertContains(response, "billing review")
        # Issued billing is never re-opened by a later refund, so nothing here is
        # labelled as blocked, and the purchase is named as already billed.
        self.assertNotContains(response, "billing blocked")
        self.assertNotContains(response, "Blocked from billing")
        self.assertContains(response, "billed on invoice #")

    # --- one capture page ---------------------------------------------------

    def test_the_capture_page_shows_every_recorded_refund_and_the_current_capacity(self):
        capture = self.expense()
        link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        self.refund(capture, amount_cents=5000, business_cents=5000)
        self.refund(capture, amount_cents=2000, business_cents=2000)

        response = self.client.get(reverse("expense_capture_detail", args=[capture.pk]))
        self.assertContains(response, "Vendor refunds")
        self.assertContains(response, "Vendor credited the returned item")
        self.assertContains(response, "Business credit card")
        # Both refunds, each with its own exact split.
        self.assertContains(response, "$50.00")
        self.assertContains(response, "$20.00")
        # The current basis and what is still unrefunded, from the same service the
        # refund page uses: 20000 recorded, 7000 refunded, 13000 left.
        self.assertContains(response, "$70.00")
        self.assertContains(response, "$130.00")
        # The linked purchase is blocked, and the page says why instead of leaving
        # the owner to discover it when a draft refuses to finalize.
        self.assertContains(response, "Blocked from client billing")
        self.assertContains(response, purchase_billing_blocker(
            ExpenseCapture.objects.get(pk=capture.pk).linked_purchase))

    def test_the_capture_page_shows_the_appended_correction_history(self):
        capture = self.expense()
        link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        correction = self.correct_to_mixed(capture, business_cents=14000, personal_cents=6000)

        response = self.client.get(reverse("expense_capture_detail", args=[capture.pk]))
        self.assertContains(response, "Correction history")
        self.assertContains(response, "The vendor invoice shows part of this was personal")
        self.assertContains(response, "$140.00")
        self.assertContains(response, "$60.00")
        self.assertContains(response, correction.effective_date.strftime("%Y-%m-%d"))
        # The immutable reviewed decision is still shown exactly as confirmed.
        self.assertContains(response, "Reviewed and recorded once")
        self.assertContains(response, "Blocked from client billing")
        self.assertContains(response, "6000 cents personal")

    # --- the client purchase page -------------------------------------------

    def test_the_purchase_page_names_the_reason_and_the_expense_behind_it(self):
        capture = self.expense()
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        self.refund(capture, amount_cents=5000, business_cents=5000)

        response = self.client.get(reverse("purchase_detail", args=[purchase.pk]))
        self.assertContains(response, "Blocked from client billing")
        self.assertContains(response, purchase_billing_blocker(purchase))
        self.assertContains(response, "Linked expense record")
        self.assertContains(response, f"Expense capture #{capture.pk}")
        self.assertContains(response, "Vendor refund received")
        self.assertContains(response, "Vendor credited the returned item")
        self.assertContains(response, "$50.00")
        self.assertContains(response, "not affected")

    def test_the_purchase_page_shows_the_correction_that_changed_the_split(self):
        capture = self.expense()
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        self.correct_to_mixed(capture, business_cents=14000, personal_cents=6000)

        response = self.client.get(reverse("purchase_detail", args=[purchase.pk]))
        self.assertContains(response, "Blocked from client billing")
        self.assertContains(response, "6000 cents personal")
        self.assertContains(response, "The vendor invoice shows part of this was personal")
        self.assertContains(response, "$140.00")
        self.assertContains(response, "$60.00")

    def test_a_reviewed_expense_with_no_refund_states_the_current_recorded_charge(self):
        # The "nothing refunded yet" answer is a real answer with real numbers: the
        # current recorded charge, its reviewed split and its funding. Blank figures
        # here would read like an expense with no recorded review.
        capture = self.expense(18000)
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)

        purchase_response = self.client.get(reverse("purchase_detail", args=[purchase.pk]))
        self.assertContains(purchase_response, "No vendor refunds recorded")
        self.assertContains(purchase_response, "$180.00")
        self.assertContains(purchase_response, "$0.00 personal")
        self.assertNotContains(purchase_response, "Blocked from client billing")

        capture_response = self.client.get(reverse("expense_capture_detail", args=[capture.pk]))
        self.assertContains(capture_response, "Vendor refunds")
        self.assertContains(capture_response, "No vendor refunds recorded against this expense yet")
        self.assertContains(capture_response, "business $180.00")
        self.assertContains(capture_response, "personal $0.00")
        self.assertContains(capture_response, "Business credit card")
        self.assertIsNone(purchase_billing_blocker(purchase))

    def test_a_purchase_with_an_unreviewed_capture_shows_no_refund_history(self):
        # A purchase carried over from before M5 keeps its accepted M2 billing
        # behaviour. Its backfilled capture has nothing confirmed, so the purchase
        # page says so instead of inventing a split, a refund or a block.
        purchase = ReimbursablePurchase.objects.create(
            client=self.customer, purchase_date=date(2026, 9, 4),
            description="Legacy synthetic monitor", amount_cents=15000,
        )
        capture, _created = capture_expense(
            new_capture_token(), date(2026, 9, 4), 15000,
            vendor="Synthetic supplier", business_purpose="Customer equipment",
        )
        capture.linked_purchase = purchase
        capture.save()

        response = self.client.get(reverse("purchase_detail", args=[purchase.pk]))
        self.assertContains(response, f"Expense capture #{capture.pk}")
        self.assertContains(response, "no confirmed review yet")
        self.assertNotContains(response, "Blocked from client billing")
        self.assertIsNone(purchase_billing_blocker(purchase))
        self.assertEqual(capture_expense_facts(
            ExpenseCapture.objects.get(pk=capture.pk))["refund_state"], None)

    def test_an_issued_purchase_is_shown_as_billed_never_as_blocked(self):
        capture = self.expense()
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        issued = self.issued_with(purchase)
        pdf_before, name_before, _kind = get_pdf_bytes(issued)
        versions_before = InvoicePDF.objects.filter(invoice=issued).count()
        self.refund(capture, amount_cents=5000, business_cents=5000)

        response = self.client.get(reverse("purchase_detail", args=[purchase.pk]))
        self.assertContains(response, "covered by invoice #")
        self.assertContains(response, "Issued billing is never re-opened")
        self.assertContains(response, "needs review")  # on the refund's own row
        self.assertNotContains(response, "Blocked from client billing")

        capture_response = self.client.get(reverse("expense_capture_detail", args=[capture.pk]))
        self.assertContains(capture_response, "Already billed to the client")
        self.assertNotContains(capture_response, "Blocked from client billing")

        # And the issued invoice still says exactly what it said before.
        issued.refresh_from_db()
        self.assertEqual(issued.status, INVOICE_STATUS_SUBMITTED)
        self.assertEqual(issued.frozen_reimbursements_cents, 20000)
        self.assertEqual(issued.frozen_total_cents, 20000)
        self.assertEqual(get_pdf_bytes(issued)[0], pdf_before)
        self.assertEqual(get_pdf_bytes(issued)[1], name_before)
        self.assertEqual(InvoicePDF.objects.filter(invoice=issued).count(), 1)

    # --- the purchase list --------------------------------------------------

    def test_the_purchase_list_marks_only_the_purchase_its_own_records_block(self):
        blocked_capture = self.expense(20000)
        blocked = link_expense_to_purchase(blocked_capture.pk, client_id=self.customer.pk)
        self.refund(blocked_capture, amount_cents=3000, business_cents=3000)

        clean_capture = self.expense(12000)
        clean = link_expense_to_purchase(clean_capture.pk, client_id=self.customer.pk)

        legacy = ReimbursablePurchase.objects.create(
            client=self.customer, purchase_date=date(2026, 9, 4),
            description="Legacy synthetic monitor", amount_cents=15000,
        )

        response = self.client.get(reverse("purchase_list"))
        self.assertEqual(response.context["blocked_count"], 1)
        self.assertContains(response, "captured purchase")
        self.assertContains(response, "cannot be billed yet")
        self.assertEqual(response.content.count(b"billing blocked"), 1)
        for purchase in (blocked, clean, legacy):
            self.assertContains(response, reverse("purchase_detail", args=[purchase.pk]))

        # The list answer is the guard answer, re-read from the same records.
        self.assertEqual(blocked_purchase_facts([blocked, clean, legacy]),
                         {blocked.pk: purchase_billing_blocker(blocked)})

    # --- reading changes nothing --------------------------------------------

    def _snapshot(self):
        def rows(model, fields):
            return list(model.objects.order_by("pk").values(*fields))

        return {
            "postings": rows(PostingRecord, (
                "id", "event_key", "revision", "status", "fact_snapshot", "entry_id",
                "evidence_refs")),
            "entries": rows(JournalEntry, (
                "id", "entry_type", "status", "economic_date", "currency", "event_key",
                "source_refs", "reverses_id", "replaces_id", "sealed_at")),
            "lines": rows(JournalLine, (
                "id", "entry_id", "account_id", "direction", "amount_cents", "currency",
                "memo")),
            "captures": rows(ExpenseCapture, (
                "id", "capture_date", "amount_cents", "review_status", "linked_purchase_id")),
            "reviews": rows(ExpenseReview, (
                "id", "capture_id", "classification", "business_cents", "personal_cents",
                "posting_record_id")),
            "refunds": rows(ExpenseRefund, (
                "id", "review_id", "amount_cents", "business_cents", "personal_cents",
                "billing_review_required", "posting_record_id")),
            "corrections": rows(ExpenseCorrection, (
                "id", "review_id", "classification", "business_cents", "personal_cents",
                "target_posting_id", "posting_record_id")),
            "purchases": rows(ReimbursablePurchase, (
                "id", "purchase_date", "description", "amount_cents")),
            "allocations": rows(PurchaseAllocation, (
                "id", "invoice_id", "purchase_id", "amount_cents_snapshot")),
            "invoices": rows(Invoice, (
                "id", "status", "number", "frozen_reimbursements_cents", "frozen_total_cents",
                "document_snapshot")),
            "pdfs": rows(InvoicePDF, ("id", "invoice_id", "version")),
        }

    def test_reading_every_page_posts_corrects_and_adjusts_nothing(self):
        blocked_capture = self.expense(20000)
        blocked = link_expense_to_purchase(blocked_capture.pk, client_id=self.customer.pk)

        billed_capture = self.expense(12000)
        billed = link_expense_to_purchase(billed_capture.pk, client_id=self.customer.pk)
        issued = self.issued_with(billed)

        draft = create_draft(self.customer)
        self.refund(blocked_capture, amount_cents=5000, business_cents=5000)

        before = self._snapshot()
        pdf_before, name_before, _kind = get_pdf_bytes(issued)
        entries_before = JournalEntry.objects.count()

        for url in (
            reverse("expense_capture_list"),
            reverse("purchase_list"),
            reverse("expense_capture_detail", args=[blocked_capture.pk]),
            reverse("expense_capture_detail", args=[billed_capture.pk]),
            reverse("purchase_detail", args=[blocked.pk]),
            reverse("purchase_detail", args=[billed.pk]),
            reverse("invoice_draft_detail", args=[draft.pk]),
            reverse("invoice_detail", args=[issued.pk]),
        ):
            self.assertEqual(self.client.get(url).status_code, 200)

        self.assertEqual(self._snapshot(), before)
        self.assertEqual(JournalEntry.objects.count(), entries_before)
        self.assertEqual(InvoicePDF.objects.filter(invoice=issued).count(), 1)
        self.assertEqual(get_pdf_bytes(issued)[0], pdf_before)
        self.assertEqual(get_pdf_bytes(issued)[1], name_before)

        # The derived answers are stable across repeat reads: they are re-derived
        # from the records, never cached from an earlier page view.
        first = capture_expense_facts(ExpenseCapture.objects.get(pk=blocked_capture.pk))
        second = purchase_expense_facts(ReimbursablePurchase.objects.get(pk=blocked.pk))
        self.assertEqual(first["billing_blocker"], second["billing_blocker"])
        self.assertEqual(first["billing_blocker"], purchase_billing_blocker(blocked))
