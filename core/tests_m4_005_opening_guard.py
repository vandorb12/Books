"""M4-005 D3 period-safety tests: a first opening checkpoint is guarded too.

Controlling documents: M4_004_TICKET.md acceptance ("Record affected account/date
ranges for later reconciliation/report invalidation. Existing reconciled periods
require Needs Recheck with prior review retained. Formally locked periods must not
change silently"), M4_005_TICKET.md (opening checkpoints are reviewed statement
anchors and the only balance-only postings cutover creates), M0_CUTOVER_CONTRACT.md
(Register: the checkpoint is the latest completed statement closing date and
balance per tracked account, with reviewer and source recorded),
M0_ACCOUNTING_CONTRACT.md "Corrections and closed periods", M0_POSTING_RULES.md
(an economic event posts once), and M4_REVIEW_2026_11_24.md finding D3: the first
``record_opening_position`` had no period protection at all, so a fresh opening
could post straight through a formally locked statement range.

No new period policy is invented here. Every assertion checks the same semantics
``core.ledger_corrections`` already applies to a reviewed correction, and that a
personal register checkpoint manufactures no business ledger state. Money is
integer cents; every posting goes through core.posting. The accepted D1 checkpoint
identity behaviour (stable ``opening::<account pk>`` event key, revision chain,
changed-facts conflict) is asserted unchanged.

OPEN items that bound this ticket and are NOT resolved by it: M4-PERIOD-001
(no invented lock/unlock or tax-close policy - the guard only reuses the already
accepted M4-004 rules), M4-UI-001 (manual editor scope), M4-PAY-001 and
M4-MILE-001 (component attribution and mileage mapping). The PeriodImpact
strategy label ``opening_checkpoint`` is a naming decision for owner review, like
D2's ``cutover_removal``: PeriodImpact.strategy is an unconstrained CharField.
"""
from datetime import date
from unittest.mock import patch

from django.test import TestCase

from core import ledger
from core import ledger_corrections as corrections
from core import ledger_cutover as cv
from core import posting
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    FinancialAccount,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_PERSONAL,
    PeriodImpact,
    PostingRecord,
    RECONCILIATION_LOCKED,
    RECONCILIATION_NEEDS_RECHECK,
    RECONCILIATION_RECONCILED,
    StatementReconciliation,
)

REVENUE = "4000"
OPENING_EQUITY = "3000"

AUG_2026 = date(2026, 8, 31)
JUL_2026 = date(2026, 7, 1)
OCT_2026 = date(2026, 10, 31)


def _fa(name, account_type=ACCOUNT_TYPE_CHECKING, ownership=OWNERSHIP_BUSINESS):
    return FinancialAccount.objects.create(
        name=name, account_type=account_type, ownership=ownership
    )


class OpeningPeriodGuardTest(TestCase):
    """A first checkpoint in a fresh book, in every ownership/balance shape."""

    def setUp(self):
        self.bank = _fa("Business Checking")
        self.source = {"kind": "statement", "ref": "stmt-aug-2026"}
        self.opening_key = f"opening::{self.bank.pk}"

    def _open(self, balance, on, account=None, ref=None):
        return cv.record_opening_position(
            account=account or self.bank, closing_balance_cents=balance,
            economic_date=on, source_ref=ref or dict(self.source), reviewer="owner",
        )

    def _reconciliations(self, account, start, end, status, note="statement signed off"):
        return StatementReconciliation.objects.create(
            account=account, period_start=start, period_end=end, status=status,
            reviewed_by="owner", reviewed_at=None, note=note,
        )

    def _net(self, code):
        debit = sum(l.amount_cents for l in JournalLine.objects.filter(account__code=code, direction="debit"))
        credit = sum(l.amount_cents for l in JournalLine.objects.filter(account__code=code, direction="credit"))
        return debit - credit

    def _counts(self):
        return (
            JournalEntry.objects.count(),
            JournalLine.objects.count(),
            PostingRecord.objects.count(),
            PeriodImpact.objects.count(),
        )

    def _code(self, account):
        return LedgerAccount.objects.get(source_account=account).code

    # 1. A fresh business opening records its own handle ---------------------------
    def test_first_bank_opening_records_its_own_period_handle(self):
        result = self._open(100000, AUG_2026)
        self.assertTrue(result.created)
        self.assertIsNotNone(result.entry_id)
        bank_code = self._code(self.bank)
        self.assertEqual(self._net(bank_code), 100000)
        self.assertEqual(self._net(OPENING_EQUITY), -100000)  # balance only, never income

        impact = PeriodImpact.objects.get(event_key=self.opening_key, revision=1)
        self.assertEqual(impact.strategy, "opening_checkpoint")
        self.assertEqual((impact.date_from, impact.date_to), (AUG_2026, AUG_2026))
        # The full handle: the tracked account and Opening Equity, not just the
        # tracked account, because M6/M7 reports invalidate on these codes.
        self.assertEqual(impact.account_codes, [OPENING_EQUITY, bank_code])
        self.assertEqual(impact.actor, "owner")
        self.assertIn("stmt-aug-2026", impact.reason)
        self.assertEqual(PeriodImpact.objects.count(), 1)

    # 2. A card opening is the same handle on a liability --------------------------
    def test_first_card_opening_is_a_liability_balance_only_entry(self):
        card = _fa("Business Card", ACCOUNT_TYPE_CREDIT_CARD)
        result = self._open(30000, AUG_2026, account=card, ref={"kind": "statement", "ref": "stmt-card-aug"})
        self.assertTrue(result.created)
        card_code = self._code(card)
        self.assertEqual(self._net(card_code), -30000)  # credit: money owed
        self.assertEqual(self._net(OPENING_EQUITY), 30000)

        impact = PeriodImpact.objects.get(event_key=f"opening::{card.pk}", revision=1)
        self.assertEqual(impact.strategy, "opening_checkpoint")
        self.assertEqual(impact.account_codes, [OPENING_EQUITY, card_code])
        self.assertEqual(self._net(REVENUE), 0)  # an opening is never revenue

    # 3. A reconciled range the opening lands in becomes Needs Recheck ------------
    def test_reconciled_range_overlapping_a_first_opening_becomes_needs_recheck(self):
        reconciled = self._reconciliations(self.bank, JUL_2026, AUG_2026, RECONCILIATION_RECONCILED, note="july-august statement")
        self._open(100000, date(2026, 8, 15))
        reconciled.refresh_from_db()
        self.assertEqual(reconciled.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(reconciled.prior_review["status"], RECONCILIATION_RECONCILED)
        self.assertEqual(reconciled.prior_review["reviewed_by"], "owner")
        self.assertEqual(reconciled.prior_review["note"], "july-august statement")
        self.assertEqual(PeriodImpact.objects.count(), 1)

    # 4. D3 core: a locked range blocks a fresh opening before anything exists ----
    def test_locked_range_blocks_a_first_opening_without_touching_anything(self):
        locked = self._reconciliations(self.bank, JUL_2026, AUG_2026, RECONCILIATION_LOCKED, note="signed and closed")
        # A genuinely fresh book: this account has no ledger row yet.
        self.assertFalse(LedgerAccount.objects.filter(source_account=self.bank).exists())
        before = self._counts()
        with self.assertRaises(cv.CutoverBlocked) as caught:
            self._open(100000, AUG_2026)
        self.assertIn("formally locked", str(caught.exception))
        self.assertIn("opening checkpoint", str(caught.exception))
        self.assertEqual(self._counts(), before)
        # The guard ran before the chart: a refused fresh-book action created no
        # ledger account, no posting, no journal and no impact.
        self.assertFalse(LedgerAccount.objects.filter(source_account=self.bank).exists())
        self.assertFalse(PostingRecord.objects.filter(event_key=self.opening_key).exists())
        self.assertEqual(PeriodImpact.objects.count(), 0)
        locked.refresh_from_db()
        self.assertEqual(locked.status, RECONCILIATION_LOCKED)
        self.assertFalse(locked.prior_review)

    # 5. A verified zero checkpoint is metadata too, so it is guarded as well -----
    def test_verified_zero_checkpoint_inside_a_locked_range_is_refused(self):
        self._reconciliations(self.bank, JUL_2026, AUG_2026, RECONCILIATION_LOCKED)
        with self.assertRaises(cv.CutoverBlocked):
            self._open(0, AUG_2026)
        self.assertFalse(PostingRecord.objects.filter(event_key=self.opening_key).exists())
        self.assertEqual(PeriodImpact.objects.count(), 0)
        anchors = [a for a in cv.current_opening_anchors() if a["event_key"] == self.opening_key]
        self.assertEqual(anchors, [])

    # 6. A verified zero checkpoint over a reconciled range still records a handle -
    def test_verified_zero_checkpoint_over_reconciled_range_records_handle(self):
        reconciled = self._reconciliations(self.bank, JUL_2026, AUG_2026, RECONCILIATION_RECONCILED, note="july-august statement")
        result = self._open(0, AUG_2026)
        self.assertTrue(result.created)
        self.assertIsNone(result.entry_id)
        self.assertEqual(JournalEntry.objects.count(), 0)  # no invented journal
        self.assertEqual(JournalLine.objects.filter(amount_cents=0).count(), 0)

        impact = PeriodImpact.objects.get(event_key=self.opening_key, revision=1)
        self.assertEqual(impact.strategy, "opening_checkpoint")
        self.assertEqual(impact.account_codes, [self._code(self.bank)])  # no phantom Opening Equity
        reconciled.refresh_from_db()
        self.assertEqual(reconciled.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(reconciled.prior_review["note"], "july-august statement")

    # 7. A personal register checkpoint manufactures no business impact ------------
    def test_personal_register_checkpoint_creates_no_business_impact(self):
        personal = _fa("Personal Savings", ownership=OWNERSHIP_PERSONAL)
        locked = self._reconciliations(personal, JUL_2026, AUG_2026, RECONCILIATION_LOCKED, note="personal statement")
        result = self._open(250000, AUG_2026, account=personal, ref={"kind": "statement", "ref": "stmt-personal"})
        self.assertTrue(result.created)  # a register anchor is not a business posting
        self.assertIsNone(result.entry_id)
        self.assertEqual(JournalEntry.objects.count(), 0)
        self.assertEqual(JournalLine.objects.count(), 0)
        self.assertFalse(LedgerAccount.objects.filter(source_account=personal).exists())
        self.assertEqual(PeriodImpact.objects.count(), 0)  # no business handle invented
        locked.refresh_from_db()
        self.assertEqual(locked.status, RECONCILIATION_LOCKED)

    # 8. D1 preserved: an exact retry is decided before the guard is consulted ----
    def test_exact_retry_after_the_period_was_locked_stays_a_no_op(self):
        first = self._open(100000, AUG_2026)
        self.assertTrue(first.created)
        locked = self._reconciliations(self.bank, JUL_2026, AUG_2026, RECONCILIATION_LOCKED)
        before = self._counts()
        again = self._open(100000, AUG_2026)
        self.assertFalse(again.created)
        self.assertEqual(again.revision, first.revision)
        self.assertEqual(again.event_key, self.opening_key)  # stable identity
        self.assertEqual(self._counts(), before)  # no extra impact or evidence
        locked.refresh_from_db()
        self.assertEqual(locked.status, RECONCILIATION_LOCKED)
        self.assertEqual(
            [r.revision for r in PostingRecord.objects.filter(event_key=self.opening_key)], [1]
        )

    # 9. Changed facts under the same identity conflict without partial writes ----
    def test_changed_facts_on_a_posted_opening_conflict_without_residue(self):
        self._open(100000, AUG_2026)
        self._reconciliations(self.bank, JUL_2026, AUG_2026, RECONCILIATION_RECONCILED)
        before = self._counts()
        with self.assertRaises(posting.PostingConflict):
            self._open(120000, AUG_2026, ref={"kind": "statement", "ref": "stmt-other"})
        self.assertEqual(self._counts(), before)
        self.assertEqual(self._net(self._code(self.bank)), 100000)
        self.assertEqual(PeriodImpact.objects.count(), 1)  # only the original handle

    # 10. A late failure leaves no opening, no impact and no mark -----------------
    def test_late_failure_rolls_the_opening_back_completely(self):
        reconciled = self._reconciliations(self.bank, JUL_2026, AUG_2026, RECONCILIATION_RECONCILED, note="july-august statement")
        before = self._counts()
        with patch.object(corrections, "_mark_recheck", side_effect=RuntimeError("late failure")):
            with self.assertRaises(RuntimeError):
                self._open(100000, AUG_2026)
        self.assertEqual(self._counts(), before)
        self.assertFalse(PostingRecord.objects.filter(event_key=self.opening_key).exists())
        # The chart row this command would have created rolled back with it.
        self.assertFalse(LedgerAccount.objects.filter(source_account=self.bank).exists())
        reconciled.refresh_from_db()
        self.assertEqual(reconciled.status, RECONCILIATION_RECONCILED)
        self.assertFalse(reconciled.prior_review)

    # 11. A reconciled range outside the checkpoint date is left alone ------------
    def test_reconciled_range_outside_the_opening_date_is_not_marked(self):
        outside = self._reconciliations(self.bank, date(2026, 10, 1), OCT_2026, RECONCILIATION_RECONCILED, note="october statement")
        self._open(100000, AUG_2026)
        outside.refresh_from_db()
        self.assertEqual(outside.status, RECONCILIATION_RECONCILED)
        self.assertFalse(outside.prior_review)
        self.assertEqual(PeriodImpact.objects.count(), 1)  # the handle stands regardless

    # 12. An already-flagged range keeps its original prior review, never a re-mark
    def test_needs_recheck_range_keeps_its_original_prior_review(self):
        flagged = self._reconciliations(self.bank, JUL_2026, AUG_2026, RECONCILIATION_RECONCILED, note="first review")
        self._open(100000, AUG_2026)
        flagged.refresh_from_db()
        original_prior = dict(flagged.prior_review)
        self.assertEqual(original_prior["note"], "first review")
        # A second business account's opening on the same calendar dates must not
        # re-mark or overwrite this account's captured review, and adds no handle
        # on this account's opening event: each command affects its own ranges.
        other = _fa("Second Checking")
        self._open(40000, AUG_2026, account=other, ref={"kind": "statement", "ref": "stmt-other"})
        flagged.refresh_from_db()
        self.assertEqual(flagged.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(flagged.prior_review, original_prior)
        self.assertEqual(PeriodImpact.objects.filter(event_key=self.opening_key).count(), 1)
        self.assertEqual(PeriodImpact.objects.count(), 2)  # one handle per command
