"""M4-003 C2b tests: the actual funded correction reaches the ledger.

Controlling documents: M4_EXECUTION_PLAN.md C2b ("keep the original 400 receipt
when an invoice becomes 300: revenue 300, cash 400, credit 100");
M4_004_TICKET.md example (original $400 receipt stays; reducing the paid invoice
to $300 creates Dr Revenue 100 / Cr Client Credits 100; the later actual refund
is a separate event); M0_ACCOUNTING_CONTRACT.md row 35; M0_POSTING_RULES.md
invariant 1 (the receipt posts once, the correction is a linked adjustment that
never reverses real bank history).

The fixture is the accepted M3 funded-correction workflow (tests_m3_004 helpers)
driven by a C1a owner-reviewed receipt (tests_m4_003_c2a_refund shape): a $400
receipt fully applied to a fully funded $400 invoice, corrected down to $300
through a linked replacement. The operational side already works in M3; C2b
gives the freed $100 its ledger counterpart from explicitly reviewed facts,
inside the same atomic confirmation.

Covered here: normal posting, unreviewed and mismatched reviews (no posting,
Needs Review evidence), exact mixed splits, income the chain never credited or
already gave back, replay, changed funding facts, a second correction on the
current chain, refund of the freed credit (business and personal funding),
application of the freed credit to a later invoice, personally funded receipts,
foreign currency, reconciled and formally locked periods, a concurrent
confirmation under WAL, and the guided route a real owner would use.
"""

import datetime
import re
import threading

from django.db import connections
from django.test import TestCase, TransactionTestCase

from core import funds
from core import funded_corrections
from core import ledger
from core import ledger_corrections as lc
from core import ledger_mapping as lm
from core import payments
from core import receipt_review as rr
from core.models import (
    APPLICATION_APPLIED,
    APPLICATION_REVERSED,
    CLIENT_PAYMENT_RECEIVED,
    Client,
    ClientPayment,
    CorrectionCredit,
    CorrectionCreditReview,
    FUNDING_KIND_DIRECT,
    FUNDED_CORRECTION_CONFIRMED,
    FUNDED_CORRECTION_MODE_REPLACEMENT,
    FUNDED_CORRECTION_MODE_SAME_NUMBER,
    FUNDED_CORRECTION_OPEN,
    INVOICE_STATUS_FINALIZED,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    PaymentApplication,
    PaymentCorrection,
    PeriodImpact,
    POSTING_STATUS_POSTED,
    PostingRecord,
    RECONCILIATION_LOCKED,
    RECONCILIATION_NEEDS_RECHECK,
    RECONCILIATION_RECONCILED,
    StatementReconciliation,
)
from .corrections import record_retraction
from .finalize import finalize_invoice, mark_submitted
from .invoice_documents import build_snapshot
from .tests_clock import pinned_book_clock
from .tests_m3_004 import (
    _confirm_replacement,
    _finalize,
    _make_base,
    _owner,
    _set_draft_hours,
)

REVENUE = "4000"
REIMBURSEMENT = "4100"
CREDITS = "2100"
OWNER_CONTRIBUTIONS = "3100"
OWNER_DRAWS = "3200"
MARCH = datetime.date(2026, 3, 1)
RETRACTION = datetime.datetime(2026, 3, 25, tzinfo=datetime.timezone.utc)
SERVICE_ONLY = {
    "service_cents": 40000,
    "reimbursement_cents": 0,
    "credit_cents": 0,
    "advance_cents": 0,
}


class FundedCorrectionPostingFixture:
    """A fully funded, fully reviewed $400 invoice plus the guided reduction path.

    The receipt is reviewed as $400 service income, so the ledger already holds
    Dr Business Checking 400 / Cr Service Revenue 400 before the correction; a
    reduction to $300 must reduce revenue by 100 and recognize a 100 client
    credit without touching cash.

    Subclasses state the receipt's real destination account, currency and
    reviewed components before setUp builds them, so each class describes one
    funding provenance rather than patching a half-built fixture afterwards.
    """

    receipt_components = SERVICE_ONLY
    receipt_account_attr = "account"
    receipt_currency = "USD"
    review_receipt = True
    invoice_submit = True

    def setUp(self):
        super().setUp()
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        ledger.ensure_chart()
        self.bank_code = LedgerAccount.objects.get(source_account=self.account).code
        self.invoice = _finalize(
            self.client_obj, self.engagement,
            datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "4",  # $400
            submit=self.invoice_submit,
        )
        self.payment = self._build_receipt(40000, "req-c2b-400")
        self.app = payments.apply_payment(
            self.payment,
            [{"invoice": self.invoice, "amount_cents": 40000,
              "effective_date": datetime.date(2026, 3, 20)}],
            actor="owner",
        )[0]

    def _build_receipt(self, amount_cents, request_id, account=None, currency=None):
        """A received receipt, reviewed through the accepted C1a seam when asked."""
        payment = ClientPayment.objects.create(
            client=self.client_obj,
            request_id=request_id,
            amount_cents=amount_cents,
            currency=currency or self.receipt_currency,
            status=CLIENT_PAYMENT_RECEIVED,
            received_on=MARCH,
            destination_account=account or getattr(self, self.receipt_account_attr),
            recorded_by="owner",
        )
        if self.review_receipt:
            comps = dict(self.receipt_components)
            plan = rr.prepare_receipt_review(payment, comps)
            rr.confirm_receipt_review(
                payment, comps,
                actor="owner", reason="reviewed receipt",
                expected_signature=plan.signature, reviewed_on=MARCH,
            )
        return payment

    # ledger readers ---------------------------------------------------------
    def _code(self, account_id):
        return LedgerAccount.objects.get(pk=account_id).code

    def _lines(self, entry_id):
        return sorted(
            (self._code(l.account_id), l.direction, l.amount_cents)
            for l in JournalLine.objects.filter(entry_id=entry_id)
        )

    def _total(self, code, direction):
        return sum(
            l.amount_cents
            for l in JournalLine.objects.filter(account__code=code, direction=direction)
        )

    def _net(self, code):
        return self._total(code, "credit") - self._total(code, "debit")

    def _revenue_net(self):
        return self._net(REVENUE)

    def _credit_net(self):
        return self._net(CREDITS)

    def _cash_in(self, code=None):
        """Net money this account actually moved in: debits minus credits."""
        code = code or self.bank_code
        return self._total(code, "debit") - self._total(code, "credit")

    def _receipt_chain(self):
        return list(PostingRecord.objects.filter(
            event_key=lm.derived_receipt_event_key(self.payment.pk)
        ).order_by("revision"))

    def _expect_ok(self, entry_id, expected):
        self.assertEqual(self._lines(entry_id), sorted(expected))

    def _needs_review_notes(self, payment=None):
        return list(PaymentCorrection.objects.filter(
            payment=payment or self.payment, field="correction.credit.ledger"
        ))

    def _adjustment(self, target_entry_id):
        return JournalEntry.objects.filter(
            replaces_id=target_entry_id, entry_type="correction"
        ).first()

    # the guided correction --------------------------------------------------
    def _prepare_correction(self, corrected_hours, *, tag="a"):
        """Open and fully stage a funded correction, without confirming it.

        A corrected invoice that must itself be corrected again has to be issued
        like any other invoice first (issue -> submit -> retract), so the
        retraction evidence stays chronologically valid.
        """
        self.invoice.refresh_from_db()
        if self.invoice.status == INVOICE_STATUS_FINALIZED:
            with pinned_book_clock():
                mark_submitted(self.invoice, f"BILL-{self.invoice.pk}")
        record_retraction(self.invoice, RETRACTION, "BILL-RETRACT")
        proposal = funded_corrections.propose_funded_correction(
            self.invoice, mode=FUNDED_CORRECTION_MODE_REPLACEMENT,
            reason="Overbilled hours.", actor="owner",
            request_id=f"req-c2b-prop-{tag}",
        )
        _set_draft_hours(proposal.replacement, corrected_hours)
        with pinned_book_clock():
            finalize_invoice(proposal.replacement, datetime.date(2026, 4, 1))
        return proposal

    def _reduce_to(self, corrected_hours, *, review=None, tag="a"):
        """Drive the accepted M3 funded-correction workflow to a new total."""
        proposal = self._prepare_correction(corrected_hours, tag=tag)
        if review is not None:
            funded_corrections.review_correction_credit(
                proposal, self.payment,
                service_cents=review.get("service_cents", 0),
                reimbursement_cents=review.get("reimbursement_cents", 0),
                actor="owner",
                reason="Freed funds were reviewed income.",
            )
        return proposal, _confirm_replacement(proposal)

    def _corrected_again(self, corrected_hours, review, *, tag):
        """Correct the corrected invoice, then return its proposal and result."""
        proposal = self._prepare_correction(corrected_hours, tag=tag)
        funded_corrections.review_correction_credit(
            proposal, self.payment,
            service_cents=review.get("service_cents", 0),
            reimbursement_cents=review.get("reimbursement_cents", 0),
            actor="owner", reason="Freed funds were reviewed income.",
        )
        return proposal, _confirm_replacement(proposal)


class ReviewedFundedCorrectionPostingTest(FundedCorrectionPostingFixture, TestCase):
    """The $400 -> $300 paid-invoice reduction posts Dr Revenue 100 / Cr Client
    Credits 100 as a linked adjustment on the receipt's posting chain, while the
    $400 cash movement stays exactly as originally posted."""

    def test_reduction_posts_linked_adjustment_and_keeps_cash(self):
        proposal, result = self._reduce_to("3", review={"service_cents": 10000})

        # --- operational side (accepted M3 behavior stays intact) -----------
        self.assertEqual(result["corrected_total_cents"], 30000)
        self.assertEqual(result["applied_cents"], 30000)
        self.assertEqual(result["excess_cents"], 10000)
        credit = CorrectionCredit.objects.get(payment=self.payment)
        self.assertEqual((credit.amount_cents, credit.remaining_cents), (10000, 10000))
        self.app.refresh_from_db()
        self.assertEqual(self.app.status, APPLICATION_REVERSED)
        new_app = PaymentApplication.objects.get(
            invoice=proposal.replacement, status=APPLICATION_APPLIED
        )
        self.assertEqual(new_app.amount_cents, 30000)
        self.assertEqual(new_app.funding_kind, FUNDING_KIND_DIRECT)

        # --- ledger side (C2b) -----------------------------------------------
        chain = self._receipt_chain()
        self.assertGreaterEqual(
            len(chain), 2,
            "the confirmed funded correction must add a linked ledger adjustment "
            "to the reviewed receipt's posting chain (M0_ACCOUNTING_CONTRACT row 35)",
        )
        original = chain[0]
        self.assertEqual(original.status, POSTING_STATUS_POSTED)
        self._expect_ok(original.entry_id, [
            (self.bank_code, "debit", 40000),
            (REVENUE, "credit", 40000),
        ])

        adjustment = self._adjustment(original.entry_id)
        self.assertIsNotNone(
            adjustment,
            "the paid-invoice reduction must post a linked adjustment "
            "(entry_type correction) against the current receipt revision, "
            "not reverse the real bank history",
        )
        self._expect_ok(adjustment.pk, [
            (REVENUE, "debit", 10000),
            (CREDITS, "credit", 10000),
        ])

        # Cash in once ($400), never out; revenue restated to $300; $100 credit.
        self.assertEqual(self._total(self.bank_code, "debit"), 40000)
        self.assertEqual(self._total(self.bank_code, "credit"), 0)
        self.assertEqual(self._revenue_net(), 30000)
        self.assertEqual(self._credit_net(), 10000)
        self.assertFalse(
            JournalEntry.objects.filter(reverses_id=original.entry_id).exists(),
            "the real $400 receipt posting is never reversed by a reduction",
        )
        # The credit carries its backing journal fact, so later gates can trust it.
        credit.refresh_from_db()
        self.assertEqual(credit.ledger_entry_id, adjustment.pk)

    def test_reviewed_facts_are_recorded_before_confirming(self):
        proposal = self._prepare_correction("3")
        self.assertEqual(
            funded_corrections.expected_freed_cents(proposal, self.payment), 10000,
            "the review screen must state the exact amount the confirmation frees",
        )
        funded_corrections.review_correction_credit(
            proposal, self.payment, service_cents=10000,
            actor="owner", reason="Freed funds were reviewed service income.",
        )
        self.assertEqual(CorrectionCreditReview.objects.count(), 1)
        self.assertEqual(
            JournalEntry.objects.count(), 1,
            "recording a review is an input, never a posting",
        )
        self.assertEqual(CorrectionCredit.objects.count(), 0)

    def test_unreviewed_freed_credit_posts_nothing_and_stays_needs_review(self):
        _, result = self._reduce_to("3", review=None)

        self.assertEqual(result["excess_cents"], 10000)
        credit = CorrectionCredit.objects.get(payment=self.payment)
        self.assertIsNone(
            credit.ledger_entry_id,
            "an unreviewed freed credit has no ledger counterpart (AGENTS.md rule 6)",
        )
        self.assertEqual(len(self._receipt_chain()), 1)
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(self._revenue_net(), 40000)
        self.assertEqual(self._credit_net(), 0)
        notes = self._needs_review_notes()
        self.assertEqual(len(notes), 1, "the Needs Review state is durable evidence")
        self.assertIn("never reviewed", notes[0].reason)

    def test_mismatched_reviewed_split_posts_nothing(self):
        # The owner states $90, but the correction frees $100: no inference fills
        # the gap, so nothing posts (OPEN M4-PAY-001).
        _, _ = self._reduce_to("3", review={"service_cents": 9000})

        credit = CorrectionCredit.objects.get(payment=self.payment)
        self.assertIsNone(credit.ledger_entry_id)
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(self._credit_net(), 0)
        notes = self._needs_review_notes()
        self.assertEqual(len(notes), 1)
        self.assertIn("9000", notes[0].reason)
        self.assertIn("10000", notes[0].reason)

    def test_review_cannot_debit_income_the_chain_never_credited(self):
        # This receipt was reviewed as pure service income. Stating the freed
        # $100 as a client reimbursement would debit an account the ledger never
        # credited on this chain, so it is refused with Needs Review evidence.
        _, _ = self._reduce_to("3", review={"reimbursement_cents": 10000})

        credit = CorrectionCredit.objects.get(payment=self.payment)
        self.assertIsNone(credit.ledger_entry_id)
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(self._net(REIMBURSEMENT), 0)
        self.assertEqual(self._credit_net(), 0)
        notes = self._needs_review_notes()
        self.assertEqual(len(notes), 1)
        self.assertIn("does not hold enough reviewed income", notes[0].reason)

    def test_confirmation_replay_posts_once(self):
        proposal, _ = self._reduce_to("3", review={"service_cents": 10000})
        before = (JournalEntry.objects.count(), len(self._receipt_chain()))

        again = _confirm_replacement(proposal)

        self.assertEqual(again["excess_cents"], 10000)
        self.assertEqual(
            (JournalEntry.objects.count(), len(self._receipt_chain())), before,
            "a replayed confirmation posts nothing a second time",
        )
        self.assertEqual(CorrectionCredit.objects.filter(payment=self.payment).count(), 1)
        self.assertEqual(CorrectionCreditReview.objects.count(), 1)

    def test_changed_funding_facts_are_rejected_before_any_posting(self):
        proposal = self._prepare_correction("3")
        funded_corrections.review_correction_credit(
            proposal, self.payment, service_cents=10000,
            actor="owner", reason="reviewed",
        )
        # Another action removes the funding this proposal was reviewed against,
        # so the reviewed facts no longer describe the current money.
        payments.reverse_application(self.app, "applied to the wrong invoice", actor="owner")

        with self.assertRaises(funded_corrections.StaleCorrectionError):
            _confirm_replacement(proposal)

        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(CorrectionCredit.objects.count(), 0)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, FUNDED_CORRECTION_OPEN)

    def test_a_second_correction_adjusts_the_current_revision(self):
        first, _ = self._reduce_to("3", review={"service_cents": 10000})
        chain = self._receipt_chain()
        first_adjustment = self._adjustment(chain[0].entry_id)

        # Correct the corrected invoice ($300 -> $200). The new adjustment must
        # link against the chain as it now stands, not against revision 1.
        self.invoice = first.replacement
        second, _ = self._corrected_again("2", {"service_cents": 10000}, tag="b")

        chain = self._receipt_chain()
        self.assertEqual(len(chain), 3, "the chain is revision 1, adjustment, adjustment")
        second_adjustment = self._adjustment(first_adjustment.pk)
        self.assertIsNotNone(
            second_adjustment,
            "the second reduction links against the current chain head",
        )
        self._expect_ok(second_adjustment.pk, [
            (REVENUE, "debit", 10000),
            (CREDITS, "credit", 10000),
        ])
        self.assertEqual(self._total(self.bank_code, "debit"), 40000)
        self.assertEqual(self._total(self.bank_code, "credit"), 0)
        self.assertEqual(self._revenue_net(), 20000)
        self.assertEqual(self._credit_net(), 20000)
        self.assertEqual(CorrectionCredit.objects.filter(payment=self.payment).count(), 2)
        self.assertEqual(
            CorrectionCredit.objects.filter(ledger_entry__isnull=True).count(), 0,
            "both freed credits carry their own reviewed backing",
        )
        self.assertFalse(JournalEntry.objects.filter(reverses_id=chain[0].entry_id).exists())
        self.assertEqual(
            PaymentApplication.objects.filter(
                invoice=second.replacement, status=APPLICATION_APPLIED,
            ).count(), 1,
            "the twice-corrected invoice is funded exactly once",
        )


class MixedComponentCorrectionTest(FundedCorrectionPostingFixture, TestCase):
    """An exact reviewed mix posts each income line, and a later reduction can
    only debit what that chain still holds."""

    receipt_components = {
        "service_cents": 30000,
        "reimbursement_cents": 10000,
        "credit_cents": 0,
        "advance_cents": 0,
    }

    def test_exact_mixed_review_posts_each_income_line(self):
        _, _ = self._reduce_to("3", review={
            "service_cents": 6000, "reimbursement_cents": 4000,
        })

        original = self._receipt_chain()[0]
        self._expect_ok(original.entry_id, [
            (self.bank_code, "debit", 40000),
            (REVENUE, "credit", 30000),
            (REIMBURSEMENT, "credit", 10000),
        ])
        adjustment = self._adjustment(original.entry_id)
        self._expect_ok(adjustment.pk, [
            (REVENUE, "debit", 6000),
            (REIMBURSEMENT, "debit", 4000),
            (CREDITS, "credit", 10000),
        ])
        self.assertEqual(self._revenue_net(), 24000)
        self.assertEqual(self._net(REIMBURSEMENT), 6000)
        self.assertEqual(self._credit_net(), 10000)
        self.assertEqual(self._total(self.bank_code, "credit"), 0)

    def test_later_reduction_cannot_debit_an_exhausted_income_account(self):
        first, _ = self._reduce_to("3", review={"reimbursement_cents": 10000})
        # The chain's $100 reimbursement credit is now fully given back; the next
        # $100 must come from the service income the chain still holds.
        self.invoice = first.replacement
        second, _ = self._corrected_again("2", {"service_cents": 10000}, tag="b")
        self.assertEqual(self._revenue_net(), 20000)
        self.assertEqual(self._net(REIMBURSEMENT), 0)
        self.assertEqual(self._credit_net(), 20000)

        # A third reduction may not debit the exhausted reimbursement account.
        self.invoice = second.replacement
        proposal, _ = self._corrected_again(
            "1", {"reimbursement_cents": 10000}, tag="c",
        )

        self.assertEqual(
            JournalEntry.objects.count(), 3,
            "the exhausted reimbursement account must not be debited again",
        )
        self.assertEqual(self._net(REIMBURSEMENT), 0)
        self.assertEqual(self._credit_net(), 20000)
        self.assertEqual(len(self._needs_review_notes()), 1)
        self.assertIn("does not hold enough reviewed income", self._needs_review_notes()[0].reason)
        credit = CorrectionCredit.objects.get(proposal=proposal)
        self.assertIsNone(credit.ledger_entry_id)


class CorrectionCreditReviewGuardTest(FundedCorrectionPostingFixture, TestCase):
    """The reviewed input refuses anything that would post from an ambiguous or
    wrong source (AGENTS.md rules 4 and 6)."""

    def _open_proposal(self):
        return self._prepare_correction("3")

    def test_review_after_confirmation_is_fixed_evidence(self):
        proposal, _ = self._reduce_to("3", review={"service_cents": 10000})

        with self.assertRaises(funded_corrections.FundedCorrectionError):
            funded_corrections.review_correction_credit(
                proposal, self.payment, service_cents=5000,
                actor="owner", reason="changed my mind",
            )
        review = CorrectionCreditReview.objects.get(proposal=proposal)
        self.assertEqual(review.service_cents, 10000)

    def test_review_for_another_clients_receipt_is_refused(self):
        proposal = self._open_proposal()
        other_client = Client.objects.create(name="Other Co")
        foreign = ClientPayment.objects.create(
            client=other_client, request_id="req-c2b-foreign", amount_cents=40000,
            status=CLIENT_PAYMENT_RECEIVED, received_on=MARCH,
            destination_account=self.account, recorded_by="owner",
        )
        with self.assertRaises(funded_corrections.FundedCorrectionError):
            funded_corrections.review_correction_credit(
                proposal, foreign, service_cents=10000, actor="owner", reason="wrong client",
            )
        self.assertEqual(CorrectionCreditReview.objects.count(), 0)

    def test_review_for_a_receipt_that_funds_nothing_is_refused(self):
        proposal = self._open_proposal()
        idle = ClientPayment.objects.create(
            client=self.client_obj, request_id="req-c2b-idle", amount_cents=40000,
            status=CLIENT_PAYMENT_RECEIVED, received_on=MARCH,
            destination_account=self.account, recorded_by="owner",
        )
        with self.assertRaises(funded_corrections.FundedCorrectionError):
            funded_corrections.review_correction_credit(
                proposal, idle, service_cents=10000, actor="owner", reason="funds nothing",
            )
        self.assertEqual(CorrectionCreditReview.objects.count(), 0)

    def test_review_must_state_at_least_one_amount(self):
        proposal = self._open_proposal()
        with self.assertRaises(funded_corrections.FundedCorrectionError):
            funded_corrections.review_correction_credit(
                proposal, self.payment, service_cents=0, reimbursement_cents=0,
                actor="owner", reason="no numbers",
            )

    def test_review_refuses_fractional_cents_and_negative_amounts(self):
        proposal = self._open_proposal()
        for bad in ("100.5", -10000, 1.5):
            with self.assertRaises(funded_corrections.FundedCorrectionError):
                funded_corrections.review_correction_credit(
                    proposal, self.payment, service_cents=bad,
                    actor="owner", reason="bad money",
                )
        self.assertEqual(CorrectionCreditReview.objects.count(), 0)

    def test_review_requires_actor_and_reason(self):
        proposal = self._open_proposal()
        with self.assertRaises(funded_corrections.FundedCorrectionError):
            funded_corrections.review_correction_credit(
                proposal, self.payment, service_cents=10000, actor="", reason="no actor",
            )
        with self.assertRaises(funded_corrections.FundedCorrectionError):
            funded_corrections.review_correction_credit(
                proposal, self.payment, service_cents=10000, actor="owner", reason="   ",
            )
        self.assertEqual(CorrectionCreditReview.objects.count(), 0)

    def test_re_review_replaces_the_owners_own_unconfirmed_input(self):
        proposal = self._open_proposal()
        funded_corrections.review_correction_credit(
            proposal, self.payment, service_cents=7000, reimbursement_cents=3000,
            actor="owner", reason="first guess",
        )
        funded_corrections.review_correction_credit(
            proposal, self.payment, service_cents=10000,
            actor="owner", reason="corrected my own input",
        )
        self.assertEqual(CorrectionCreditReview.objects.count(), 1)
        review = CorrectionCreditReview.objects.get(proposal=proposal)
        self.assertEqual((review.service_cents, review.reimbursement_cents), (10000, 0))

        _confirm_replacement(proposal)
        credit = CorrectionCredit.objects.get(payment=self.payment)
        self.assertIsNotNone(credit.ledger_entry_id, "the final reviewed facts are what post")
        self.assertEqual(self._revenue_net(), 30000)


class FundedCorrectionRefundPostingTest(FundedCorrectionPostingFixture, TestCase):
    """The later actual refund of the freed credit is its own economic event:
    Dr Client Credits / Cr the account that really paid it."""

    def _refunded_credit(self):
        _, _ = self._reduce_to("3", review={"service_cents": 10000})
        return CorrectionCredit.objects.get(payment=self.payment)

    def test_business_refund_of_the_freed_credit_posts_cash_out(self):
        credit = self._refunded_credit()
        intent = funds.create_refund_intent(
            self.client_obj, self.payment, 10000,
            request_id="req-c2b-intent", correction_credit=credit,
            intended_source_account=self.account, note="client overpaid", actor="owner",
        )
        refund = funds.confirm_refund(
            intent, self.account, datetime.date(2026, 5, 1),
            request_id="req-c2b-refund", evidence_note="wire confirmation", actor="owner",
        )

        posting = PostingRecord.objects.get(event_key=lm.derived_refund_event_key(refund.pk))
        self._expect_ok(posting.entry_id, [
            (CREDITS, "debit", 10000),
            (self.bank_code, "credit", 10000),
        ])
        self.assertEqual(self._total(self.bank_code, "debit"), 40000)
        self.assertEqual(self._total(self.bank_code, "credit"), 10000)
        self.assertEqual(self._revenue_net(), 30000, "the refund never reduces revenue again")
        self.assertEqual(self._credit_net(), 0)
        credit.refresh_from_db()
        self.assertEqual(credit.remaining_cents, 0)
        self.assertEqual(self._net(OWNER_CONTRIBUTIONS), 0)

    def test_personal_account_refund_posts_owner_contribution(self):
        credit = self._refunded_credit()
        intent = funds.create_refund_intent(
            self.client_obj, self.payment, 10000,
            request_id="req-c2b-intent-p", correction_credit=credit,
            intended_source_account=self.personal, note="paid from personal", actor="owner",
        )
        refund = funds.confirm_refund(
            intent, self.personal, datetime.date(2026, 5, 1),
            request_id="req-c2b-refund-p", evidence_note="personal card", actor="owner",
        )

        posting = PostingRecord.objects.get(event_key=lm.derived_refund_event_key(refund.pk))
        self._expect_ok(posting.entry_id, [
            (CREDITS, "debit", 10000),
            (OWNER_CONTRIBUTIONS, "credit", 10000),
        ])
        self.assertEqual(self._total(self.bank_code, "credit"), 0)
        self.assertEqual(self._credit_net(), 0)

    def test_unbacked_credit_refund_posts_nothing(self):
        # A credit whose freed funds were never reviewed has no Client Credits
        # balance in the ledger, so refunding it stays operational-only.
        _, _ = self._reduce_to("3", review=None)
        credit = CorrectionCredit.objects.get(payment=self.payment)
        intent = funds.create_refund_intent(
            self.client_obj, self.payment, 10000,
            request_id="req-c2b-intent-u", correction_credit=credit,
            intended_source_account=self.account, note="client overpaid", actor="owner",
        )
        funds.confirm_refund(
            intent, self.account, datetime.date(2026, 5, 1),
            request_id="req-c2b-refund-u", evidence_note="wire", actor="owner",
        )

        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(self._total(self.bank_code, "credit"), 0)
        self.assertEqual(self._credit_net(), 0)
        credit.refresh_from_db()
        self.assertEqual(credit.remaining_cents, 0)

    def test_reversing_the_refund_recognizes_the_credit_again(self):
        credit = self._refunded_credit()
        intent = funds.create_refund_intent(
            self.client_obj, self.payment, 10000,
            request_id="req-c2b-intent-r", correction_credit=credit,
            intended_source_account=self.account, note="client overpaid", actor="owner",
        )
        refund = funds.confirm_refund(
            intent, self.account, datetime.date(2026, 5, 1),
            request_id="req-c2b-refund-r", evidence_note="wire", actor="owner",
        )
        funds.reverse_refund(refund, reason="wire bounced", actor="owner")

        self.assertEqual(self._credit_net(), 10000, "the credit is recognized again")
        self.assertEqual(self._cash_in(), 40000, "the real cash movement is still $400 in")
        self.assertEqual(self._revenue_net(), 30000)
        credit.refresh_from_db()
        self.assertEqual(credit.remaining_cents, 10000)


class FundedCorrectionCreditApplicationTest(FundedCorrectionPostingFixture, TestCase):
    """Applying the freed credit to a later invoice recognizes the reviewed
    income and reduces Client Credits, with no new cash movement."""

    def _later_invoice(self):
        return _finalize(
            self.client_obj, self.engagement,
            datetime.date(2026, 4, 6), datetime.date(2026, 4, 20), "1",  # $100
        )

    def test_backed_credit_applied_to_a_later_invoice_posts_no_cash(self):
        _, _ = self._reduce_to("3", review={"service_cents": 10000})
        credit = CorrectionCredit.objects.get(payment=self.payment)
        invoice = self._later_invoice()

        application = payments.apply_payment(
            self.payment,
            [{"invoice": invoice, "amount_cents": 10000,
              "effective_date": datetime.date(2026, 5, 2), "source_credit": credit,
              "service_cents": 10000, "reimbursement_cents": 0}],
            actor="owner",
        )[0]

        posting = PostingRecord.objects.get(
            event_key=lm.derived_application_event_key(application.pk)
        )
        self._expect_ok(posting.entry_id, [
            (CREDITS, "debit", 10000),
            (REVENUE, "credit", 10000),
        ])
        self.assertEqual(self._total(self.bank_code, "debit"), 40000)
        self.assertEqual(self._total(self.bank_code, "credit"), 0)
        self.assertEqual(self._revenue_net(), 40000, "30000 corrected + 10000 applied")
        self.assertEqual(self._credit_net(), 0)
        credit.refresh_from_db()
        self.assertEqual(credit.remaining_cents, 0)

    def test_unbacked_credit_application_stays_operational(self):
        _, _ = self._reduce_to("3", review=None)
        credit = CorrectionCredit.objects.get(payment=self.payment)
        invoice = self._later_invoice()

        payments.apply_payment(
            self.payment,
            [{"invoice": invoice, "amount_cents": 10000,
              "effective_date": datetime.date(2026, 5, 2), "source_credit": credit,
              "service_cents": 10000, "reimbursement_cents": 0}],
            actor="owner",
        )

        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(self._credit_net(), 0)
        self.assertEqual(self._revenue_net(), 40000)


class PersonalDestinationCorrectionTest(FundedCorrectionPostingFixture, TestCase):
    """Money the owner funded personally still restates revenue and recognizes
    the credit, without inventing a business cash movement."""

    receipt_account_attr = "personal"

    def test_personal_receipt_chain_adjusts_without_business_cash(self):
        original = self._receipt_chain()[0]
        self._expect_ok(original.entry_id, [
            (OWNER_DRAWS, "debit", 40000),
            (REVENUE, "credit", 40000),
        ])

        _, _ = self._reduce_to("3", review={"service_cents": 10000})

        adjustment = self._adjustment(original.entry_id)
        self._expect_ok(adjustment.pk, [
            (REVENUE, "debit", 10000),
            (CREDITS, "credit", 10000),
        ])
        self.assertEqual(self._total(self.bank_code, "debit"), 0)
        self.assertEqual(self._total(self.bank_code, "credit"), 0)
        self.assertEqual(
            self._total(OWNER_DRAWS, "debit") - self._total(OWNER_DRAWS, "credit"),
            40000, "the personal funding stays a $400 owner draw",
        )
        self.assertEqual(self._revenue_net(), 30000)
        self.assertEqual(self._credit_net(), 10000)

        credit = CorrectionCredit.objects.get(payment=self.payment)
        intent = funds.create_refund_intent(
            self.client_obj, self.payment, 10000,
            request_id="req-c2b-intent-pp", correction_credit=credit,
            intended_source_account=self.personal, note="refunded personally", actor="owner",
        )
        refund = funds.confirm_refund(
            intent, self.personal, datetime.date(2026, 5, 1),
            request_id="req-c2b-refund-pp", evidence_note="personal account", actor="owner",
        )
        posting = PostingRecord.objects.get(event_key=lm.derived_refund_event_key(refund.pk))
        self._expect_ok(posting.entry_id, [
            (CREDITS, "debit", 10000),
            (OWNER_CONTRIBUTIONS, "credit", 10000),
        ])
        self.assertEqual(self._net(OWNER_DRAWS), -40000, "the draw balance is unchanged")
        self.assertEqual(self._net(OWNER_CONTRIBUTIONS), 10000, "the personal refund is a contribution")
        self.assertEqual(self._total(self.bank_code, "credit"), 0)


class SameNumberCorrectionPostingTest(FundedCorrectionPostingFixture, TestCase):
    """The same-number flow (an unsent invoice re-finalized in place) posts the
    same linked adjustment: C2b covers both accepted funded-correction flows."""

    invoice_submit = False

    def _propose_same_number(self, hours, *, tag):
        snapshot = build_snapshot(self.invoice)
        snapshot["service_lines"][0]["segments"][0]["hours"] = hours
        return funded_corrections.propose_funded_correction(
            self.invoice, mode=FUNDED_CORRECTION_MODE_SAME_NUMBER,
            reason=f"Reduce to ${int(hours) * 100}.", actor="owner",
            proposed_snapshot=snapshot, request_id=f"req-c2b-same-{tag}",
        )

    def test_same_number_reduction_posts_the_linked_adjustment(self):
        proposal = self._propose_same_number("3", tag="a")
        self.assertEqual(
            funded_corrections.expected_freed_cents(proposal, self.payment), 10000,
            "the review screen states what a same-number confirmation frees",
        )
        funded_corrections.review_correction_credit(
            proposal, self.payment, service_cents=10000,
            actor="owner", reason="Freed funds were reviewed service income.",
        )
        # C2b stale-review gate: once a reviewed composition exists, the
        # confirmation must carry the preview identity that included it.
        result = funded_corrections.confirm_funded_correction(
            proposal, actor="owner",
            preview_signature=funded_corrections.same_number_preview_signature(proposal),
        )

        self.assertEqual(result["corrected_total_cents"], 30000)
        self.assertEqual(result["excess_cents"], 10000)
        original = self._receipt_chain()[0]
        adjustment = self._adjustment(original.entry_id)
        self.assertIsNotNone(
            adjustment,
            "the same-number reduction must post a linked adjustment against the "
            "reviewed receipt chain, not reverse the real bank history",
        )
        self._expect_ok(adjustment.pk, [
            (REVENUE, "debit", 10000),
            (CREDITS, "credit", 10000),
        ])
        self.assertEqual(self._total(self.bank_code, "debit"), 40000)
        self.assertEqual(self._total(self.bank_code, "credit"), 0)
        self.assertEqual(self._revenue_net(), 30000)
        self.assertEqual(self._credit_net(), 10000)
        self.assertFalse(JournalEntry.objects.filter(reverses_id=original.entry_id).exists())
        credit = CorrectionCredit.objects.get(payment=self.payment)
        self.assertEqual(credit.ledger_entry_id, adjustment.pk)

        # The accepted M3 same-number guarantees stay intact: same number, the
        # superseded PDF version preserved, a new current version issued.
        self.invoice.refresh_from_db()
        self.assertTrue(self.invoice.number)
        versions = list(self.invoice.pdf_versions.order_by("version"))
        self.assertEqual(len(versions), 2)
        self.assertFalse(versions[0].is_current)
        self.assertTrue(versions[1].is_current)

    def test_same_number_without_a_review_posts_nothing(self):
        proposal = self._propose_same_number("3", tag="b")
        result = funded_corrections.confirm_funded_correction(proposal, actor="owner")

        self.assertEqual(result["excess_cents"], 10000)
        credit = CorrectionCredit.objects.get(payment=self.payment)
        self.assertIsNone(credit.ledger_entry_id)
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(self._revenue_net(), 40000)
        self.assertEqual(self._credit_net(), 0)
        notes = self._needs_review_notes()
        self.assertEqual(len(notes), 1)
        self.assertIn("never reviewed", notes[0].reason)


class ForeignCurrencyCorrectionTest(FundedCorrectionPostingFixture, TestCase):
    """A foreign-currency receipt can still be corrected operationally, but its
    freed credit is never posted from an unsupported currency."""

    receipt_currency = "EUR"
    review_receipt = False

    def test_foreign_receipt_review_is_refused_and_nothing_posts(self):
        proposal = self._prepare_correction("3")
        with self.assertRaises(funded_corrections.FundedCorrectionError) as caught:
            funded_corrections.review_correction_credit(
                proposal, self.payment, service_cents=10000,
                actor="owner", reason="wrong currency",
            )
        self.assertIn("EUR", str(caught.exception))
        self.assertEqual(CorrectionCreditReview.objects.count(), 0)

        result = _confirm_replacement(proposal)
        self.assertEqual(result["excess_cents"], 10000)
        self.assertEqual(JournalEntry.objects.count(), 0)
        credit = CorrectionCredit.objects.get(payment=self.payment)
        self.assertIsNone(credit.ledger_entry_id)
        self.assertEqual(len(self._needs_review_notes()), 1)


class CorrectionPeriodGateTest(FundedCorrectionPostingFixture, TestCase):
    """Reconciled periods move to Needs Recheck; a formally locked period blocks
    the whole confirmation instead of half-applying it."""

    def test_reconciled_period_is_marked_for_recheck(self):
        reconciliation = StatementReconciliation.objects.create(
            account=self.account, period_start=datetime.date(2026, 1, 1),
            period_end=datetime.date(2026, 12, 31), status=RECONCILIATION_RECONCILED,
            reviewed_by="owner", export_metadata={"export_id": "exp-77"},
        )
        _, _ = self._reduce_to("3", review={"service_cents": 10000})

        reconciliation.refresh_from_db()
        self.assertEqual(reconciliation.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(reconciliation.prior_review["status"], RECONCILIATION_RECONCILED)
        self.assertEqual(reconciliation.export_metadata["export_id"], "exp-77")
        impact = PeriodImpact.objects.filter(
            event_key=lm.derived_receipt_event_key(self.payment.pk)
        ).order_by("revision").last()
        self.assertIsNotNone(impact, "the linked adjustment records its period impact")
        self.assertEqual(impact.strategy, "linked_adjustment")
        self.assertIn(CREDITS, impact.account_codes)
        self.assertIn(REVENUE, impact.account_codes)

    def test_formally_locked_period_blocks_the_confirmation_and_rolls_back(self):
        StatementReconciliation.objects.create(
            account=self.account, period_start=datetime.date(2026, 1, 1),
            period_end=datetime.date(2026, 12, 31), status=RECONCILIATION_LOCKED,
            reviewed_by="owner",
        )
        proposal = self._prepare_correction("3")
        funded_corrections.review_correction_credit(
            proposal, self.payment, service_cents=10000,
            actor="owner", reason="reviewed service income",
        )
        before_entries = JournalEntry.objects.count()

        with self.assertRaises(lc.LedgerCorrectionBlocked):
            _confirm_replacement(proposal)

        proposal.refresh_from_db()
        self.app.refresh_from_db()
        self.assertEqual(proposal.status, FUNDED_CORRECTION_OPEN)
        self.assertEqual(self.app.status, APPLICATION_APPLIED,
                         "the real application was not moved")
        self.assertEqual(CorrectionCredit.objects.count(), 0,
                         "no credit was created by the failed confirmation")
        self.assertEqual(
            PaymentCorrection.objects.filter(field="correction.credit.ledger").count(), 0,
            "a rolled-back confirmation leaves no Needs Review evidence behind",
        )
        self.assertEqual(JournalEntry.objects.count(), before_entries)
        self.assertEqual(len(self._receipt_chain()), 1)
        self.assertEqual(self._revenue_net(), 40000)
        self.assertEqual(self._credit_net(), 0)
        self.assertEqual(
            PaymentApplication.objects.filter(
                invoice=proposal.replacement, status=APPLICATION_APPLIED).count(), 0,
            "the corrected invoice was not funded by a rolled-back confirmation",
        )

    def test_locked_period_can_be_corrected_after_the_lock_is_resolved(self):
        reconciliation = StatementReconciliation.objects.create(
            account=self.account, period_start=datetime.date(2026, 1, 1),
            period_end=datetime.date(2026, 3, 31), status=RECONCILIATION_LOCKED,
            reviewed_by="owner",
        )
        proposal = self._prepare_correction("3")
        funded_corrections.review_correction_credit(
            proposal, self.payment, service_cents=10000, actor="owner", reason="reviewed",
        )
        with self.assertRaises(lc.LedgerCorrectionBlocked):
            _confirm_replacement(proposal)

        # The owner resolves the lock through an explicit reviewed resolution.
        reconciliation.status = RECONCILIATION_RECONCILED
        reconciliation.save(update_fields=["status"])
        result = _confirm_replacement(proposal)

        self.assertEqual(result["excess_cents"], 10000)
        self.assertEqual(self._revenue_net(), 30000)
        self.assertEqual(self._credit_net(), 10000)


class ConcurrentFundedCorrectionTest(FundedCorrectionPostingFixture, TransactionTestCase):
    """Two connections confirming the same reduction cannot both post it.

    These tests commit posted journal rows, so the normal TransactionTestCase
    teardown ``flush`` would collide with the posted-record immutability triggers.
    The teardown drops the ledger guards, flushes, and re-arms **exactly** the
    trigger definitions the migrations installed, read back from ``sqlite_master``
    rather than copied here (the same approach the accepted M4 race classes use).
    This is test-only cleanup of the test database; the production boundary stays
    armed for every other test class in the run."""

    GUARDED_TABLES = (
        "ledger_journal_entry",
        "ledger_journal_line",
        "ledger_posting_record",
        "ledger_receipt_component_review",
    )
    EXPECTED_GUARD_TRIGGERS = (
        "ledger_journal_entry_no_update",
        "ledger_journal_entry_no_delete",
        "ledger_journal_line_no_update",
        "ledger_journal_line_no_delete",
        "ledger_journal_line_no_insert_after_seal",
        "ledger_posting_record_no_identity_update",
        "ledger_posting_record_no_delete",
        "ledger_receipt_component_review_no_update",
        "ledger_receipt_component_review_no_delete",
    )

    def _guard_rows(self, cursor):
        placeholders = ", ".join(["%s"] * len(self.GUARDED_TABLES))
        cursor.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' "
            f"AND tbl_name IN ({placeholders}) ORDER BY name",
            list(self.GUARDED_TABLES),
        )
        return cursor.fetchall()

    def _fixture_teardown(self):
        cursor = connections["default"].cursor()
        guards = self._guard_rows(cursor)
        names = {name for name, _sql in guards}
        self.assertTrue(guards, "no posted-record guards exist to restore")
        self.assertEqual(
            set(self.EXPECTED_GUARD_TRIGGERS) - names, set(),
            "the ledger immutability guards are missing from the test database",
        )
        for name, _sql in guards:
            cursor.execute(f"DROP TRIGGER IF EXISTS {name};")
        try:
            super()._fixture_teardown()
        finally:
            cursor = connections["default"].cursor()
            for _name, sql in guards:
                cursor.execute(sql)
            restored = self._guard_rows(cursor)
            self.assertEqual(
                {(name, sql) for name, sql in restored},
                {(name, sql) for name, sql in guards},
                "the posted-record guards were not re-armed exactly as the migrations armed them",
            )

    def setUp(self):
        super().setUp()
        cursor = connections["default"].cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA busy_timeout=10000;")

    def test_two_confirmations_of_one_reduction_post_one_adjustment(self):
        proposal = self._prepare_correction("3")
        funded_corrections.review_correction_credit(
            proposal, self.payment, service_cents=10000, actor="owner", reason="reviewed",
        )
        outcomes = {}

        def worker(index):
            from django.db import connection
            try:
                outcomes[index] = _confirm_replacement(proposal)
            except Exception as exc:  # a refused or rolled-back competitor
                outcomes[index] = exc
            finally:
                connection.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        credits = list(CorrectionCredit.objects.filter(payment=self.payment))
        self.assertEqual(len(credits), 1, "one reduction frees one credit")
        self.assertIsNotNone(credits[0].ledger_entry_id)
        chain = self._receipt_chain()
        self.assertEqual(len(chain), 2, "the chain holds the receipt and one adjustment")
        self.assertEqual(self._revenue_net(), 30000)
        self.assertEqual(self._credit_net(), 10000)
        self.assertEqual(self._cash_in(), 40000)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, FUNDED_CORRECTION_CONFIRMED)
        self.assertEqual(
            PaymentApplication.objects.filter(
                invoice=proposal.replacement, status=APPLICATION_APPLIED).count(), 1,
            "the corrected invoice is funded exactly once",
        )
        self.assertEqual(
            PaymentApplication.objects.filter(status=APPLICATION_REVERSED).count(), 1,
            "the original application was reversed exactly once",
        )


class FundedCorrectionRouteTest(FundedCorrectionPostingFixture, TestCase):
    """The reviewed input is reachable from the guided funded-correction page a
    real owner uses, and the confirmation posts from it."""

    def setUp(self):
        super().setUp()
        self.user = _owner()
        self.proposal = self._prepare_correction("3")

    def _detail(self, *, logged_in=True):
        if logged_in:
            self.client.force_login(self.user)
        return self.client.get(f"/corrections/funded/{self.proposal.pk}/")

    def test_detail_page_shows_the_freed_funds_and_the_review_form(self):
        response = self._detail()
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("Review the funds this correction frees", body)
        self.assertIn("$100.00", body)
        self.assertIn("Not reviewed yet", body)
        self.assertIn("Record reviewed split", body)

    def test_detail_page_requires_login(self):
        response = self.client.get(f"/corrections/funded/{self.proposal.pk}/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response["Location"])
        self.assertEqual(CorrectionCreditReview.objects.count(), 0)

    def test_reviewing_through_the_page_then_confirming_posts_the_adjustment(self):
        self.client.force_login(self.user)
        response = self.client.post(
            f"/corrections/funded/{self.proposal.pk}/review-credit/",
            {"payment_id": self.payment.pk, "service": "100.00", "reimbursement": "0.00",
             "reason": "Overbilled one hour of service."},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        review = CorrectionCreditReview.objects.get(proposal=self.proposal)
        self.assertEqual((review.service_cents, review.reimbursement_cents), (10000, 0))
        self.assertEqual(review.actor, self.user.username)

        body = self.client.get(f"/corrections/funded/{self.proposal.pk}/").content.decode()
        self.assertIn("service $100.00", body)

        response = self.client.post(
            f"/corrections/funded/{self.proposal.pk}/confirm/",
            {"preview_signature": funded_corrections.replacement_preview_signature(self.proposal)},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.status, FUNDED_CORRECTION_CONFIRMED)
        credit = CorrectionCredit.objects.get(payment=self.payment)
        self.assertIsNotNone(credit.ledger_entry_id)
        self.assertEqual(self._revenue_net(), 30000)
        self.assertEqual(self._credit_net(), 10000)
        body = self.client.get(f"/corrections/funded/{self.proposal.pk}/").content.decode()
        self.assertIn("journal entry #", body)
        self.assertNotIn("Needs Review", body)

    def test_subcent_review_is_rejected_without_creating_a_fact(self):
        self.client.force_login(self.user)
        response = self.client.post(
            f"/corrections/funded/{self.proposal.pk}/review-credit/",
            {"payment_id": self.payment.pk, "service": "100.005", "reimbursement": "0.00",
             "reason": "bad money"},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(CorrectionCreditReview.objects.count(), 0)
        messages = [str(m) for m in response.context["messages"]]
        self.assertTrue(any("cents" in m for m in messages), messages)

    def test_review_for_an_unrelated_receipt_is_rejected_by_the_page(self):
        self.client.force_login(self.user)
        other = ClientPayment.objects.create(
            client=self.client_obj, request_id="req-c2b-route-other", amount_cents=5000,
            status=CLIENT_PAYMENT_RECEIVED, received_on=MARCH,
            destination_account=self.account, recorded_by="owner",
        )
        response = self.client.post(
            f"/corrections/funded/{self.proposal.pk}/review-credit/",
            {"payment_id": other.pk, "service": "100.00", "reimbursement": "0.00",
             "reason": "not this client's funding"},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(CorrectionCreditReview.objects.count(), 0)
        messages = [str(m) for m in response.context["messages"]]
        self.assertTrue(any("does not currently fund" in m for m in messages), messages)

    def test_confirm_with_a_mismatched_review_completes_in_needs_review(self):
        self.client.force_login(self.user)
        self.client.post(
            f"/corrections/funded/{self.proposal.pk}/review-credit/",
            {"payment_id": self.payment.pk, "service": "50.00", "reimbursement": "50.00",
             "reason": "a split that does not match this receipt's reviewed income"},
        )
        response = self.client.post(
            f"/corrections/funded/{self.proposal.pk}/confirm/",
            {"preview_signature": funded_corrections.replacement_preview_signature(self.proposal)},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.status, FUNDED_CORRECTION_CONFIRMED)
        body = self.client.get(f"/corrections/funded/{self.proposal.pk}/").content.decode()
        self.assertIn("Needs Review", body)
        self.assertEqual(self._credit_net(), 0)
        self.assertEqual(self._revenue_net(), 40000)

    def test_confirm_reports_a_ledger_refusal_as_guided_rollback(self):
        StatementReconciliation.objects.create(
            account=self.account, period_start=datetime.date(2026, 1, 1),
            period_end=datetime.date(2026, 12, 31), status=RECONCILIATION_LOCKED,
            reviewed_by="owner",
        )
        self.client.force_login(self.user)
        self.client.post(
            f"/corrections/funded/{self.proposal.pk}/review-credit/",
            {"payment_id": self.payment.pk, "service": "100.00", "reimbursement": "0.00",
             "reason": "reviewed service income"},
        )
        response = self.client.post(
            f"/corrections/funded/{self.proposal.pk}/confirm/",
            {"preview_signature": funded_corrections.replacement_preview_signature(self.proposal)},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.status, FUNDED_CORRECTION_OPEN)
        messages = [str(m) for m in response.context["messages"]]
        self.assertTrue(any("nothing is half-applied" in m for m in messages), messages)
        self.assertEqual(CorrectionCredit.objects.count(), 0)
        self.assertEqual(self._credit_net(), 0)


class StaleReviewServiceTest(FundedCorrectionPostingFixture, TestCase):
    """Codex C2b independent review boundary (tracked regression).

    A confirmation must be bound to the exact reviewed credit composition the
    preview showed. Re-reviewing after a preview makes the old preview stale:
    confirming with it is refused with nothing half-applied, and only a fresh
    preview may confirm the current facts. The preview identity binds the
    reviewed rows (proposal, receipt, stated amounts) for every applicable
    funded-correction mode; a proposal with no reviewed composition keeps the
    accepted M3 Needs Review flow.

    The receipt is reviewed as $250 service + $150 reimbursement so both
    candidate splits of the freed $100 are backed by the posted chain, which
    proves the confirmation posts the *current* reviewed split, not the one the
    stale page showed.
    """

    receipt_components = {
        "service_cents": 25000, "reimbursement_cents": 15000,
        "credit_cents": 0, "advance_cents": 0,
    }

    def _review(self, proposal, **split):
        funded_corrections.review_correction_credit(
            proposal, self.payment,
            service_cents=split.get("service_cents", 0),
            reimbursement_cents=split.get("reimbursement_cents", 0),
            actor="owner", reason="Freed funds were reviewed income.",
        )

    def _assert_nothing_half_applied(self, proposal):
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, FUNDED_CORRECTION_OPEN)
        self.app.refresh_from_db()
        self.assertEqual(self.app.status, APPLICATION_APPLIED)
        self.assertEqual(CorrectionCredit.objects.count(), 0)
        self.assertEqual(CorrectionCreditReview.objects.count(), 1)
        self.assertEqual(len(self._receipt_chain()), 1)
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(self._credit_net(), 0)

    def test_replacement_review_changed_after_preview_refuses_old_confirmation(self):
        proposal = self._prepare_correction("3", tag="drift-repl")
        self._review(proposal, service_cents=10000)
        signature = funded_corrections.replacement_preview_signature(proposal)
        self._review(proposal, reimbursement_cents=10000)

        with self.assertRaises(funded_corrections.StaleCorrectionError):
            funded_corrections.confirm_funded_correction(
                proposal, actor="owner", preview_signature=signature)
        self._assert_nothing_half_applied(proposal)

    def test_replacement_fresh_preview_confirms_the_current_reviewed_split(self):
        proposal = self._prepare_correction("3", tag="drift-repl-fresh")
        self._review(proposal, service_cents=10000)
        old = funded_corrections.replacement_preview_signature(proposal)
        self._review(proposal, reimbursement_cents=10000)
        fresh = funded_corrections.replacement_preview_signature(proposal)
        self.assertNotEqual(
            fresh, old, "changed reviewed facts must produce a new preview identity")

        result = funded_corrections.confirm_funded_correction(
            proposal, actor="owner", preview_signature=fresh)

        self.assertEqual(result["excess_cents"], 10000)
        adjustment = self._adjustment(self._receipt_chain()[0].entry_id)
        self.assertIsNotNone(adjustment)
        self._expect_ok(adjustment.pk, [
            (REIMBURSEMENT, "debit", 10000),
            (CREDITS, "credit", 10000),
        ])
        credit = CorrectionCredit.objects.get(payment=self.payment)
        self.assertEqual(credit.ledger_entry_id, adjustment.pk)
        # An exact unchanged replay stays idempotent: the same facts post once.
        again = funded_corrections.confirm_funded_correction(
            proposal, actor="owner", preview_signature=fresh)
        self.assertEqual(again["excess_cents"], 10000)
        self.assertEqual(len(self._receipt_chain()), 2)
        self.assertEqual(JournalEntry.objects.count(), 2)

    def test_review_recorded_after_preview_requires_a_fresh_preview(self):
        # The page rendered before any review existed; recording one after that
        # must not let the old confirmation post from unpreviewed facts.
        proposal = self._prepare_correction("3", tag="drift-repl-late")
        stale = funded_corrections.replacement_preview_signature(proposal)
        self._review(proposal, service_cents=10000)

        with self.assertRaises(funded_corrections.StaleCorrectionError):
            funded_corrections.confirm_funded_correction(
                proposal, actor="owner", preview_signature=stale)
        self._assert_nothing_half_applied(proposal)

        # The fresh preview (which now includes the reviewed row) confirms.
        result = funded_corrections.confirm_funded_correction(
            proposal, actor="owner",
            preview_signature=funded_corrections.replacement_preview_signature(proposal))
        self.assertEqual(result["excess_cents"], 10000)
        self.assertIsNotNone(CorrectionCredit.objects.get(payment=self.payment).ledger_entry_id)


class SameNumberStaleReviewTest(FundedCorrectionPostingFixture, TestCase):
    """The same binding applies to the same-number flow: its confirmation
    re-finalizes the invoice in place and posts from the reviewed credit facts,
    so a changed review after preview requires a fresh preview, while the
    accepted M3 flow (no review, no preview identity required) stays intact."""

    invoice_submit = False
    receipt_components = {
        "service_cents": 25000, "reimbursement_cents": 15000,
        "credit_cents": 0, "advance_cents": 0,
    }

    def _propose(self, tag):
        snapshot = build_snapshot(self.invoice)
        snapshot["service_lines"][0]["segments"][0]["hours"] = "3"
        return funded_corrections.propose_funded_correction(
            self.invoice, mode=FUNDED_CORRECTION_MODE_SAME_NUMBER,
            reason="Reduce to $300.", actor="owner",
            proposed_snapshot=snapshot, request_id=f"req-c2b-drift-{tag}",
        )

    def _review(self, proposal, **split):
        funded_corrections.review_correction_credit(
            proposal, self.payment,
            service_cents=split.get("service_cents", 0),
            reimbursement_cents=split.get("reimbursement_cents", 0),
            actor="owner", reason="Freed funds were reviewed income.",
        )

    def test_same_number_review_changed_after_preview_refuses_old_confirmation(self):
        proposal = self._propose("same-a")
        self._review(proposal, service_cents=10000)
        signature = funded_corrections.same_number_preview_signature(proposal)
        self._review(proposal, reimbursement_cents=10000)

        with self.assertRaises(funded_corrections.StaleCorrectionError):
            funded_corrections.confirm_funded_correction(
                proposal, actor="owner", preview_signature=signature)

        proposal.refresh_from_db()
        self.assertEqual(proposal.status, FUNDED_CORRECTION_OPEN)
        self.app.refresh_from_db()
        self.assertEqual(self.app.status, APPLICATION_APPLIED)
        self.assertEqual(CorrectionCredit.objects.count(), 0)
        self.assertEqual(len(self._receipt_chain()), 1)
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(self._credit_net(), 0)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, INVOICE_STATUS_FINALIZED)

    def test_same_number_confirmation_without_preview_refuses_reviewed_facts(self):
        # Once reviewed facts exist, a confirmation that could post them must
        # be bound to a preview that showed them.
        proposal = self._propose("same-b")
        self._review(proposal, service_cents=10000)

        with self.assertRaises(funded_corrections.StaleCorrectionError):
            funded_corrections.confirm_funded_correction(proposal, actor="owner")

        proposal.refresh_from_db()
        self.assertEqual(proposal.status, FUNDED_CORRECTION_OPEN)
        self.assertEqual(CorrectionCredit.objects.count(), 0)
        self.assertEqual(JournalEntry.objects.count(), 1)

    def test_same_number_fresh_preview_confirms_the_current_reviewed_split(self):
        proposal = self._propose("same-c")
        self._review(proposal, service_cents=10000)
        old = funded_corrections.same_number_preview_signature(proposal)
        self._review(proposal, reimbursement_cents=10000)
        fresh = funded_corrections.same_number_preview_signature(proposal)
        self.assertNotEqual(fresh, old)

        result = funded_corrections.confirm_funded_correction(
            proposal, actor="owner", preview_signature=fresh)

        self.assertEqual(result["corrected_total_cents"], 30000)
        self.assertEqual(result["excess_cents"], 10000)
        adjustment = self._adjustment(self._receipt_chain()[0].entry_id)
        self.assertIsNotNone(adjustment)
        self._expect_ok(adjustment.pk, [
            (REIMBURSEMENT, "debit", 10000),
            (CREDITS, "credit", 10000),
        ])
        self.assertEqual(self._cash_in(), 40000)
        self.assertEqual(self._revenue_net(), 25000)
        self.assertEqual(self._net(REIMBURSEMENT), 5000)
        self.assertEqual(self._credit_net(), 10000)
        # Exact unchanged replay stays idempotent.
        again = funded_corrections.confirm_funded_correction(
            proposal, actor="owner", preview_signature=fresh)
        self.assertEqual(again["excess_cents"], 10000)
        self.assertEqual(len(self._receipt_chain()), 2)
        self.assertEqual(JournalEntry.objects.count(), 2)


class StaleReviewRouteTest(FundedCorrectionPostingFixture, TestCase):
    """Route-level regression: the guided funded-correction page enforces the
    same binding — a confirm form rendered before a re-review cannot confirm
    after it, and the re-rendered page's fresh token confirms the current
    reviewed split."""

    receipt_components = {
        "service_cents": 25000, "reimbursement_cents": 15000,
        "credit_cents": 0, "advance_cents": 0,
    }

    def setUp(self):
        super().setUp()
        self.user = _owner()
        self.proposal = self._prepare_correction("3", tag="drift-route")
        self.client.force_login(self.user)

    def _review_route(self, *, service, reimbursement):
        return self.client.post(
            f"/corrections/funded/{self.proposal.pk}/review-credit/",
            {"payment_id": self.payment.pk, "service": service,
             "reimbursement": reimbursement, "reason": "Reviewed the freed funds."},
            follow=True,
        )

    def _token(self):
        body = self.client.get(
            f"/corrections/funded/{self.proposal.pk}/").content.decode()
        return re.search(r'name="preview_signature" value="([^"]+)"', body).group(1)

    def test_confirm_with_the_pre_rereview_token_is_refused_and_fresh_token_works(self):
        self._review_route(service="100.00", reimbursement="0.00")
        token = self._token()

        self._review_route(service="0.00", reimbursement="100.00")

        response = self.client.post(
            f"/corrections/funded/{self.proposal.pk}/confirm/",
            {"preview_signature": token}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.status, FUNDED_CORRECTION_OPEN)
        messages = [str(m) for m in response.context["messages"]]
        self.assertTrue(
            any("preview" in m for m in messages), messages)
        self.assertEqual(CorrectionCredit.objects.count(), 0)
        self.assertEqual(len(self._receipt_chain()), 1)

        fresh = self._token()
        self.assertNotEqual(fresh, token)
        response = self.client.post(
            f"/corrections/funded/{self.proposal.pk}/confirm/",
            {"preview_signature": fresh}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.status, FUNDED_CORRECTION_CONFIRMED)
        credit = CorrectionCredit.objects.get(payment=self.payment)
        self.assertIsNotNone(credit.ledger_entry_id)
        adjustment = self._adjustment(self._receipt_chain()[0].entry_id)
        self.assertEqual(adjustment.pk, credit.ledger_entry_id)
        self._expect_ok(adjustment.pk, [
            (REIMBURSEMENT, "debit", 10000),
            (CREDITS, "credit", 10000),
        ])
