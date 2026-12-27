"""M6-005 preview focused remediation tests (owner-found defects 1-4).

Each defect gets its own focused branch, tested against the accepted contracts:
1. The first forward period must start exactly the day after the verified
   closing date (DEC-M6-ANCHOR-001): earlier/equal and later starts are both
   refused, and asserted coverage ranges cannot bridge a later start.
2. Contiguous coverage ranges (start == merged_end + 1 day) leave no gap; only
   an interior gap is emitted, plus the empty- and trailing-span gaps.
3. A statement closing balance is signed exact integer cents: a positive
   checkpoint reconciles to a negative closing amount (cash overdraft or card
   credit) through canonical movements.
4. An unresolved canonical $0 movement is inconsequential under DEC-CLOSE-001:
   its status stays visible but never blocks; a non-zero unresolved movement
   and any unsupported-currency movement still block.

Synthetic accounts and statements only; the preview is read-only.
"""

from datetime import date

from core import ledger_cutover
from core.statement_reconciliation import (
    BLOCKER_COVERAGE_GAP,
    BLOCKER_MOVEMENT_CURRENCY,
    BLOCKER_MOVEMENT_UNRESOLVED,
    StatementReconciliationInputError,
    StatementReconciliationPeriodError,
    preview_statement_reconciliation,
)
from .tests_m6_statement_match import MatchTestBase

ANCHOR = date(2026, 3, 31)
START = date(2026, 4, 1)
END = date(2026, 4, 30)
EVIDENCE = {"kind": "statement", "ref": "synthetic-april-statement"}


def coverage(start=START, end=END):
    return {"start": start, "end": end, "evidence": EVIDENCE}


class PreviewTestBase(MatchTestBase):
    """One verified opening checkpoint on 2026-03-31; April is the forward period."""

    def setUp(self):
        super().setUp()
        ledger_cutover.record_opening_position(
            account=self.bank, closing_balance_cents=100000, economic_date=ANCHOR,
            source_ref={"kind": "statement", "ref": "synthetic-march-anchor"},
            reviewer="synthetic owner",
        )

    def preview(self, *ranges, account=None, start=START, close=100000):
        before = self.ledger_counts()
        plan = preview_statement_reconciliation(
            (account or self.bank).pk, period_start=start, period_end=END,
            statement_balance_cents=close, statement_evidence=EVIDENCE,
            coverage_ranges=ranges,
        )
        self.assertEqual(self.ledger_counts(), before)
        return plan


class PeriodAnchorTests(PreviewTestBase):
    # --- defect 1: exact next day, both directions ------------------------------
    def test_period_starting_on_the_closing_date_is_refused(self):
        with self.assertRaises(StatementReconciliationPeriodError):
            self.preview(coverage(), start=ANCHOR)

    def test_period_starting_before_the_closing_date_is_refused(self):
        with self.assertRaises(StatementReconciliationPeriodError):
            self.preview(coverage(), start=date(2026, 3, 20))

    def test_later_start_cannot_be_bridged_by_asserted_coverage(self):
        self.movement(self.bank, 25000, on=START)
        with self.assertRaises(StatementReconciliationPeriodError):
            self.preview(coverage(start=date(2026, 3, 1), end=END),
                         start=date(2026, 4, 2))

    def test_exact_next_day_period_is_accepted(self):
        plan = self.preview(coverage())
        self.assertTrue(plan.ready, plan.blockers)
        self.assertTrue(plan.arithmetic_match)
        self.assertEqual(plan.coverage_span_start, START)


class CoverageGapTests(PreviewTestBase):
    # --- defect 2: contiguous ranges, interior/empty/trailing gaps --------------
    def test_adjacent_ranges_leave_no_gap(self):
        plan = self.preview(coverage(end=date(2026, 4, 15)),
                            coverage(start=date(2026, 4, 16)))
        self.assertEqual(plan.coverage_gaps, ())
        self.assertTrue(plan.ready, plan.blockers)

    def test_interior_gap_is_reported_between_non_adjacent_ranges(self):
        plan = self.preview(coverage(end=date(2026, 4, 10)),
                            coverage(start=date(2026, 4, 12)))
        self.assertEqual(len(plan.coverage_gaps), 1)
        gap = plan.coverage_gaps[0]
        self.assertEqual((gap["start"], gap["end"], gap["days"]),
                         ("2026-04-11", "2026-04-11", 1))
        self.assertIn(BLOCKER_COVERAGE_GAP, plan.blocker_codes())
        self.assertFalse(plan.ready)

    def test_no_ranges_leave_one_gap_over_the_whole_span(self):
        plan = self.preview()
        self.assertEqual(len(plan.coverage_gaps), 1)
        self.assertEqual((plan.coverage_gaps[0]["start"],
                          plan.coverage_gaps[0]["end"]),
                         (START.isoformat(), END.isoformat()))

    def test_partial_coverage_leaves_only_the_trailing_gap(self):
        plan = self.preview(coverage(end=date(2026, 4, 25)))
        self.assertEqual(len(plan.coverage_gaps), 1)
        self.assertEqual((plan.coverage_gaps[0]["start"],
                          plan.coverage_gaps[0]["end"]),
                         ("2026-04-26", END.isoformat()))

    def test_overlapping_ranges_are_an_overlap_not_a_gap(self):
        plan = self.preview(coverage(end=date(2026, 4, 20)),
                            coverage(start=date(2026, 4, 15)))
        self.assertEqual(plan.coverage_gaps, ())
        self.assertEqual(len(plan.coverage_overlaps), 1)


class SignedCentsTests(PreviewTestBase):
    # --- defect 3: signed exact cents for the entered closing balance -----------
    def test_overdrawn_checking_statement_can_be_negative(self):
        self.movement(self.bank, -100500, on=START)
        plan = self.preview(coverage(), close=-500)
        self.assertEqual(plan.computed_closing_balance_cents, -500)
        self.assertEqual(plan.variance_cents, 0)
        self.assertTrue(plan.arithmetic_match)
        self.assertIn(BLOCKER_MOVEMENT_UNRESOLVED, plan.blocker_codes())

    def test_card_credit_closing_balance_is_accepted(self):
        ledger_cutover.record_opening_position(
            account=self.card, closing_balance_cents=50000, economic_date=ANCHOR,
            source_ref={"kind": "statement", "ref": "synthetic-march-card-anchor"},
            reviewer="synthetic owner",
        )
        self.movement(self.card, -50500, on=START)
        plan = self.preview(coverage(), account=self.card, close=-500)
        self.assertEqual(plan.balance_direction, "amount_owed")
        self.assertEqual(plan.computed_closing_balance_cents, -500)
        self.assertEqual(plan.variance_cents, 0)
        self.assertTrue(plan.arithmetic_match)

    def test_non_integer_closing_balance_is_still_refused(self):
        for bad in (1000.50, "1000", True):
            with self.assertRaises(StatementReconciliationInputError):
                self.preview(coverage(), close=bad)


class RowDecisionTests(PreviewTestBase):
    # --- defect 4: $0 unresolved rows never block; non-zero or foreign ones do --
    def test_unresolved_zero_movement_is_visible_but_does_not_block(self):
        self.movement(self.bank, 0, on=START)
        plan = self.preview(coverage())
        self.assertEqual(plan.movement_count, 1)
        self.assertEqual(plan.movements[0].resolution_status, "unresolved")
        self.assertNotIn(BLOCKER_MOVEMENT_UNRESOLVED, plan.blocker_codes())
        self.assertTrue(plan.ready, plan.blockers)

    def test_nonzero_unresolved_movement_still_blocks(self):
        self.movement(self.bank, 25000, on=START)
        plan = self.preview(coverage(), close=125000)
        self.assertTrue(plan.arithmetic_match)
        self.assertIn(BLOCKER_MOVEMENT_UNRESOLVED, plan.blocker_codes())
        self.assertFalse(plan.ready)

    def test_zero_movement_in_unsupported_currency_still_blocks(self):
        movement = self.movement(self.bank, 0, on=START)
        movement.currency = "EUR"
        movement.save()
        plan = self.preview(coverage())
        self.assertEqual(len(plan.unsupported_movements), 1)
        self.assertEqual(plan.movement_count, 0)
        self.assertIn(BLOCKER_MOVEMENT_CURRENCY, plan.blocker_codes())
        self.assertFalse(plan.ready)
