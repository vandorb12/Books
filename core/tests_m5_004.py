"""Synthetic acceptance coverage for vendor refunds and expense corrections.

Covers the M5_004_TICKET.md acceptance examples: a partial vendor refund against a
card charge and its remaining-capacity refusal; personal-funded funding provenance
in the refund lines; cent-level mixed caps with a stale competing preview; a
$100 -> $60/$40 correction that keeps the original entry and adds a linked reversal
and replacement whose net movement is exactly the corrected split; the no-post
paths in both directions; replay, competing corrections and rollback; period-lock
refusal with the Needs Recheck mark; already-billed recoverables refused without
touching the issued invoice; and the two authenticated preview/confirm routes.
"""

from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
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
from .expense_reimbursements import link_expense_to_purchase
from .expense_review import confirm_expense_review, prepare_expense_review
from .expenses import capture_expense, new_capture_token
from .finalize import finalize_invoice, get_pdf_bytes, mark_submitted
from .invoices import create_draft
from .ledger import ensure_chart
from .models import (
    JOURNAL_DIRECTION_CREDIT,
    JOURNAL_DIRECTION_DEBIT,
    JOURNAL_ENTRY_CORRECTION,
    JOURNAL_ENTRY_REVERSAL,
    POSTING_STATUS_NO_POST,
    RECONCILIATION_LOCKED,
    RECONCILIATION_NEEDS_RECHECK,
    RECONCILIATION_RECONCILED,
    Business,
    Client,
    ExpenseCorrection,
    ExpenseRefund,
    ExpenseReview,
    FinancialAccount,
    JournalEntry,
    LedgerAccount,
    PeriodImpact,
    PostingRecord,
    StatementReconciliation,
)
from .purchases import allocate_purchases_to_draft


class ExpenseRefundTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.business = FinancialAccount.objects.create(
            name="Business credit card", account_type="credit_card", ownership="business"
        )
        cls.personal = FinancialAccount.objects.create(
            name="Personal credit card", account_type="credit_card", ownership="personal"
        )
        ensure_chart()
        cls.category = LedgerAccount.objects.get(code="5000")

    def capture(self, account, *, business_cents=10000, personal_cents=0):
        capture, _created = capture_expense(
            new_capture_token(), date(2026, 10, 12), business_cents + personal_cents,
            vendor="Synthetic supplier", business_purpose="Equipment",
        )
        fields = {
            "classification": "mixed" if personal_cents else "business",
            "funding_account_id": account.pk, "expense_ledger_id": self.category.pk,
            "business_cents": business_cents, "personal_cents": personal_cents,
        }
        plan = prepare_expense_review(capture.pk, **fields)
        confirm_expense_review(capture.pk, **fields, actor="synthetic owner", expected_digest=plan.digest)
        return capture

    def refund_facts(self, account, *, business_cents=5000, personal_cents=0):
        return {
            "request_id": uuid4(), "destination_account_id": account.pk, "received_on": date(2026, 10, 14),
            "amount_cents": business_cents + personal_cents,
            "business_cents": business_cents, "personal_cents": personal_cents,
            "reason": "Vendor credited the returned item",
        }

    def confirm(self, capture, facts, digest):
        return confirm_expense_refund(capture.pk, **facts, actor="synthetic owner", expected_digest=digest)

    @staticmethod
    def lines(refund):
        return set(refund.posting_record.entry.lines.values_list("account__code", "direction", "amount_cents"))

    def test_partial_business_card_refund_posts_once_and_caps_the_remaining_amount(self):
        capture = self.capture(self.business)
        facts = self.refund_facts(self.business)
        plan = prepare_expense_refund(capture.pk, **facts)
        self.assertEqual(JournalEntry.objects.count(), 1)
        result = self.confirm(capture, facts, plan.digest)
        self.assertEqual(self.lines(result), {(f"FA-{self.business.pk}", "debit", 5000), ("5000", "credit", 5000)})
        self.assertEqual(self.confirm(capture, facts, plan.digest).pk, result.pk)
        with self.assertRaises(ExpenseRefundError):
            self.confirm(capture, {**facts, "received_on": date(2026, 10, 15)}, plan.digest)
        with self.assertRaises(ExpenseRefundError):
            prepare_expense_refund(capture.pk, **self.refund_facts(self.business, business_cents=5001))
        self.assertEqual(JournalEntry.objects.count(), 2)
        self.assertEqual(ExpenseRefund.objects.count(), 1)

    def test_personal_card_refund_credits_expense_and_reduces_contribution(self):
        capture = self.capture(self.personal)
        facts = self.refund_facts(self.personal)
        refund = self.confirm(capture, facts, prepare_expense_refund(capture.pk, **facts).digest)
        self.assertEqual(self.lines(refund), {("3100", "debit", 5000), ("5000", "credit", 5000)})

    def test_mixed_split_cap_and_stale_competing_preview(self):
        capture = self.capture(self.business, business_cents=6000, personal_cents=4000)
        first = self.refund_facts(self.business, business_cents=3000, personal_cents=1000)
        competing = self.refund_facts(self.business, business_cents=1000, personal_cents=1000)
        token = prepare_expense_refund(capture.pk, **competing).digest
        result = self.confirm(capture, first, prepare_expense_refund(capture.pk, **first).digest)
        self.assertEqual(
            self.lines(result),
            {(f"FA-{self.business.pk}", "debit", 4000), ("5000", "credit", 3000), ("3200", "credit", 1000)},
        )
        with self.assertRaises(ExpenseRefundError):
            self.confirm(capture, competing, token)
        with self.assertRaises(ExpenseRefundError):
            prepare_expense_refund(capture.pk, **self.refund_facts(self.business, business_cents=3001))

    def test_late_lock_and_failed_refund_record_leave_the_book_unchanged(self):
        capture = self.capture(self.business)
        facts = self.refund_facts(self.business)
        plan = prepare_expense_refund(capture.pk, **facts)
        with patch.object(ExpenseRefund, "save", side_effect=RuntimeError("injected refund failure")):
            with self.assertRaisesRegex(RuntimeError, "injected refund failure"):
                self.confirm(capture, facts, plan.digest)
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertFalse(ExpenseRefund.objects.exists())
        StatementReconciliation.objects.create(
            account=self.business, period_start=facts["received_on"], period_end=facts["received_on"], status="locked"
        )
        with self.assertRaises(ExpenseRefundError):
            self.confirm(capture, facts, plan.digest)
        self.assertEqual(JournalEntry.objects.count(), 1)


class ExpenseCorrectionTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user(username="synthetic-owner", password="x")
        cls.business = FinancialAccount.objects.create(
            name="Business credit card", account_type="credit_card", ownership="business"
        )
        cls.personal = FinancialAccount.objects.create(
            name="Personal credit card", account_type="credit_card", ownership="personal"
        )
        ensure_chart()
        cls.category = LedgerAccount.objects.get(code="5000")

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        settings = self.settings(DATA_DIR=Path(directory.name))
        settings.enable()
        self.addCleanup(settings.disable)

    def capture(self, account, *, business_cents=10000, personal_cents=0, classification=None):
        capture, _created = capture_expense(
            new_capture_token(), date(2026, 10, 12), business_cents + personal_cents,
            vendor="Synthetic supplier", business_purpose="Equipment",
        )
        fields = {
            "classification": classification or ("mixed" if personal_cents else "business"),
            "funding_account_id": account.pk,
            "expense_ledger_id": self.category.pk if business_cents else None,
            "business_cents": business_cents, "personal_cents": personal_cents,
        }
        plan = prepare_expense_review(capture.pk, **fields)
        confirm_expense_review(capture.pk, **fields, actor="synthetic owner", expected_digest=plan.digest)
        return capture

    def facts(self, capture, *, classification, business_cents, personal_cents, funding, ledger=None):
        return {
            "classification": classification, "funding_account_id": funding.pk,
            "expense_ledger_id": ledger.pk if ledger is not None else None,
            "business_cents": business_cents, "personal_cents": personal_cents,
            "effective_date": date(2026, 11, 2), "reason": "Vendor invoice shows 60/40, not 100/0",
        }

    def prepare(self, capture, facts, request_id=None):
        return prepare_expense_correction(capture.pk, request_id=request_id or uuid4(), **facts)

    def confirm(self, capture, facts, request_id, digest):
        return confirm_expense_correction(
            capture.pk, request_id=request_id, actor="synthetic owner", expected_digest=digest, **facts
        )

    @staticmethod
    def snapshot(entry):
        return set(entry.lines.values_list("account__code", "direction", "amount_cents"))

    def net_movement(self):
        """Net cents per ledger code across every posted entry (debits positive).

        Codes that net to zero are dropped: a fully unwound movement leaves no net
        effect at all.
        """
        totals = {}
        for entry in JournalEntry.objects.all():
            for row in entry.lines.values("account__code", "direction", "amount_cents"):
                signed = row["amount_cents"] if row["direction"] == JOURNAL_DIRECTION_DEBIT else -row["amount_cents"]
                totals[row["account__code"]] = totals.get(row["account__code"], 0) + signed
        return {code: cents for code, cents in totals.items() if cents}

    def test_split_correction_keeps_the_original_and_nets_to_the_corrected_split(self):
        capture = self.capture(self.business)
        original_entry = ExpenseReview.objects.get(capture=capture).posting_record.entry
        facts = self.facts(capture, classification="mixed", business_cents=6000, personal_cents=4000,
                           funding=self.business, ledger=self.category)
        request_id = uuid4()
        plan = prepare_expense_correction(capture.pk, request_id=request_id, **facts)
        self.assertEqual(plan.strategy, "reverse_and_replace")
        self.assertEqual(JournalEntry.objects.count(), 1)  # the preview writes nothing

        recorded = self.confirm(capture, facts, request_id, plan.digest)
        self.assertEqual(recorded.amount_cents, 10000)

        original_entry.refresh_from_db()
        self.assertEqual(original_entry.entry_type, "normal")
        self.assertEqual(self.snapshot(original_entry), {("5000", "debit", 10000), (f"FA-{self.business.pk}", "credit", 10000)})

        reversal = JournalEntry.objects.get(reverses=original_entry, entry_type=JOURNAL_ENTRY_REVERSAL)
        self.assertEqual(self.snapshot(reversal), {("5000", "credit", 10000), (f"FA-{self.business.pk}", "debit", 10000)})
        replacement = JournalEntry.objects.get(replaces=original_entry, entry_type=JOURNAL_ENTRY_CORRECTION)
        # The accepted M5-002 shape: the personal part of a business-funded purchase
        # is Dr Owner Draw and the *whole* charge still credits the funding account.
        self.assertEqual(
            self.snapshot(replacement),
            {("5000", "debit", 6000), ("3200", "debit", 4000), (f"FA-{self.business.pk}", "credit", 10000)},
        )

        # Original + reversal + replacement: the total movement off the card is
        # unchanged at $100 and the net is exactly the corrected split.
        self.assertEqual(
            self.net_movement(), {"5000": 6000, "3200": 4000, f"FA-{self.business.pk}": -10000}
        )

        event_key = recorded.target_posting.event_key
        self.assertEqual(
            list(PostingRecord.objects.filter(event_key=event_key).order_by("revision")
                 .values_list("revision", "entry__entry_type")),
            [(1, "normal"), (2, JOURNAL_ENTRY_REVERSAL), (3, JOURNAL_ENTRY_CORRECTION)],
        )
        self.assertEqual(recorded.posting_record.revision, 3)

        # The reviewed decision row itself is untouched; the correction is a new row.
        review = ExpenseReview.objects.get(capture=capture)
        self.assertEqual((review.business_cents, review.personal_cents), (10000, 0))
        self.assertEqual(ExpenseCorrection.objects.count(), 1)
        self.assertEqual(ExpenseReview.objects.count(), 1)

        impact = PeriodImpact.objects.get(event_key=event_key, revision=3)
        self.assertEqual(impact.strategy, "reverse_and_replace")

        # The corrected facts are now the basis refunds and further corrections measure against.
        from .expense_refunds import refund_capacity

        capacity = refund_capacity(capture.pk)
        self.assertEqual((capacity["business_cents"], capacity["personal_cents"]), (6000, 4000))
        self.assertIsInstance(capacity["basis"], ExpenseCorrection)
        self.assertEqual(capacity["basis"].pk, ExpenseCorrection.objects.get().pk)

    def test_personal_part_growing_to_the_whole_purchase_becomes_a_no_post_decision(self):
        capture = self.capture(self.personal)  # business purchase personally funded
        original_entry = ExpenseReview.objects.get(capture=capture).posting_record.entry
        facts = self.facts(capture, classification="personal", business_cents=0, personal_cents=10000,
                           funding=self.personal)
        request_id = uuid4()
        plan = prepare_expense_correction(capture.pk, request_id=request_id, **facts)
        self.assertEqual(plan.strategy, "reverse_to_no_post")
        self.assertEqual(plan.replacement_lines, ())

        recorded = self.confirm(capture, facts, request_id, plan.digest)
        reversal = JournalEntry.objects.get(reverses=original_entry, entry_type=JOURNAL_ENTRY_REVERSAL)
        self.assertEqual(self.snapshot(reversal), {("5000", "credit", 10000), ("3100", "debit", 10000)})
        self.assertEqual(JournalEntry.objects.count(), 2)  # no empty journal was invented
        recorded.posting_record.refresh_from_db()
        self.assertIsNone(recorded.posting_record.entry_id)
        self.assertEqual(recorded.posting_record.status, POSTING_STATUS_NO_POST)
        self.assertEqual(self.net_movement(), {})  # the movement is fully unwound
        self.assertEqual(ExpenseReview.objects.get(capture=capture).posting_record.revision, 1)

    def test_no_post_personal_decision_corrected_to_business_posts_the_movement(self):
        capture = self.capture(self.personal, classification="personal", business_cents=0, personal_cents=5000)
        review = ExpenseReview.objects.get(capture=capture)
        self.assertIsNone(review.posting_record.entry_id)
        self.assertEqual(JournalEntry.objects.count(), 0)

        facts = self.facts(capture, classification="business", business_cents=5000, personal_cents=0,
                           funding=self.personal, ledger=self.category)
        request_id = uuid4()
        plan = prepare_expense_correction(capture.pk, request_id=request_id, **facts)
        self.assertEqual(plan.strategy, "replace_no_post")
        self.assertEqual(plan.reversal_lines, ())

        recorded = self.confirm(capture, facts, request_id, plan.digest)
        self.assertEqual(
            self.snapshot(recorded.posting_record.entry), {("5000", "debit", 5000), ("3100", "credit", 5000)}
        )
        # One economic event: the corrected movement is the next revision of the
        # same event key, not a second event identity.
        self.assertEqual(recorded.posting_record.event_key, review.posting_record.event_key)
        self.assertEqual(recorded.posting_record.revision, 2)
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(
            list(PostingRecord.objects.filter(event_key=review.posting_record.event_key)
                 .order_by("revision").values_list("revision", "entry__entry_type")),
            [(1, None), (2, JOURNAL_ENTRY_CORRECTION)],
        )

    def test_replay_competing_correction_and_changed_facts_on_the_same_request_id(self):
        capture = self.capture(self.business)
        facts = self.facts(capture, classification="mixed", business_cents=6000, personal_cents=4000,
                           funding=self.business, ledger=self.category)
        request_id = uuid4()
        digest = prepare_expense_correction(capture.pk, request_id=request_id, **facts).digest
        recorded = self.confirm(capture, facts, request_id, digest)
        self.assertEqual(self.confirm(capture, facts, request_id, digest).pk, recorded.pk)
        self.assertEqual(JournalEntry.objects.count(), 3)

        # Reusing the identity with different facts is refused.
        with self.assertRaises(ExpenseCorrectionError):
            self.confirm(capture, {**facts, "reason": "different reason"}, request_id, digest)

        # A preview issued before a competing correction is stale: the chain has
        # moved, so its digest no longer matches the books and it is refused
        # without posting anything.
        stale_facts = self.facts(capture, classification="mixed", business_cents=7000, personal_cents=3000,
                                 funding=self.business, ledger=self.category)
        stale_request = uuid4()
        stale_digest = prepare_expense_correction(capture.pk, request_id=stale_request, **stale_facts).digest
        competing = self.facts(capture, classification="mixed", business_cents=8000, personal_cents=2000,
                               funding=self.business, ledger=self.category)
        competing_request = uuid4()
        competing_digest = prepare_expense_correction(capture.pk, request_id=competing_request, **competing).digest
        self.confirm(capture, competing, competing_request, competing_digest)
        self.assertEqual(JournalEntry.objects.count(), 5)

        with self.assertRaisesRegex(ExpenseCorrectionError, "preview changed"):
            self.confirm(capture, stale_facts, uuid4(), stale_digest)
        self.assertEqual(JournalEntry.objects.count(), 5)
        self.assertEqual(ExpenseCorrection.objects.count(), 2)

        # A fresh preview against the chain that now stands succeeds, and the
        # corrected split becomes the new basis.
        newer = self.facts(capture, classification="mixed", business_cents=3000, personal_cents=7000,
                           funding=self.business, ledger=self.category)
        newer_request = uuid4()
        newer_digest = prepare_expense_correction(capture.pk, request_id=newer_request, **newer).digest
        second = self.confirm(capture, newer, newer_request, newer_digest)
        self.assertEqual(second.target_posting.revision, 5)
        self.assertEqual(second.posting_record.revision, 7)
        self.assertEqual(self.net_movement(), {"5000": 3000, "3200": 7000, f"FA-{self.business.pk}": -10000})

    def test_locked_period_refuses_and_reconciled_period_goes_to_needs_recheck(self):
        capture = self.capture(self.business)
        facts = self.facts(capture, classification="mixed", business_cents=6000, personal_cents=4000,
                           funding=self.business, ledger=self.category)
        reconciliation = StatementReconciliation.objects.create(
            account=self.business, period_start=date(2026, 10, 1), period_end=date(2026, 10, 31),
            status=RECONCILIATION_LOCKED, note="Synthetic locked statement",
        )
        with self.assertRaisesRegex(ExpenseCorrectionError, "formally locked"):
            self.prepare(capture, facts)
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertFalse(ExpenseCorrection.objects.exists())

        reconciliation.status = RECONCILIATION_RECONCILED
        reconciliation.reviewed_by = "synthetic owner"
        reconciliation.reviewed_at = timezone.now()
        reconciliation.save()
        request_id = uuid4()
        plan = self.prepare(capture, facts, request_id)
        self.assertTrue(plan.needs_recheck)
        self.confirm(capture, facts, request_id, plan.digest)
        reconciliation.refresh_from_db()
        self.assertEqual(reconciliation.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(reconciliation.prior_review["reviewed_by"], "synthetic owner")
        self.assertEqual(JournalEntry.objects.count(), 3)

    def test_recorded_refunds_limit_how_far_a_correction_may_move_the_split(self):
        capture = self.capture(self.business, business_cents=6000, personal_cents=4000)
        refund_facts = {
            "request_id": uuid4(), "destination_account_id": self.business.pk, "received_on": date(2026, 10, 14),
            "amount_cents": 5000, "business_cents": 3000, "personal_cents": 2000,
            "reason": "Vendor credited part of the order",
        }
        confirm_expense_refund(capture.pk, **refund_facts, actor="synthetic owner",
                               expected_digest=prepare_expense_refund(capture.pk, **refund_facts).digest)

        too_small = self.facts(capture, classification="mixed", business_cents=2000, personal_cents=8000,
                               funding=self.business, ledger=self.category)
        with self.assertRaisesRegex(ExpenseCorrectionError, "recorded business"):
            self.prepare(capture, too_small)
        self.assertFalse(ExpenseCorrection.objects.exists())

        allowed = self.facts(capture, classification="mixed", business_cents=4000, personal_cents=6000,
                             funding=self.business, ledger=self.category)
        request_id = uuid4()
        recorded = self.confirm(capture, allowed, request_id, self.prepare(capture, allowed, request_id).digest)
        self.assertEqual((recorded.business_cents, recorded.personal_cents), (4000, 6000))
        self.assertEqual(ExpenseRefund.objects.count(), 1)

    def test_category_change_is_refused_while_a_recorded_refund_stands(self):
        capture = self.capture(self.business)  # $100.00 charged to 5000 on the business card
        refund_facts = {
            "request_id": uuid4(), "destination_account_id": self.business.pk,
            "received_on": date(2026, 10, 14), "amount_cents": 5000,
            "business_cents": 5000, "personal_cents": 0,
            "reason": "Vendor credited a returned part",
        }
        refund = confirm_expense_refund(capture.pk, **refund_facts, actor="synthetic owner",
                                        expected_digest=prepare_expense_refund(capture.pk, **refund_facts).digest)

        review = ExpenseReview.objects.get(capture=capture)
        original_entry = review.posting_record.entry
        recorded_lines = {entry.pk: self.snapshot(entry) for entry in JournalEntry.objects.all()}
        self.assertEqual(recorded_lines[original_entry.pk],
                         {("5000", "debit", 10000), (f"FA-{self.business.pk}", "credit", 10000)})

        # The $50 refund was credited against 5000, so moving the whole $100 charge
        # to 5100 would leave that credit behind in the original category.
        facts = self.facts(capture, classification="business", business_cents=10000, personal_cents=0,
                           funding=self.business, ledger=LedgerAccount.objects.get(code="5100"))
        facts["reason"] = "The charge belongs in Banking & Payment Fees, not Supplies"
        with self.assertRaisesRegex(ExpenseCorrectionError, "recorded vendor refunds credited"):
            self.prepare(capture, facts)
        with self.assertRaisesRegex(ExpenseCorrectionError, "Resolve the recorded refunds first"):
            self.confirm(capture, facts, uuid4(), "0" * 64)

        # Nothing moved: no correction row, no new revision of the expense event, and
        # both recorded entries keep exactly the lines and history they had before.
        self.assertFalse(ExpenseCorrection.objects.exists())
        self.assertEqual(JournalEntry.objects.count(), 2)
        self.assertEqual({entry.pk: self.snapshot(entry) for entry in JournalEntry.objects.all()},
                         recorded_lines)
        self.assertEqual(
            list(PostingRecord.objects.filter(event_key=review.posting_record.event_key)
                 .order_by("revision").values_list("revision", "entry__entry_type")),
            [(1, "normal")],
        )
        self.assertEqual(self.snapshot(refund.posting_record.entry),
                         {(f"FA-{self.business.pk}", "debit", 5000), ("5000", "credit", 5000)})
        self.assertEqual(self.net_movement(), {"5000": 5000, f"FA-{self.business.pk}": -5000})
        review.refresh_from_db()
        self.assertEqual((review.business_cents, review.personal_cents), (10000, 0))

        # The refusal names the category change only: a split correction that leaves
        # the charge in the category the refund was credited to still previews.
        same_category = self.facts(capture, classification="mixed", business_cents=6000,
                                   personal_cents=4000, funding=self.business, ledger=self.category)
        plan = self.prepare(capture, same_category)
        self.assertEqual(plan.strategy, "reverse_and_replace")
        self.assertEqual(plan.refunded_cents, (5000, 5000, 0))
        self.assertEqual(JournalEntry.objects.count(), 2)  # that preview wrote nothing

    def test_correction_that_would_re_split_an_already_billed_recoverable_is_refused(self):
        Business.objects.create(name="Synthetic IT")
        client = Client.objects.create(name="Synthetic customer")
        capture = self.capture(self.personal)
        purchase = link_expense_to_purchase(capture.pk, client_id=client.pk)

        invoice = create_draft(client)
        allocate_purchases_to_draft(invoice, [purchase])
        issued = mark_submitted(finalize_invoice(invoice, timezone.localdate() + timedelta(days=30)),
                                reference="synthetic bill")
        pdf, _name, _type = get_pdf_bytes(issued)
        self.assertTrue(pdf)

        facts = self.facts(capture, classification="mixed", business_cents=8000, personal_cents=2000,
                           funding=self.personal, ledger=self.category)
        with self.assertRaisesRegex(ExpenseCorrectionError, "issued billing"):
            self.prepare(capture, facts)
        with self.assertRaisesRegex(ExpenseCorrectionError, "issued billing"):
            self.confirm(capture, facts, uuid4(), "0" * 64)

        # Issued billing is untouched: the invoice, its PDF and its lines stand.
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, "submitted")
        self.assertEqual(issued.purchase_allocations.count(), 1)
        self.assertTrue(get_pdf_bytes(issued)[0])
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertFalse(ExpenseCorrection.objects.exists())
        self.assertEqual(ExpenseReview.objects.get(capture=capture).business_cents, 10000)

    def test_a_refund_against_a_billed_recoverable_stays_an_explicit_review_item(self):
        Business.objects.create(name="Synthetic IT")
        client = Client.objects.create(name="Synthetic customer")
        capture = self.capture(self.personal)
        purchase = link_expense_to_purchase(capture.pk, client_id=client.pk)
        invoice = create_draft(client)
        allocate_purchases_to_draft(invoice, [purchase])
        finalize_invoice(invoice, timezone.localdate() + timedelta(days=30))

        facts = {
            "request_id": uuid4(), "destination_account_id": self.personal.pk, "received_on": date(2026, 10, 14),
            "amount_cents": 4000, "business_cents": 4000, "personal_cents": 0,
            "reason": "Vendor credited part of a billed purchase",
        }
        plan = prepare_expense_refund(capture.pk, **facts)
        self.assertTrue(plan.billing_review_required)
        refund = confirm_expense_refund(capture.pk, **facts, actor="synthetic owner", expected_digest=plan.digest)
        self.assertTrue(refund.billing_review_required)
        invoice.refresh_from_db()
        purchase.refresh_from_db()
        self.assertEqual(invoice.status, "finalized")
        self.assertEqual(purchase.allocations.count(), 1)
        self.assertEqual(purchase.legacy_invoices.count(), 0)

    def test_failed_correction_record_rolls_back_the_whole_correction(self):
        capture = self.capture(self.business)
        facts = self.facts(capture, classification="mixed", business_cents=6000, personal_cents=4000,
                           funding=self.business, ledger=self.category)
        request_id = uuid4()
        digest = self.prepare(capture, facts, request_id).digest
        with patch.object(ExpenseCorrection, "save", side_effect=RuntimeError("injected correction failure")):
            with self.assertRaisesRegex(RuntimeError, "injected correction failure"):
                self.confirm(capture, facts, request_id, digest)
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertFalse(ExpenseCorrection.objects.exists())
        self.assertFalse(PeriodImpact.objects.exists())

    def test_correction_refuses_to_change_the_total_or_repeat_the_recorded_facts(self):
        capture = self.capture(self.business)
        wrong_total = self.facts(capture, classification="mixed", business_cents=6000, personal_cents=3000,
                                 funding=self.business, ledger=self.category)
        with self.assertRaisesRegex(ExpenseCorrectionError, "does not match"):
            self.prepare(capture, wrong_total)

        unchanged = self.facts(capture, classification="business", business_cents=10000, personal_cents=0,
                               funding=self.business, ledger=self.category)
        with self.assertRaisesRegex(ExpenseCorrectionError, "Nothing to correct"):
            self.prepare(capture, unchanged)

        back_dated = self.facts(capture, classification="mixed", business_cents=6000, personal_cents=4000,
                                funding=self.business, ledger=self.category)
        back_dated["effective_date"] = date(2026, 10, 1)
        with self.assertRaisesRegex(ExpenseCorrectionError, "cannot predate"):
            self.prepare(capture, back_dated)
        self.assertEqual(JournalEntry.objects.count(), 1)


class ExpenseCorrectionRouteTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user(username="route-owner", password="synthetic")
        cls.business = FinancialAccount.objects.create(
            name="Route business card", account_type="credit_card", ownership="business"
        )
        ensure_chart()
        cls.category = LedgerAccount.objects.get(code="5000")

    def capture(self):
        capture, _created = capture_expense(
            new_capture_token(), date(2026, 10, 12), 10000, vendor="Synthetic supplier",
            business_purpose="Equipment",
        )
        fields = {
            "classification": "business", "funding_account_id": self.business.pk,
            "expense_ledger_id": self.category.pk, "business_cents": 10000, "personal_cents": 0,
        }
        plan = prepare_expense_review(capture.pk, **fields)
        confirm_expense_review(capture.pk, **fields, actor="route-owner", expected_digest=plan.digest)
        return capture

    def test_correction_route_previews_then_confirms_for_a_signed_in_owner(self):
        capture = self.capture()
        url = reverse("expense_correction", args=[capture.pk])
        detail_url = reverse("expense_capture_detail", args=[capture.pk])
        client = self.client_class(enforce_csrf_checks=True)
        self.assertEqual(client.get(url).status_code, 302)
        client.force_login(self.owner)
        self.assertContains(client.get(detail_url), url)
        response = client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "What the books record today")

        def with_token(posted):
            posted["csrfmiddlewaretoken"] = client.cookies["csrftoken"].value
            return posted

        facts = {
            "action": "preview", "classification": "mixed", "funding_account": self.business.pk,
            "expense_ledger": self.category.pk, "business_amount": "60.00", "personal_amount": "40.00",
            "effective_date": timezone.localdate().isoformat(),
            "reason": "Vendor invoice shows 60 business and 40 personal",
        }
        # A form post without the page's own token is refused outright.
        self.assertEqual(client.post(url, facts).status_code, 403)
        self.assertEqual(JournalEntry.objects.count(), 1)

        # A split one cent off the recorded total is refused and offers no preview.
        off_by_cent = client.post(url, with_token({**facts, "personal_amount": "39.99"}))
        self.assertEqual(off_by_cent.status_code, 200)
        self.assertNotContains(off_by_cent, 'name="preview_digest"')
        self.assertEqual(JournalEntry.objects.count(), 1)

        preview = client.post(url, with_token(facts))
        self.assertEqual(preview.status_code, 200)
        self.assertContains(preview, "reverse_and_replace")
        self.assertContains(preview, "Linked reversal")
        self.assertEqual(JournalEntry.objects.count(), 1)  # the preview wrote nothing
        body = preview.content.decode()
        digest = body.split('name="preview_digest" value="')[1].split('"')[0]
        request_id = body.split('name="request_id" value="')[1].split('"')[0]

        # Confirming without the attached preview is refused.
        self.assertEqual(client.post(url, with_token({**facts, "action": "confirm"})).status_code, 200)
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertFalse(ExpenseCorrection.objects.exists())

        response = client.post(url, with_token({**facts, "action": "confirm", "preview_digest": digest,
                                                "request_id": request_id}))
        self.assertEqual(response.status_code, 302)
        recorded = ExpenseCorrection.objects.get()
        self.assertEqual(str(recorded.request_id), request_id)
        self.assertEqual(recorded.actor, "route-owner")
        self.assertEqual(JournalEntry.objects.count(), 3)
        self.assertEqual(
            set(recorded.posting_record.entry.lines.values_list("account__code", "direction", "amount_cents")),
            {("5000", "debit", 6000), ("3200", "debit", 4000), (f"FA-{self.business.pk}", "credit", 10000)},
        )
        page = client.get(url)
        self.assertContains(page, "Corrected decision")

    def test_refund_route_previews_then_confirms_and_the_pages_link_each_other(self):
        capture = self.capture()
        url = reverse("expense_refund", args=[capture.pk])
        correction_url = reverse("expense_correction", args=[capture.pk])
        client = self.client_class(enforce_csrf_checks=True)
        self.assertEqual(client.get(url).status_code, 302)
        client.force_login(self.owner)
        detail = client.get(reverse("expense_capture_detail", args=[capture.pk]))
        self.assertContains(detail, url)
        self.assertContains(detail, correction_url)

        facts = {
            "action": "preview", "destination_account": self.business.pk,
            "received_on": timezone.localdate().isoformat(), "refund_amount": "50.00",
            "reason": "Vendor credited a returned part",
            "csrfmiddlewaretoken": client.cookies["csrftoken"].value,
        }
        preview = client.post(url, facts)
        self.assertContains(preview, "Exactly what confirming this refund would record")
        self.assertEqual(ExpenseRefund.objects.count(), 0)
        body = preview.content.decode()
        digest = body.split('name="preview_digest" value="')[1].split('"')[0]
        request_id = body.split('name="request_id" value="')[1].split('"')[0]

        response = client.post(url, {**facts, "action": "confirm", "preview_digest": digest,
                                     "request_id": request_id,
                                     "csrfmiddlewaretoken": client.cookies["csrftoken"].value})
        self.assertEqual(response.status_code, 302)
        refund = ExpenseRefund.objects.get()
        self.assertEqual(str(refund.request_id), request_id)
        self.assertEqual(JournalEntry.objects.count(), 2)

        # The capacity the correction page shows now reflects the recorded refund.
        page = client.get(correction_url)
        self.assertContains(page, "Recorded refunds are authoritative prior history")
        self.assertContains(page, "$50.00 already")

        # An unreviewed capture offers neither page: it redirects with an explanation.
        unreviewed, _created = capture_expense(
            new_capture_token(), date(2026, 10, 20), 2500, vendor="Synthetic supplier",
            business_purpose="Equipment",
        )
        redirect_response = client.get(reverse("expense_correction", args=[unreviewed.pk]))
        self.assertEqual(redirect_response.status_code, 302)
        self.assertEqual(redirect_response["Location"], reverse("expense_capture_detail", args=[unreviewed.pk]))
        self.assertFalse(ExpenseReview.objects.filter(capture=unreviewed).exists())
