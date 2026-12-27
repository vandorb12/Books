"""M5-004 sanity-review regression coverage for the guards around the accepted
vendor refund and expense correction services.

Each case below was written against the ticket and the M0/M4 contracts before the
fix, and names the behavior the review found the implementation did not yet
guarantee:

* An expense correction preview on a business-funded expense whose funding
  account carries a verified opening checkpoint must build (or refuse) cleanly.
  ``ledger_cutover.current_checkpoint_state`` already returns ``closing_date`` as
  a calendar date; the correction guard re-parsed it as text and crashed with a
  TypeError on every checkpointed business account.
* A correction that reverses a posted entry landing on or before a verified
  checkpoint — including the reverse-to-no-post strategy, which moves the
  funding ledger with the reversal alone — must refuse through the reviewed
  backfill/reanchor path, exactly as the reverse-and-replace strategy does.
* A correction that changes the funding account must also respect the verified
  checkpoint of the account the recorded entry was actually funded through:
  the linked reversal moves that account's ledger balance even when the
  replacement is funded elsewhere.
* Statement periods must be read from the accounts the journal lines name *and*
  both funding accounts the correction moves. A personally funded purchase posts
  its business part against Owner Contribution and carries no line of its own on
  the card the charge ran through, so that card's formally locked period must
  block the correction and its reconciled period must move to Needs Recheck —
  prior review preserved, inside the same correction transaction as the posting,
  including the reverse-to-no-post transition and a changed funding account.
* A wholly-personal no-post expense refunded by the vendor records an explicit
  no-post decision with its own posting identity and still caps later refunds.
* Cross-ownership and wrong-destination-currency refund cases stay refused.
* A refund preview shown before a correction was confirmed must refuse after the
  basis moved, and recorded refund/correction rows stay immutable.
"""

from datetime import date
from uuid import uuid4

from django.test import TestCase

from . import ledger_cutover
from .expense_corrections import (
    ExpenseCorrectionError,
    confirm_expense_correction,
    prepare_expense_correction,
)
from .expense_refunds import ExpenseRefundError, confirm_expense_refund, prepare_expense_refund
from .expense_review import confirm_expense_review, prepare_expense_review
from .expenses import capture_expense, new_capture_token
from .ledger import ensure_chart
from .models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_PERSONAL,
    POSTING_STATUS_NO_POST,
    RECONCILIATION_LOCKED,
    RECONCILIATION_NEEDS_RECHECK,
    RECONCILIATION_RECONCILED,
    ExpenseCorrection,
    ExpenseCorrectionImmutableError,
    ExpenseRefund,
    ExpenseRefundImmutableError,
    FinancialAccount,
    JournalEntry,
    LedgerAccount,
    StatementReconciliation,
)


class CheckpointGuardTest(TestCase):
    """The verified-opening-checkpoint guards on both M5-004 services."""

    @classmethod
    def setUpTestData(cls):
        cls.bank = FinancialAccount.objects.create(
            name="Business checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_BUSINESS,
        )
        cls.card = FinancialAccount.objects.create(
            name="Business credit card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership=OWNERSHIP_BUSINESS,
        )
        cls.personal_card = FinancialAccount.objects.create(
            name="Personal credit card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership=OWNERSHIP_PERSONAL,
        )
        ensure_chart()
        cls.category = LedgerAccount.objects.get(code="5000")
        cls.other_category = LedgerAccount.objects.get(code="5010")

    def review_capture(self, account, *, on=date(2026, 10, 12), business_cents=10000,
                       personal_cents=0, expense_ledger=None):
        capture, _created = capture_expense(
            new_capture_token(), on, business_cents + personal_cents,
            vendor="Synthetic supplier", business_purpose="Equipment",
        )
        if personal_cents:
            classification = "mixed"
        elif business_cents:
            classification = "business"
        else:
            classification = "personal"
        fields = {
            "classification": classification,
            "funding_account_id": account.pk,
            "expense_ledger_id": (
                (expense_ledger or self.category).pk if business_cents else None
            ),
            "business_cents": business_cents,
            "personal_cents": personal_cents,
        }
        plan = prepare_expense_review(capture.pk, **fields)
        confirm_expense_review(capture.pk, **fields, actor="synthetic owner", expected_digest=plan.digest)
        return capture

    def checkpoint(self, account, *, closing_on, balance=100000):
        return ledger_cutover.record_opening_position(
            account=account, closing_balance_cents=balance, economic_date=closing_on,
            source_ref={"kind": "statement", "ref": f"stmt-guard-{closing_on.isoformat()}"},
            reviewer="synthetic owner",
        )

    def correction_facts(self, account, *, classification, business_cents, personal_cents,
                         expense_ledger, effective_on=date(2026, 10, 20),
                         reason="Corrected the recorded category"):
        return {
            "request_id": uuid4(), "classification": classification,
            "funding_account_id": account.pk,
            "expense_ledger_id": expense_ledger.pk if expense_ledger is not None else None,
            "business_cents": business_cents, "personal_cents": personal_cents,
            "effective_date": effective_on, "reason": reason,
        }

    def reconcile(self, account, status, *, start=date(2026, 10, 1), end=date(2026, 10, 31)):
        return StatementReconciliation.objects.create(
            account=account, period_start=start, period_end=end, status=status,
            reviewed_by="synthetic owner", note="synthetic prior review",
        )

    def test_correction_preview_succeeds_after_a_verified_checkpoint(self):
        # The checkpoint closes 2026-01-31; the expense posts 2026-10-12, well
        # after it. Correcting the category must build and confirm cleanly —
        # the guard reads the checkpoint, it does not crash on it.
        self.checkpoint(self.bank, closing_on=date(2026, 1, 31))
        capture = self.review_capture(self.bank)
        facts = self.correction_facts(
            self.bank, classification="business", business_cents=10000, personal_cents=0,
            expense_ledger=self.other_category,
        )
        plan = prepare_expense_correction(capture.pk, **facts)
        self.assertEqual(plan.strategy, "reverse_and_replace")
        correction = confirm_expense_correction(
            capture.pk, **facts, actor="synthetic owner", expected_digest=plan.digest)
        self.assertEqual(ExpenseCorrection.objects.count(), 1)
        self.assertEqual(correction.posting_record.entry.entry_type, "correction")
        # Opening entry, original expense entry, linked reversal and replacement:
        # the expense movement nets to exactly the corrected category.
        self.assertEqual(JournalEntry.objects.count(), 4)

    def test_correction_refused_when_the_reversal_reaches_a_verified_window(self):
        # The expense posts first; the owner then verifies a checkpoint closing
        # 2026-11-30, which covers the posted entry. Reversing that entry would
        # silently move an already-verified balance: refuse, not crash.
        capture = self.review_capture(self.bank)
        self.checkpoint(self.bank, closing_on=date(2026, 11, 30))
        facts = self.correction_facts(
            self.bank, classification="business", business_cents=10000, personal_cents=0,
            expense_ledger=self.other_category,
        )
        with self.assertRaises(ExpenseCorrectionError) as caught:
            prepare_expense_correction(capture.pk, **facts)
        self.assertIn("opening checkpoint", str(caught.exception))
        self.assertEqual(ExpenseCorrection.objects.count(), 0)

    def test_reverse_to_no_post_refused_when_the_entry_lands_in_a_verified_window(self):
        # Reclassifying the whole purchase personal reverses the posted entry
        # with no replacement lines. The reversal alone moves the funding
        # ledger inside the verified window, so this strategy is refused too.
        capture = self.review_capture(self.bank)
        self.checkpoint(self.bank, closing_on=date(2026, 11, 30))
        facts = self.correction_facts(
            self.bank, classification="personal", business_cents=0, personal_cents=10000,
            expense_ledger=None, reason="The purchase was wholly personal use",
        )
        with self.assertRaises(ExpenseCorrectionError) as caught:
            prepare_expense_correction(capture.pk, **facts)
        self.assertIn("opening checkpoint", str(caught.exception))
        self.assertEqual(ExpenseCorrection.objects.count(), 0)
        self.assertEqual(
            JournalEntry.objects.filter(entry_type="reversal").count(), 0)

    def test_funding_change_respects_the_original_accounts_verified_checkpoint(self):
        # Re-funding the expense through a personal card keeps the recorded
        # split, but the linked reversal still moves the business account's
        # ledger balance inside its verified window: refuse.
        capture = self.review_capture(self.card)
        self.checkpoint(self.card, closing_on=date(2026, 11, 30))
        facts = self.correction_facts(
            self.personal_card, classification="business", business_cents=10000,
            personal_cents=0, expense_ledger=self.category,
            reason="The charge was actually made on the personal card",
        )
        with self.assertRaises(ExpenseCorrectionError) as caught:
            prepare_expense_correction(capture.pk, **facts)
        self.assertIn("opening checkpoint", str(caught.exception))
        self.assertEqual(ExpenseCorrection.objects.count(), 0)

    def test_personally_funded_card_locked_reconciliation_blocks_the_correction(self):
        # The charge ran through the owner's personal card, so the posted entry
        # settles the business part against Owner Contribution and carries no
        # line on the card itself. Deriving the affected accounts from the
        # journal lines alone would never consult that card, and its formally
        # locked statement period would be silently ignored.
        capture = self.review_capture(self.personal_card)
        reconciliation = self.reconcile(self.personal_card, RECONCILIATION_LOCKED)
        facts = self.correction_facts(
            self.personal_card, classification="business", business_cents=10000,
            personal_cents=0, expense_ledger=self.other_category,
        )
        with self.assertRaises(ExpenseCorrectionError) as caught:
            prepare_expense_correction(capture.pk, **facts)
        self.assertIn("formally locked", str(caught.exception))
        self.assertIn(self.personal_card.name, str(caught.exception))
        reconciliation.refresh_from_db()
        self.assertEqual(reconciliation.status, RECONCILIATION_LOCKED)
        self.assertEqual(ExpenseCorrection.objects.count(), 0)
        self.assertEqual(
            JournalEntry.objects.filter(entry_type__in=("reversal", "correction")).count(), 0)

    def test_funding_change_to_a_personally_funded_card_respects_its_locked_period(self):
        # The proposed funding account is consulted too: re-funding a business
        # card charge through the personal card moves that card's statement
        # period, and a lock there blocks the correction before anything posts.
        capture = self.review_capture(self.card)
        self.reconcile(self.personal_card, RECONCILIATION_LOCKED)
        facts = self.correction_facts(
            self.personal_card, classification="business", business_cents=10000,
            personal_cents=0, expense_ledger=self.category,
            reason="The charge was actually made on the personal card",
        )
        with self.assertRaises(ExpenseCorrectionError) as caught:
            prepare_expense_correction(capture.pk, **facts)
        self.assertIn("formally locked", str(caught.exception))
        self.assertEqual(ExpenseCorrection.objects.count(), 0)

    def test_personally_funded_card_reconciled_period_moves_to_needs_recheck(self):
        # The same account read refuses a lock and marks a reconciled period:
        # the prior review is preserved on the row, and the mark commits with
        # the posting rather than ahead of it.
        capture = self.review_capture(self.personal_card)
        reconciliation = self.reconcile(self.personal_card, RECONCILIATION_RECONCILED)
        facts = self.correction_facts(
            self.personal_card, classification="business", business_cents=10000,
            personal_cents=0, expense_ledger=self.other_category,
        )
        plan = prepare_expense_correction(capture.pk, **facts)
        self.assertEqual(plan.strategy, "reverse_and_replace")
        self.assertTrue(plan.needs_recheck)
        self.assertIn(self.personal_card.pk, [row.account_id for row in plan.reconciliations])

        # Periods moved under the shown preview: the stale confirm is refused,
        # and nothing it would have written — including the recheck mark — stands.
        self.reconcile(self.personal_card, RECONCILIATION_RECONCILED,
                       start=date(2026, 10, 13), end=date(2026, 10, 14))
        with self.assertRaises(ExpenseCorrectionError) as caught:
            confirm_expense_correction(
                capture.pk, **facts, actor="synthetic owner", expected_digest=plan.digest)
        self.assertIn("preview changed", str(caught.exception))
        reconciliation.refresh_from_db()
        self.assertEqual(reconciliation.status, RECONCILIATION_RECONCILED)
        self.assertEqual(reconciliation.prior_review, {})
        self.assertEqual(ExpenseCorrection.objects.count(), 0)
        self.assertEqual(
            JournalEntry.objects.filter(entry_type__in=("reversal", "correction")).count(), 0)

        current = prepare_expense_correction(capture.pk, **facts)
        correction = confirm_expense_correction(
            capture.pk, **facts, actor="synthetic owner", expected_digest=current.digest)
        self.assertEqual(correction.posting_record.entry.entry_type, "correction")
        reconciliation.refresh_from_db()
        self.assertEqual(reconciliation.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(reconciliation.prior_review["status"], RECONCILIATION_RECONCILED)
        self.assertEqual(reconciliation.prior_review["reviewed_by"], "synthetic owner")
        self.assertEqual(reconciliation.prior_review["note"], "synthetic prior review")

    def test_no_post_transition_marks_the_personally_funded_card_for_recheck(self):
        # Reclassifying a personally funded mixed purchase as wholly personal
        # reverses the posted entry with no replacement lines. The card still
        # carries no journal line, so its reconciled period must move here too.
        capture = self.review_capture(
            self.personal_card, business_cents=6000, personal_cents=4000)
        reconciliation = self.reconcile(self.personal_card, RECONCILIATION_RECONCILED)
        facts = self.correction_facts(
            self.personal_card, classification="personal", business_cents=0,
            personal_cents=10000, expense_ledger=None,
            reason="The purchase was wholly personal use",
        )
        plan = prepare_expense_correction(capture.pk, **facts)
        self.assertEqual(plan.strategy, "reverse_to_no_post")
        self.assertTrue(plan.needs_recheck)
        confirm_expense_correction(
            capture.pk, **facts, actor="synthetic owner", expected_digest=plan.digest)
        reconciliation.refresh_from_db()
        self.assertEqual(reconciliation.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(reconciliation.prior_review["status"], RECONCILIATION_RECONCILED)
        self.assertEqual(
            JournalEntry.objects.filter(entry_type="reversal").count(), 1)
        self.assertEqual(
            JournalEntry.objects.filter(entry_type="correction").count(), 0)

    def test_refund_on_or_before_a_verified_checkpoint_refused(self):
        # The expense stands on 2026-10-12; the owner then verifies a
        # checkpoint closing 2026-11-30. A refund dated inside that window is
        # history inside a verified balance and must go through backfill.
        capture = self.review_capture(self.bank)
        self.checkpoint(self.bank, closing_on=date(2026, 11, 30))
        facts = {
            "request_id": uuid4(), "destination_account_id": self.bank.pk,
            "received_on": date(2026, 11, 20), "amount_cents": 4000,
            "business_cents": 4000, "personal_cents": 0,
            "reason": "Vendor credited the returned item",
        }
        with self.assertRaises(ExpenseRefundError) as caught:
            prepare_expense_refund(capture.pk, **facts)
        self.assertIn("opening checkpoint", str(caught.exception))
        self.assertEqual(ExpenseRefund.objects.count(), 0)

    def test_refund_after_the_verified_checkpoint_still_posts(self):
        capture = self.review_capture(self.bank)
        self.checkpoint(self.bank, closing_on=date(2026, 11, 20))
        facts = {
            "request_id": uuid4(), "destination_account_id": self.bank.pk,
            "received_on": date(2026, 11, 25), "amount_cents": 4000,
            "business_cents": 4000, "personal_cents": 0,
            "reason": "Vendor credited the returned item",
        }
        plan = prepare_expense_refund(capture.pk, **facts)
        refund = confirm_expense_refund(
            capture.pk, **facts, actor="synthetic owner", expected_digest=plan.digest)
        self.assertEqual(
            set(refund.posting_record.entry.lines.values_list("account__code", "direction", "amount_cents")),
            {(f"FA-{self.bank.pk}", "debit", 4000), ("5000", "credit", 4000)},
        )


class RefundBoundaryTest(TestCase):
    """No-post refunds, destination refusals and refund staleness."""

    @classmethod
    def setUpTestData(cls):
        cls.personal_card = FinancialAccount.objects.create(
            name="Personal credit card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership=OWNERSHIP_PERSONAL,
        )
        cls.business_card = FinancialAccount.objects.create(
            name="Business credit card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership=OWNERSHIP_BUSINESS,
        )
        cls.eur_business = FinancialAccount.objects.create(
            name="Business euro card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership=OWNERSHIP_BUSINESS, currency="EUR",
        )
        ensure_chart()
        cls.category = LedgerAccount.objects.get(code="5000")

    def review_capture(self, account, *, business_cents=10000, personal_cents=0):
        capture, _created = capture_expense(
            new_capture_token(), date(2026, 10, 12), business_cents + personal_cents,
            vendor="Synthetic supplier", business_purpose="Equipment",
        )
        if personal_cents and business_cents:
            classification = "mixed"
        elif business_cents:
            classification = "business"
        else:
            classification = "personal"
        fields = {
            "classification": classification,
            "funding_account_id": account.pk,
            "expense_ledger_id": self.category.pk if business_cents else None,
            "business_cents": business_cents,
            "personal_cents": personal_cents,
        }
        plan = prepare_expense_review(capture.pk, **fields)
        confirm_expense_review(capture.pk, **fields, actor="synthetic owner", expected_digest=plan.digest)
        return capture

    def refund_facts(self, account, *, amount_cents=4000, business_cents=4000, personal_cents=0,
                     received_on=date(2026, 10, 14)):
        return {
            "request_id": uuid4(), "destination_account_id": account.pk,
            "received_on": received_on, "amount_cents": amount_cents,
            "business_cents": business_cents, "personal_cents": personal_cents,
            "reason": "Vendor credited the returned item",
        }

    def test_wholly_personal_no_post_refund_records_a_no_post_decision(self):
        capture = self.review_capture(self.personal_card, business_cents=0, personal_cents=10000)
        self.assertEqual(JournalEntry.objects.count(), 0)
        facts = self.refund_facts(
            self.personal_card, amount_cents=4000, business_cents=0, personal_cents=4000)
        plan = prepare_expense_refund(capture.pk, **facts)
        self.assertEqual(plan.lines, ())
        refund = confirm_expense_refund(
            capture.pk, **facts, actor="synthetic owner", expected_digest=plan.digest)
        self.assertIsNotNone(refund.posting_record_id)
        self.assertIsNone(refund.posting_record.entry)
        self.assertEqual(refund.posting_record.status, POSTING_STATUS_NO_POST)
        self.assertEqual(JournalEntry.objects.count(), 0)
        # Capacity is measured against the recorded personal cents even for a
        # no-post decision: $6,000 remains, $6,001 does not fit.
        more = self.refund_facts(
            self.personal_card, amount_cents=6000, business_cents=0, personal_cents=6000,
            received_on=date(2026, 10, 15))
        confirm_expense_refund(
            capture.pk, **more, actor="synthetic owner",
            expected_digest=prepare_expense_refund(capture.pk, **more).digest)
        self.assertEqual(ExpenseRefund.objects.count(), 2)
        over = self.refund_facts(
            self.personal_card, amount_cents=6001, business_cents=0, personal_cents=6001,
            received_on=date(2026, 10, 16))
        with self.assertRaises(ExpenseRefundError):
            prepare_expense_refund(capture.pk, **over)

    def test_cross_ownership_destination_refused(self):
        capture = self.review_capture(self.business_card)
        facts = self.refund_facts(self.personal_card)
        with self.assertRaises(ExpenseRefundError) as caught:
            prepare_expense_refund(capture.pk, **facts)
        self.assertIn("ownership", str(caught.exception))
        self.assertEqual(ExpenseRefund.objects.count(), 0)

    def test_wrong_destination_currency_refused(self):
        capture = self.review_capture(self.business_card)
        facts = self.refund_facts(self.eur_business)
        with self.assertRaises(ExpenseRefundError) as caught:
            prepare_expense_refund(capture.pk, **facts)
        self.assertIn("currency", str(caught.exception))
        self.assertEqual(ExpenseRefund.objects.count(), 0)

    def test_refund_preview_stale_after_a_correction_is_confirmed(self):
        capture = self.review_capture(self.business_card)
        facts = self.refund_facts(self.business_card)
        stale_digest = prepare_expense_refund(capture.pk, **facts).digest
        correction_fields = {
            "request_id": uuid4(), "classification": "business",
            "funding_account_id": self.business_card.pk,
            "expense_ledger_id": LedgerAccount.objects.get(code="5010").pk,
            "business_cents": 10000, "personal_cents": 0,
            "effective_date": date(2026, 10, 13),
            "reason": "Corrected the recorded expense category",
        }
        # Same recorded split, a new posted revision underneath the preview:
        # the refund's basis moved even though the business cents did not.
        correction_plan = prepare_expense_correction(capture.pk, **correction_fields)
        confirm_expense_correction(
            capture.pk, **correction_fields, actor="synthetic owner",
            expected_digest=correction_plan.digest)
        with self.assertRaises(ExpenseRefundError) as caught:
            confirm_expense_refund(
                capture.pk, **facts, actor="synthetic owner", expected_digest=stale_digest)
        self.assertIn("preview changed", str(caught.exception))
        self.assertEqual(ExpenseRefund.objects.count(), 0)


class RecordedHistoryImmutabilityTest(TestCase):
    """Recorded refunds and corrections are immutable rows."""

    @classmethod
    def setUpTestData(cls):
        cls.card = FinancialAccount.objects.create(
            name="Business credit card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership=OWNERSHIP_BUSINESS,
        )
        ensure_chart()
        cls.category = LedgerAccount.objects.get(code="5000")
        cls.other_category = LedgerAccount.objects.get(code="5010")

    def setUp(self):
        capture, _created = capture_expense(
            new_capture_token(), date(2026, 10, 12), 10000,
            vendor="Synthetic supplier", business_purpose="Equipment",
        )
        self.capture = capture
        fields = {
            "classification": "business", "funding_account_id": self.card.pk,
            "expense_ledger_id": self.category.pk, "business_cents": 10000,
            "personal_cents": 0,
        }
        plan = prepare_expense_review(capture.pk, **fields)
        confirm_expense_review(capture.pk, **fields, actor="synthetic owner", expected_digest=plan.digest)

    def test_recorded_refund_row_is_immutable(self):
        facts = {
            "request_id": uuid4(), "destination_account_id": self.card.pk,
            "received_on": date(2026, 10, 14), "amount_cents": 5000,
            "business_cents": 5000, "personal_cents": 0,
            "reason": "Vendor credited the returned item",
        }
        plan = prepare_expense_refund(self.capture.pk, **facts)
        refund = confirm_expense_refund(
            self.capture.pk, **facts, actor="synthetic owner", expected_digest=plan.digest)
        refund.amount_cents = 5001
        with self.assertRaises(ExpenseRefundImmutableError):
            refund.save()
        with self.assertRaises(ExpenseRefundImmutableError):
            refund.delete()
        with self.assertRaises(ExpenseRefundImmutableError):
            ExpenseRefund.objects.filter(pk=refund.pk).delete()

    def test_recorded_correction_row_is_immutable(self):
        fields = {
            "request_id": uuid4(), "classification": "business",
            "funding_account_id": self.card.pk, "expense_ledger_id": self.other_category.pk,
            "business_cents": 10000, "personal_cents": 0,
            "effective_date": date(2026, 10, 12), "reason": "Corrected the recorded category",
        }
        plan = prepare_expense_correction(self.capture.pk, **fields)
        correction = confirm_expense_correction(
            self.capture.pk, **fields, actor="synthetic owner", expected_digest=plan.digest)
        correction.business_cents = 9999
        with self.assertRaises(ExpenseCorrectionImmutableError):
            correction.save()
        with self.assertRaises(ExpenseCorrectionImmutableError):
            correction.delete()
        with self.assertRaises(ExpenseCorrectionImmutableError):
            ExpenseCorrection.objects.filter(pk=correction.pk).delete()
