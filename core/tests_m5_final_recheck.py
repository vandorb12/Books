"""M5 final recheck: the defects found on the final pass, each proven end to end.

The findings were:

1. **The Needs Review count missed reviewed captures with an open decision.**
   ``core.expenses.get_needs_review_captures`` only looked at
   ``review_status == "needs_review"``, so a capture whose review was confirmed
   and then had a vendor refund recorded against already-issued client billing,
   or whose linked client purchase the billing guard currently refuses, vanished
   from the count while the queue still showed the row. Home's count and the
   queue's own Needs Review badge are now the same membership test, applied to
   the same recorded rows, with each capture listed once.

2. **Reimbursement chose from the superseded original review.** Linking a
   capture to a client purchase read ``review.classification`` and
   ``review.business_cents`` directly, so an expense whose mixed review was
   later corrected to wholly business could not be recharged, and an expense
   whose wholly business review was later corrected to mixed could be recharged
   for the full amount the books no longer call business. The service and the
   reimbursement page now both the reimbursement page and the expense capture page decide through
   ``core.purchases.review_billing_blocker`` on the current recorded basis, and the capture page words the refusal with the
    same ``review_billing_blocker_reason`` the reimbursement page uses. The capture page
    also shows the journal posting its current basis stands on, so a correction to or
    from the explicit no-post decision is described as the books now record it.

3. **The correction category guard counted personal refund cents.** A recorded
   refund credits the expense category through its *business* part; the personal
   part settles against the owner draw or contribution side and never touches an
   expense category. A wholly personal refund therefore pins nothing, and a
   reclassification that keeps the recorded split previews as it should. A
   business refund still blocks the category change.

4. **The expense page decided the billing link from the original review row.** A
   capture corrected to wholly business showed no link, one corrected to mixed still
   showed one, and a correction to or from the explicit no-post decision described the
   superseded posting as if it still stood. The page now answers on the current basis,
   and the last class here pins the two facts `M5_M6_HANDOFF.md` states to M6: an
   effective date travels with a supported correction, and refused on its own.

Every fixture here is synthetic and every assertion goes through the real
services and the real authenticated routes: no mocked acceptance path. The
journal is checked by net movement, so "posted once, corrected auditably" is
tested as an accounting invariant rather than as a UI path.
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
from .expense_refunds import confirm_expense_refund, prepare_expense_refund
from .expense_reimbursements import ExpenseReimbursementError, link_expense_to_purchase
from .expense_review import confirm_expense_review, prepare_expense_review
from .expenses import capture_expense, get_needs_review_captures, new_capture_token
from .finalize import finalize_invoice, mark_submitted
from .invoices import create_draft
from .ledger import ensure_chart
from .models import (
    JOURNAL_DIRECTION_CREDIT,
    JOURNAL_DIRECTION_DEBIT,
    JOURNAL_ENTRY_CORRECTION,
    JOURNAL_ENTRY_REVERSAL,
    Business,
    Client,
    ExpenseCapture,
    ExpenseCorrection,
    ExpenseRefund,
    ExpenseReview,
    FinancialAccount,
    JournalEntry,
    LedgerAccount,
    PostingRecord,
    ReimbursablePurchase,
)
from .purchases import allocate_purchases_to_draft, purchase_billing_blocker


class SyntheticWorldTest(TestCase):
    """Shared synthetic fixtures for all three recheck findings."""

    @classmethod
    def setUpTestData(cls):
        Business.objects.create(name="Synthetic IT")
        cls.owner = get_user_model().objects.create_user(
            username="synthetic-owner", password="synthetic-pw-1"
        )
        cls.customer = Client.objects.create(name="Synthetic customer")
        cls.card = FinancialAccount.objects.create(
            name="Business credit card", account_type="credit_card", ownership="business"
        )
        cls.personal_card = FinancialAccount.objects.create(
            name="Owner personal card", account_type="credit_card", ownership="personal"
        )
        ensure_chart()
        cls.category = LedgerAccount.objects.get(code="5000")
        cls.other_category = LedgerAccount.objects.get(code="5100")
        cls.card_code = f"FA-{cls.card.pk}"
        cls.personal_card_code = f"FA-{cls.personal_card.pk}"

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        settings = self.settings(DATA_DIR=Path(directory.name))
        settings.enable()
        self.addCleanup(settings.disable)
        self.client.force_login(self.owner)

    # --- synthetic fixtures ------------------------------------------------

    def expense(self, amount_cents=20000, *, business_cents=None, personal_cents=0,
                classification=None, funding=None, ledger="default"):
        """A capture with a confirmed review, in the requested split and funding.

        ``funding`` is the account the money actually came from (the business card by
        default), and ``ledger`` is the expense category — pass ``None`` for a wholly
        personal charge, which is the accepted no-category case.
        """
        business_cents = amount_cents - personal_cents if business_cents is None else business_cents
        personal_cents = amount_cents - business_cents
        classification = classification or ("mixed" if personal_cents else "business")
        capture, _created = capture_expense(
            new_capture_token(), date(2026, 10, 12), amount_cents,
            vendor="Synthetic supplier", business_purpose="Customer equipment",
        )
        facts = {
            "classification": classification,
            "funding_account_id": (funding or self.card).pk,
            "expense_ledger_id": (self.category.pk if ledger == "default"
                                   else (ledger.pk if ledger else None)),
            "business_cents": business_cents, "personal_cents": personal_cents,
        }
        plan = prepare_expense_review(capture.pk, **facts)
        confirm_expense_review(
            capture.pk, **facts, actor="synthetic owner", expected_digest=plan.digest
        )
        return capture

    def unreviewed(self, amount_cents=1500):
        """A quick capture with no confirmed review yet."""
        capture, _created = capture_expense(
            new_capture_token(), date(2026, 10, 20), amount_cents,
            vendor="Synthetic corner shop", business_purpose="Client site supplies",
        )
        return capture

    def correct(self, capture, *, classification, business_cents, personal_cents,
                ledger="default", funding=None, effective_date=date(2026, 11, 2),
                reason="The vendor invoice shows a different split"):
        """Preview and confirm one auditable correction of the recorded decision."""
        facts = {
            "classification": classification,
            "funding_account_id": (funding or self.card).pk,
            "expense_ledger_id": (self.category.pk if ledger == "default"
                                   else (ledger.pk if ledger else None)),
            "business_cents": business_cents, "personal_cents": personal_cents,
            "effective_date": effective_date, "reason": reason,
        }
        request_id = uuid4()
        plan = prepare_expense_correction(capture.pk, request_id=request_id, **facts)
        return confirm_expense_correction(
            capture.pk, request_id=request_id, actor="synthetic owner",
            expected_digest=plan.digest, **facts,
        )

    def refund(self, capture, *, amount_cents, business_cents, personal_cents=0,
               received_on=date(2026, 10, 14), reason="Vendor credited the returned item"):
        facts = {
            "request_id": uuid4(), "destination_account_id": self.card.pk,
            "received_on": received_on, "amount_cents": amount_cents,
            "business_cents": business_cents, "personal_cents": personal_cents,
            "reason": reason,
        }
        plan = prepare_expense_refund(capture.pk, **facts)
        return confirm_expense_refund(
            capture.pk, **facts, actor="synthetic owner", expected_digest=plan.digest
        )

    def issued_with(self, purchase):
        draft = create_draft(self.customer)
        allocate_purchases_to_draft(draft, [purchase])
        return mark_submitted(
            finalize_invoice(draft, timezone.localdate() + timedelta(days=30)),
            reference="synthetic bill",
        )

    def queue_ids(self):
        return [capture.pk for capture in get_needs_review_captures()]

    def queue_page(self):
        return self.client.get(reverse("expense_capture_list"))

    def rows(self, response):
        return {row["capture"].pk: row for row in response.context["rows"]}

    def journal_lines(self):
        """Every posted journal line in the run, as a multiset of exact cents."""
        return sorted(
            JournalEntry.objects.all().values_list(
                "lines__account__code", "lines__direction", "lines__amount_cents"
            )
        )

    def net_movement(self):
        """Net cents per ledger code across every posted entry (debits positive)."""
        totals = {}
        for row in JournalEntry.objects.all().values(
            "lines__account__code", "lines__direction", "lines__amount_cents"
        ):
            signed = (row["lines__amount_cents"]
                      if row["lines__direction"] == JOURNAL_DIRECTION_DEBIT
                      else -row["lines__amount_cents"])
            totals[row["lines__account__code"]] = totals.get(row["lines__account__code"], 0) + signed
        return {code: cents for code, cents in totals.items() if cents}


# --- Finding 1: the Needs Review count ---------------------------------------


class NeedsReviewQueueMembershipTest(SyntheticWorldTest):
    """The queue holds every open decision, once, and every count agrees."""

    def test_a_reviewed_capture_behind_a_blocked_purchase_is_still_a_needs_review_item(self):
        capture = self.expense()
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        self.refund(capture, amount_cents=5000, business_cents=5000)

        # The billing guard refuses this purchase, so the confirmed review has an
        # open decision sitting behind it, and the queue says so.
        self.assertIsNotNone(purchase_billing_blocker(purchase))
        self.assertIn(capture.pk, self.queue_ids())

        response = self.queue_page()
        row = self.rows(response)[capture.pk]
        self.assertTrue(row["review_item"], "the queue row is not marked as an open case")
        self.assertEqual(response.context["needs_review_count"], len(self.queue_ids()))
        self.assertEqual(response.context["needs_review_count"], 1)
        # The badge the owner reads is that same count, not a separate tally.
        self.assertIn("Needs Review <span class=\"badge\">1</span>", response.content.decode())
        # The row keeps saying it is reviewed, and names the open decision.
        self.assertIn("something recorded after the review left an open decision",
                     response.content.decode())

    def test_a_reviewed_capture_with_a_billing_review_refund_is_a_needs_review_item(self):
        capture = self.expense()
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        issued = self.issued_with(purchase)
        refund = self.refund(capture, amount_cents=5000, business_cents=5000)
        self.assertTrue(refund.billing_review_required)

        # Both open-case tests match this capture at once: the refund is marked for
        # billing review, and the linked purchase's own records no longer stand as
        # wholly business. It is listed once either way.
        queue = get_needs_review_captures()
        self.assertIn(capture.pk, [c.pk for c in queue])
        self.assertEqual(len(queue), len({c.pk for c in queue}), "the queue listed a capture twice")

        response = self.queue_page()
        self.assertEqual(response.context["needs_review_count"], len(queue))
        self.assertEqual(response.context["needs_review_count"], 1)
        self.assertTrue(self.rows(response)[capture.pk]["review_item"])

        # Issued billing is never re-opened by a later refund: the row is an open
        # review item, and it is not labelled as blocked.
        self.assertNotIn("billing blocked", response.content.decode())
        self.assertNotIn("Blocked from billing", response.content.decode())
        self.assertIn("billed on invoice #", response.content.decode())
        issued.refresh_from_db()
        self.assertEqual(issued.frozen_total_cents, 20000)

    def test_home_count_and_the_queue_badge_are_the_same_answer(self):
        unreviewed = self.unreviewed()
        blocked_capture = self.expense(12000)
        blocked = link_expense_to_purchase(blocked_capture.pk, client_id=self.customer.pk)
        self.refund(blocked_capture, amount_cents=3000, business_cents=3000)
        clean_capture = self.expense(9000)
        link_expense_to_purchase(clean_capture.pk, client_id=self.customer.pk)

        queue = self.queue_ids()
        self.assertEqual(sorted(queue), sorted([unreviewed.pk, blocked_capture.pk]),
                         "the queue is not exactly the unreviewed capture plus the blocked one")

        response = self.queue_page()
        badge = response.context["needs_review_count"]
        self.assertEqual(badge, 2)
        self.assertIn("Needs Review <span class=\"badge\">2</span>", response.content.decode())
        rows = self.rows(response)
        self.assertTrue(rows[unreviewed.pk]["review_item"])
        self.assertTrue(rows[blocked_capture.pk]["review_item"])
        self.assertFalse(rows[clean_capture.pk]["review_item"])

        home = self.client.get(reverse("home"))
        self.assertEqual(home.context["expense_needs_review_count"], badge)
        self.assertIn("2 in Needs Review", home.content.decode())

    def test_a_capture_with_no_open_decision_is_not_brought_back_into_the_queue(self):
        reviewed = self.expense()
        self.correct(reviewed, classification="mixed", business_cents=12000, personal_cents=8000,
                     reason="The vendor invoice shows part of this was personal")

        # A mixed split on an unlinked capture is the owner's recorded decision:
        # nothing here is undecided, so it is not a Needs Review item.
        self.assertNotIn(reviewed.pk, self.queue_ids())
        response = self.queue_page()
        self.assertEqual(response.context["needs_review_count"], 0)
        self.assertIn("Nothing in Needs Review right now.", response.content.decode())
        self.assertFalse(self.rows(response)[reviewed.pk]["review_item"])
        self.assertEqual(self.client.get(reverse("home")).context["expense_needs_review_count"], 0)

    def test_an_unreviewed_capture_stays_a_needs_review_item_and_cannot_be_reimbursed(self):
        # Migration 0044-style backfill: a capture with no confirmed review keeps
        # its accepted M2 billing behaviour and stays visible as an open case.
        capture = self.unreviewed(12500)
        with self.assertRaisesRegex(ExpenseReimbursementError,
                                    "Confirm the expense review before reimbursing"):
            link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        self.assertEqual(ReimbursablePurchase.objects.count(), 0)
        self.assertIn(capture.pk, self.queue_ids())
        self.assertEqual(self.queue_page().context["needs_review_count"], 1)


# --- Finding 2: reimbursement chooses on the current basis -------------------


class ReimbursementCurrentBasisTest(SyntheticWorldTest):
    """Linking, the reimbursement page, and the billing guard all read the same basis."""

    def test_a_mixed_review_corrected_to_wholly_business_can_be_reimbursed(self):
        capture = self.expense(20000, business_cents=12000, personal_cents=8000)
        review = ExpenseReview.objects.get(capture=capture)
        original_entry = review.posting_record.entry

        recorded = self.correct(
            capture, classification="business", business_cents=20000, personal_cents=0,
            reason="The vendor later confirmed the whole charge was for client equipment",
        )

        # The reviewed decision row is untouched; the correction is a new row on the
        # same economic event, and the net journal movement is exactly the corrected
        # wholly business charge.
        review.refresh_from_db()
        self.assertEqual((review.business_cents, review.personal_cents), (12000, 8000))
        self.assertEqual(ExpenseCorrection.objects.count(), 1)
        self.assertEqual(recorded.posting_record.event_key, review.posting_record.event_key)
        self.assertEqual(recorded.posting_record.revision, 3)
        self.assertEqual(
            list(PostingRecord.objects.filter(event_key=review.posting_record.event_key)
                 .order_by("revision").values_list("revision", "entry__entry_type")),
            [(1, "normal"), (2, JOURNAL_ENTRY_REVERSAL), (3, JOURNAL_ENTRY_CORRECTION)],
        )
        self.assertEqual(self.net_movement(), {"5000": 20000, self.card_code: -20000})
        self.assertEqual(original_entry.entry_type, "normal")

        # The corrected basis now supports a recharge, and linking posts nothing:
        # the purchase is a source record, not a second posting of the expense.
        posted_after_correction = self.journal_lines()
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        self.assertEqual(purchase.amount_cents, 20000)
        self.assertEqual(ReimbursablePurchase.objects.count(), 1)
        self.assertEqual(self.journal_lines(), posted_after_correction,
                         "linking an expense to a client purchase posted something")
        self.assertIsNone(purchase_billing_blocker(purchase))

        # Replay of the same link changes nothing at all.
        again = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        self.assertEqual(again.pk, purchase.pk)
        self.assertEqual(ReimbursablePurchase.objects.count(), 1)
        self.assertEqual(JournalEntry.objects.count(), 3)
        self.assertEqual(self.net_movement(), {"5000": 20000, self.card_code: -20000})

    def test_the_reimbursement_page_offers_the_form_after_that_correction(self):
        capture = self.expense(20000, business_cents=12000, personal_cents=8000)
        url = reverse("expense_reimbursement", args=[capture.pk])

        before = self.client.get(url)
        self.assertContains(before, "This expense now records 20000 cents through the confirmed review")
        self.assertNotContains(before, 'name="link_expense"')

        self.correct(
            capture, classification="business", business_cents=20000, personal_cents=0,
            reason="The vendor later confirmed the whole charge was for client equipment",
        )
        after = self.client.get(url)
        self.assertContains(after, 'name="link_expense"')
        self.assertNotContains(after, "Only a wholly business amount")

        # The owner confirms the recharge through the real route, and it lands on the
        # purchase page with the full amount.
        response = self.client.post(url, {"link_expense": "1", "client": self.customer.pk,
                                          "engagement": ""}, follow=True)
        purchase = ExpenseCapture.objects.get(pk=capture.pk).linked_purchase
        self.assertEqual(response.resolver_match.url_name, "purchase_detail")
        self.assertContains(response, "Synthetic supplier")
        self.assertEqual(purchase.amount_cents, 20000)
        self.assertEqual(ReimbursablePurchase.objects.count(), 1)

    def test_an_expense_corrected_away_from_wholly_business_is_no_longer_reimbursable(self):
        capture = self.expense(20000)
        self.correct(capture, classification="mixed", business_cents=14000, personal_cents=6000,
                     reason="The vendor invoice shows 70/30, not 100/0")

        # The books now say 14000 business. Recharging the full 20000 to a client
        # would bill 6000 the owner recorded as personal, so nothing is created.
        with self.assertRaises(ExpenseReimbursementError) as caught:
            link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        message = str(caught.exception)
        self.assertIn("14000 cents business and 6000 cents personal", message)
        self.assertIn("correction", message)
        self.assertIn("Only a wholly business", message)
        self.assertEqual(ReimbursablePurchase.objects.count(), 0)
        self.assertFalse(ExpenseCapture.objects.get(pk=capture.pk).linked_purchase_id)

        # The page says the same thing before the owner submits: the recharge amount
        # is undecided, so no form is offered and no purchase is created.
        page = self.client.get(reverse("expense_reimbursement", args=[capture.pk]))
        self.assertContains(page, "14000 cents business and 6000 cents personal")
        self.assertNotContains(page, 'name="link_expense"')

    def test_recorded_vendor_refunds_still_block_reimbursing_a_corrected_expense(self):
        capture = self.expense(20000, business_cents=12000, personal_cents=8000)
        self.correct(capture, classification="business", business_cents=20000, personal_cents=0,
                     reason="The vendor later confirmed the whole charge was for client equipment")
        self.refund(capture, amount_cents=4000, business_cents=4000, received_on=date(2026, 11, 5))

        with self.assertRaises(ExpenseReimbursementError) as caught:
            link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        self.assertIn("1 recorded vendor refund(s) totalling 4000 cents", str(caught.exception))
        self.assertIn("Review the refunds first", str(caught.exception))
        self.assertEqual(ReimbursablePurchase.objects.count(), 0)

        page = self.client.get(reverse("expense_reimbursement", args=[capture.pk]))
        self.assertContains(page, "1 recorded vendor refund(s) totalling 4000 cents")
        self.assertNotContains(page, 'name="link_expense"')

    def test_an_uncorrected_wholly_business_expense_is_still_reimbursable(self):
        capture = self.expense(15000)
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        self.assertEqual(purchase.amount_cents, 15000)
        self.assertIsNone(purchase_billing_blocker(purchase))
        self.assertNotIn(capture.pk, self.queue_ids())
        self.assertEqual(self.net_movement(), {"5000": 15000, self.card_code: -15000})


# --- Finding 2b: the capture page offers the link on the same current basis ---


class CapturePageBillingLinkTest(SyntheticWorldTest):
    """The expense page offers "Add to client billing" exactly when the books allow it.

    The page once read the reviewed decision row, which a later correction supersedes.
    Each test here walks the real authenticated route in both directions: the link the
    owner is shown, the page it leads to, and what the books actually record when the
    owner follows it.
    """

    def capture_page(self, capture):
        return self.client.get(reverse("expense_capture_detail", args=[capture.pk]))

    def link_url(self, capture):
        return reverse("expense_reimbursement", args=[capture.pk])

    def test_a_corrected_wholly_business_expense_shows_a_link_the_owner_can_follow(self):
        capture = self.expense(20000, business_cents=12000, personal_cents=8000)

        before = self.capture_page(capture)
        self.assertNotContains(before, "Add to client billing")
        self.assertContains(before, "No client billing link: This expense now records "
                                    "20000 cents through the confirmed review as 12000 "
                                    "cents business and 8000 cents personal")

        self.correct(
            capture, classification="business", business_cents=20000, personal_cents=0,
            reason="The vendor later confirmed the whole charge was for client equipment",
        )
        capture.refresh_from_db()
        after = self.capture_page(capture)

        # The link is offered because the current basis says the whole charge is business,
        # and the page names the corrected figures the link is offered on.
        self.assertContains(after, "Add to client billing")
        self.assertContains(after, f'href="{self.link_url(capture)}"')
        self.assertContains(after, "Corrected use the books now hold")
        self.assertNotContains(after, "No client billing link")

        # Following it reaches the real reimbursement page and offers the real form.
        target = self.client.get(self.link_url(capture))
        self.assertEqual(target.status_code, 200)
        self.assertContains(target, 'name="link_expense"')

        journal_before = self.journal_lines()
        response = self.client.post(self.link_url(capture),
                                    {"link_expense": "1", "client": self.customer.pk,
                                     "engagement": ""}, follow=True)
        self.assertEqual(response.resolver_match.url_name, "purchase_detail")
        purchase = ExpenseCapture.objects.get(pk=capture.pk).linked_purchase
        self.assertEqual(purchase.amount_cents, 20000)
        self.assertIsNone(purchase_billing_blocker(purchase))
        self.assertEqual(self.journal_lines(), journal_before,
                         "following the capture page's link posted the expense twice")

    def test_a_corrected_mixed_expense_hides_the_link_and_refuses_the_recharge(self):
        capture = self.expense(20000)
        self.assertContains(self.capture_page(capture), "Add to client billing")

        self.correct(capture, classification="mixed", business_cents=14000, personal_cents=6000,
                     reason="The vendor invoice shows 70/30, not 100/0")
        capture.refresh_from_db()
        page = self.capture_page(capture)

        # The reviewed row still says wholly business; the page must not offer a link the
        # books would refuse, so the link is gone and the recorded split is named instead.
        self.assertNotContains(page, "Add to client billing")
        self.assertNotContains(page, f'href="{self.link_url(capture)}"')
        self.assertContains(page, "No client billing link: This expense now records "
                                  "20000 cents through correction")
        self.assertContains(page, "14000 cents business and 6000 cents personal")
        self.assertContains(page, "Corrected use the books now hold")

        # The route itself is still refused, so a bookmarked or stale link cannot bill
        # 6000 the owner recorded as personal.
        response = self.client.post(self.link_url(capture),
                                    {"link_expense": "1", "client": self.customer.pk,
                                     "engagement": ""})
        self.assertContains(response, "14000 cents business and 6000 cents personal",
                            status_code=200)
        self.assertContains(response, "wholly business", status_code=200)
        capture.refresh_from_db()
        self.assertIsNone(capture.linked_purchase_id)
        self.assertEqual(ReimbursablePurchase.objects.count(), 0)

    def test_an_expense_corrected_from_no_post_to_business_shows_the_link_and_the_entry(self):
        capture = self.expense(10000, business_cents=0, personal_cents=10000,
                               classification="personal", funding=self.personal_card,
                               ledger=None)
        review = ExpenseReview.objects.get(capture=capture)
        self.assertIsNone(review.posting_record.entry_id)
        self.assertEqual(JournalEntry.objects.count(), 0)

        before = self.capture_page(capture)
        self.assertNotContains(before, "Add to client billing")
        self.assertContains(before, "the explicit no-post decision")

        recorded = self.correct(
            capture, classification="business", business_cents=10000, personal_cents=0,
            funding=self.personal_card, ledger=self.category,
            reason="The charge was for client equipment after all",
        )
        capture.refresh_from_db()
        after = self.capture_page(capture)

        # The original review's no-post row is superseded: the page now shows the journal
        # entry the corrected basis actually posted, and offers the recharge it supports.
        recorded.refresh_from_db()
        self.assertIsNotNone(recorded.posting_record.entry_id)
        self.assertContains(after, "Add to client billing")
        self.assertContains(after, f'href="{self.link_url(capture)}"')
        self.assertContains(after, "Open the journal entry the books currently hold")
        self.assertNotContains(after, "the explicit no-post decision")
        self.assertEqual(self.net_movement(), {"5000": 10000, "3100": -10000})
        self.assertNotIn(capture.pk, self.queue_ids())

    def test_an_expense_corrected_from_business_to_no_post_loses_the_link_and_the_entry(self):
        capture = self.expense(10000, classification="business", funding=self.personal_card)
        self.assertContains(self.capture_page(capture), "Add to client billing")

        recorded = self.correct(
            capture, classification="personal", business_cents=0, personal_cents=10000,
            funding=self.personal_card, ledger=None,
            reason="The vendor invoice shows this was the owner's own purchase",
        )
        capture.refresh_from_db()
        page = self.capture_page(capture)

        # Personal use of personal funds leaves no business journal lines, so there is
        # nothing to recharge: no link, and the entry the superseded review posted is not
        # offered as if it still stood.
        recorded.refresh_from_db()
        self.assertIsNone(recorded.posting_record.entry_id)
        self.assertEqual(self.net_movement(), {})
        self.assertNotContains(page, "Add to client billing")
        self.assertNotContains(page, f'href="{self.link_url(capture)}"')
        self.assertNotContains(page, "Open the journal entry the books currently hold")
        self.assertContains(page, "the explicit no-post decision")
        self.assertContains(page, "No client billing link: This expense now records "
                                  "10000 cents through correction")
        self.assertContains(page, "0 cents business and 10000 cents personal")
        self.assertEqual(ReimbursablePurchase.objects.count(), 0)

    def test_an_unlinked_reviewed_expense_with_no_open_decision_offers_the_link_once(self):
        capture = self.expense(15000)
        page = self.capture_page(capture)
        self.assertContains(page, "Add to client billing")
        self.assertNotContains(page, "No client billing link")
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        page = self.capture_page(ExpenseCapture.objects.get(pk=capture.pk))

        # Once the capture stands for a client purchase, that purchase's own billing rows
        # answer the question; the page does not offer a second recharge for the same expense.
        self.assertNotContains(page, "Add to client billing")
        self.assertNotContains(page, "No client billing link")
        self.assertContains(page, "linked client purchase")
        self.assertContains(page, reverse("purchase_detail", args=[purchase.pk]))


# --- Finding 2c: what an effective date can and cannot do on its own ---------


class CorrectionEffectiveDateScopeTest(SyntheticWorldTest):
    """An effective date travels with a real correction; alone it is refused."""

    def test_an_effective_date_on_its_own_is_refused_as_nothing_to_correct(self):
        capture = self.expense(10000)
        facts = {
            "classification": "business", "funding_account_id": self.card.pk,
            "expense_ledger_id": self.category.pk, "business_cents": 10000,
            "personal_cents": 0, "effective_date": date(2026, 11, 2),
            "reason": "Only the date is being moved",
        }
        with self.assertRaisesRegex(ExpenseCorrectionError, "Nothing to correct"):
            prepare_expense_correction(capture.pk, request_id=uuid4(), **facts)

        # Refused before any write: the comparison the service makes covers the
        # classification, exact split, funding account and category, not the date.
        self.assertFalse(ExpenseCorrection.objects.exists())
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(PostingRecord.objects.count(), 1)

    def test_an_effective_date_accompanying_a_supported_split_change_is_recorded(self):
        capture = self.expense(10000)
        recorded = self.correct(capture, classification="mixed", business_cents=6000,
                                personal_cents=4000, effective_date=date(2026, 11, 2),
                                reason="The vendor invoice shows 60/40, not 100/0")

        # The date the owner supplied is the period the corrected decision takes
        # effect in: it travels with the change it belongs to.
        recorded.refresh_from_db()
        self.assertEqual(recorded.effective_date, date(2026, 11, 2))
        moved = JournalEntry.objects.filter(
            entry_type__in=[JOURNAL_ENTRY_REVERSAL, JOURNAL_ENTRY_CORRECTION])
        self.assertEqual(moved.count(), 2)
        self.assertEqual({entry.economic_date for entry in moved}, {date(2026, 11, 2)})
        self.assertEqual(self.net_movement(),
                         {"5000": 6000, "3200": 4000, self.card_code: -10000})
        self.assertEqual(
            list(PostingRecord.objects.order_by("revision")
                 .values_list("revision", "entry__entry_type")),
            [(1, "normal"), (2, JOURNAL_ENTRY_REVERSAL), (3, JOURNAL_ENTRY_CORRECTION)],
        )


# --- Finding 3: the correction category guard --------------------------------


class CorrectionCategoryRefundGuardTest(SyntheticWorldTest):
    """Only business refund cents credit an expense category, so only those pin it."""

    def test_a_wholly_personal_refund_does_not_pin_the_category(self):
        capture = self.expense(20000, business_cents=14000, personal_cents=6000)
        review = ExpenseReview.objects.get(capture=capture)
        refund = self.refund(capture, amount_cents=2000, business_cents=0, personal_cents=2000,
                             reason="The vendor refunded the personal item only")

        # The refund's own lines name the owner draw and the card, never an expense
        # category: nothing was credited against 5000, so 5000 is not pinned.
        refund_lines = set(refund.posting_record.entry.lines.values_list(
            "account__code", "direction", "amount_cents"))
        self.assertEqual(refund_lines, {("3200", "credit", 2000), (self.card_code, "debit", 2000)})
        self.assertNotIn("5000", {code for code, _, _ in refund_lines})

        plan = prepare_expense_correction(
            capture.pk, request_id=uuid4(), **{
                "classification": "mixed", "funding_account_id": self.card.pk,
                "expense_ledger_id": self.other_category.pk,
                "business_cents": 14000, "personal_cents": 6000,
                "effective_date": date(2026, 11, 2),
                "reason": "The charge belongs in Banking & Payment Fees, not Supplies",
            })
        self.assertEqual(plan.strategy, "reverse_and_replace")
        self.assertEqual(plan.refunded_cents, (2000, 0, 2000))

        recorded = self.correct(capture, classification="mixed", business_cents=14000,
                                personal_cents=6000, ledger=self.other_category,
                                reason="The charge belongs in Banking & Payment Fees, not Supplies")
        self.assertEqual(recorded.expense_ledger.code, "5100")
        self.assertEqual(ExpenseCorrection.objects.count(), 1)

        # The recorded refund row and its entry are untouched, and the net movement
        # still names 5100 as the category the charge stands in.
        refund.refresh_from_db()
        self.assertEqual((refund.amount_cents, refund.business_cents, refund.personal_cents),
                         (2000, 0, 2000))
        review.refresh_from_db()
        self.assertEqual((review.business_cents, review.personal_cents), (14000, 6000))
        self.assertEqual(self.net_movement(), {"5100": 14000, "3200": 4000, self.card_code: -18000})

    def test_business_refund_cents_still_pin_the_category(self):
        capture = self.expense(20000, business_cents=14000, personal_cents=6000)
        self.refund(capture, amount_cents=2000, business_cents=2000, personal_cents=0,
                    reason="The vendor refunded part of the client equipment")

        facts = {
            "classification": "mixed", "funding_account_id": self.card.pk,
            "expense_ledger_id": self.other_category.pk,
            "business_cents": 14000, "personal_cents": 6000,
            "effective_date": date(2026, 11, 2),
            "reason": "The charge belongs in Banking & Payment Fees, not Supplies",
        }
        with self.assertRaisesRegex(ExpenseCorrectionError,
                                    "2000 cents of recorded vendor refunds credited"):
            prepare_expense_correction(capture.pk, request_id=uuid4(), **facts)
        self.assertFalse(ExpenseCorrection.objects.exists())

        # The refusal names the business cents only, and the same split staying in
        # 5000 still previews.
        same_category = dict(facts, expense_ledger_id=self.category.pk,
                             business_cents=13000, personal_cents=7000)
        plan = prepare_expense_correction(capture.pk, request_id=uuid4(), **same_category)
        self.assertEqual(plan.strategy, "reverse_and_replace")
        self.assertEqual(plan.refunded_cents, (2000, 2000, 0))
        self.assertFalse(ExpenseCorrection.objects.exists())

    def test_a_refund_against_a_corrected_category_is_credited_where_the_charge_now_stands(self):
        capture = self.expense(20000, business_cents=14000, personal_cents=6000)
        self.correct(capture, classification="mixed", business_cents=14000, personal_cents=6000,
                     ledger=self.other_category,
                     reason="The charge belongs in Banking & Payment Fees, not Supplies")
        refund = self.refund(capture, amount_cents=2000, business_cents=2000,
                             received_on=date(2026, 11, 5))
        self.assertEqual(
            set(refund.posting_record.entry.lines.values_list(
                "account__code", "direction", "amount_cents")),
            {(self.card_code, "debit", 2000), ("5100", "credit", 2000)},
        )

        # Now the business part of that refund is credited against 5100, so 5100 is
        # pinned and a move back to 5000 is refused.
        with self.assertRaisesRegex(ExpenseCorrectionError,
                                    "recorded vendor refunds credited"):
            prepare_expense_correction(
                capture.pk, request_id=uuid4(), **{
                    "classification": "mixed", "funding_account_id": self.card.pk,
                    "expense_ledger_id": self.category.pk,
                    "business_cents": 14000, "personal_cents": 6000,
                    "effective_date": date(2026, 11, 3),
                    "reason": "Put it back in Supplies",
                })
        self.assertEqual(ExpenseCorrection.objects.count(), 1)  # only the one already recorded
        self.assertEqual(JournalEntry.objects.count(), 4)  # review, reversal, replacement, refund
