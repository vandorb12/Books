"""M4-005 D2 period-safety tests: reanchor and bridge removal respect periods.

Controlling documents: M4_004_TICKET.md ("Record affected account/date ranges for
later reconciliation/report invalidation. Existing reconciled periods require Needs
Recheck with prior review retained. Formally locked periods must not change
silently"), M4_005_TICKET.md synthetic acceptance 5, M0_CUTOVER_CONTRACT.md
(Register checkpoints), and M4_REVIEW_2026_11_24.md finding D2: the zero-to-positive
and zero-to-zero reanchor branches, and the removal through ``_reverse_only``,
bypassed the accepted correction period-impact and reconciliation invalidation.

Money is integer cents. Every posting goes through core.posting. No period policy is
invented here: the tests assert the same semantics core.ledger_corrections already
applies to a nonzero correction, and that the accepted D1 revision behaviour is
unchanged.
"""
from datetime import date
from unittest.mock import patch

from django.test import TestCase

from core import ledger
from core import ledger_corrections as corrections
from core import ledger_cutover as cv
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    FinancialAccount,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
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
SEP_2026 = date(2026, 9, 30)
DEC_2026 = date(2026, 12, 31)
JAN_2026 = date(2026, 1, 1)
DEC_2025 = date(2025, 12, 10)


def _fa(name):
    return FinancialAccount.objects.create(
        name=name, account_type=ACCOUNT_TYPE_CHECKING, ownership=OWNERSHIP_BUSINESS
    )


class ReanchorPeriodSafetyTest(TestCase):
    """Reanchor in every direction, including the two zero branches."""

    def setUp(self):
        self.bank = _fa("Business Checking")
        ledger.ensure_chart()
        self.bank_code = LedgerAccount.objects.get(source_account=self.bank).code
        self.opening_key = f"opening::{self.bank.pk}"

    def _open(self, balance, on):
        return cv.record_opening_position(
            account=self.bank, closing_balance_cents=balance, economic_date=on,
            source_ref={"kind": "statement", "ref": f"stmt-{on.isoformat()}"},
            reviewer="owner",
        )

    def _backfill(self, on):
        return cv.record_backfill_batch(
            account=self.bank, anchor_date=AUG_2026, batch_key="bf-2026",
            items=[{
                "event_key": "recv-200",
                "economic_date": on,
                "reason": "reviewed earlier receipt",
                "source_ref": {"kind": "invoice", "ref": "inv-200"},
                "lines": [
                    {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk,
                     "direction": "debit", "amount_cents": 20000},
                    {"account_id": LedgerAccount.objects.get(code=REVENUE).pk,
                     "direction": "credit", "amount_cents": 20000},
                ],
            }],
            reviewer="owner",
        )

    def _reanchor(self, balance, on, ref):
        return cv.reanchor(
            account=self.bank, new_anchor_date=on, new_closing_balance_cents=balance,
            reviewer="owner", reason="statement re-read",
            source_ref={"kind": "statement", "ref": ref},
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

    def _reconciliations(self, start, end, status, note="july statement signed off"):
        return StatementReconciliation.objects.create(
            account=self.bank, period_start=start, period_end=end, status=status,
            reviewed_by="owner", reviewed_at=None, note=note,
        )

    def _impacts(self):
        return list(PeriodImpact.objects.order_by("event_key", "revision"))

    # 1. zero -> positive: the accepted period impact and recheck now happen ------
    def test_zero_to_positive_reanchor_records_the_affected_span(self):
        self._open(0, AUG_2026)
        reconciliation = self._reconciliations(date(2026, 7, 1), AUG_2026, RECONCILIATION_RECONCILED)
        before = self._counts()
        result = self._reanchor(50000, SEP_2026, "stmt-sep-2026")
        self.assertTrue(result.created)
        self.assertEqual(result.closing_balance_cents, 50000)
        self.assertEqual(self._net(self.bank_code), 50000)

        impact = PeriodImpact.objects.get(event_key=self.opening_key, revision=result.revision)
        self.assertEqual(impact.strategy, "reanchor")
        self.assertEqual(impact.date_from, AUG_2026)
        self.assertEqual(impact.date_to, SEP_2026)
        # The handle must name every ledger account the command actually moved,
        # not only the tracked real account: the new opening posts against Opening
        # Equity as well as the bank, and M6/M7 reports invalidate on these codes.
        self.assertEqual(impact.account_codes, [OPENING_EQUITY, self.bank_code])
        self.assertEqual(impact.actor, "owner")

        reconciliation.refresh_from_db()
        self.assertEqual(reconciliation.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(reconciliation.prior_review["status"], RECONCILIATION_RECONCILED)
        self.assertEqual(reconciliation.prior_review["reviewed_by"], "owner")
        self.assertEqual(reconciliation.prior_review["note"], "july statement signed off")
        # D3: the first checkpoint recorded its own impact when it was created, so
        # this command's impact is the second handle, never a replacement of it.
        self.assertEqual(PeriodImpact.objects.count(), 2)
        opening_impact = PeriodImpact.objects.get(event_key=self.opening_key, revision=1)
        self.assertEqual(opening_impact.strategy, "opening_checkpoint")
        self.assertEqual(opening_impact.account_codes, [self.bank_code])  # a zero decision moved no equity
        self.assertEqual((opening_impact.date_from, opening_impact.date_to), (AUG_2026, AUG_2026))

    # 2. zero -> zero: a further no-post revision still reports its range ---------
    def test_zero_to_zero_reanchor_records_the_affected_span(self):
        self._open(0, AUG_2026)
        reconciliation = self._reconciliations(date(2026, 7, 1), AUG_2026, RECONCILIATION_RECONCILED)
        entries_before = JournalEntry.objects.count()
        result = self._reanchor(0, DEC_2026, "stmt-dec-2026")
        self.assertTrue(result.created)
        self.assertFalse(result.has_journal)

        impact = PeriodImpact.objects.get(event_key=self.opening_key, revision=result.revision)
        self.assertEqual(impact.strategy, "reanchor")
        self.assertEqual((impact.date_from, impact.date_to), (AUG_2026, DEC_2026))
        # No journal was posted, so the only account this checkpoint touched is the
        # account whose verified balance moved; no phantom Opening Equity line.
        self.assertEqual(impact.account_codes, [self.bank_code])
        self.assertEqual(JournalEntry.objects.count(), entries_before)  # nothing invented
        self.assertEqual(JournalLine.objects.filter(amount_cents=0).count(), 0)

        reconciliation.refresh_from_db()
        self.assertEqual(reconciliation.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(reconciliation.prior_review["status"], RECONCILIATION_RECONCILED)

    # 3. D2 gap: a lock on the OLD checkpoint date blocks a zero reanchor that
    #    moves outside it. The old guard only looked at the new anchor date.
    def test_a_lock_on_the_old_checkpoint_date_blocks_a_zero_reanchor(self):
        self._open(0, AUG_2026)
        self._reconciliations(date(2026, 8, 1), AUG_2026, RECONCILIATION_LOCKED)
        before = self._counts()
        with self.assertRaises(cv.CutoverBlocked) as caught:
            self._reanchor(0, DEC_2026, "stmt-dec-2026")
        self.assertIn("formally locked", str(caught.exception))
        self.assertEqual(self._counts(), before)
        # The only handle in existence is the one the first checkpoint recorded when
        # it was created (D3); the refused reanchor added none.
        self.assertEqual(PeriodImpact.objects.count(), 1)
        self.assertEqual(PeriodImpact.objects.get(revision=1).strategy, "opening_checkpoint")
        anchor = cv.current_opening_anchors()[0]
        self.assertEqual(anchor["revision"], 1)
        self.assertEqual(anchor["economic_date"], AUG_2026)

    # 4. A lock on the NEW anchor date blocks a zero-to-positive reanchor ---------
    def test_a_lock_on_the_new_anchor_date_blocks_a_zero_to_positive_reanchor(self):
        self._open(0, AUG_2026)
        self._reconciliations(SEP_2026, DEC_2026, RECONCILIATION_LOCKED)
        before = self._counts()
        with self.assertRaises(cv.CutoverBlocked):
            self._reanchor(50000, DEC_2026, "stmt-dec-2026")
        self.assertEqual(self._counts(), before)
        self.assertEqual(self._net(self.bank_code), 0)
        self.assertEqual([r.revision for r in PostingRecord.objects.filter(event_key=self.opening_key)], [1])

    # 5. A spanning lock covers both ends and is refused atomically ---------------
    def test_a_spanning_lock_is_refused_before_anything_is_posted(self):
        self._open(100000, AUG_2026)
        self._reconciliations(date(2026, 1, 1), DEC_2026, RECONCILIATION_LOCKED)
        before = self._counts()
        with self.assertRaises(cv.CutoverBlocked):
            self._reanchor(120000, SEP_2026, "stmt-sep-2026")
        self.assertEqual(self._counts(), before)
        self.assertEqual(JournalEntry.objects.filter(entry_type="reversal").count(), 0)

    # 6. Existing nonzero branches keep the accepted correction semantics ---------
    def test_positive_to_positive_keeps_the_accepted_impact_strategy(self):
        self._open(100000, AUG_2026)
        reconciliation = self._reconciliations(date(2026, 7, 1), DEC_2026, RECONCILIATION_RECONCILED)
        result = self._reanchor(120000, SEP_2026, "stmt-sep-2026")
        impact = PeriodImpact.objects.get(event_key=self.opening_key, revision=result.revision)
        self.assertEqual(impact.strategy, "reverse_and_replace")  # unchanged by D2
        self.assertEqual(impact.date_from, AUG_2026)
        self.assertEqual(impact.date_to, SEP_2026)
        self.assertEqual(
            PeriodImpact.objects.filter(event_key=self.opening_key, revision=result.revision).count(), 1
        )
        self.assertEqual(
            [i.strategy for i in self._impacts()].count("reanchor"), 0
        )  # no second impact written for this command
        reconciliation.refresh_from_db()
        self.assertEqual(reconciliation.status, RECONCILIATION_NEEDS_RECHECK)

    def test_positive_to_zero_keeps_the_accepted_impact_strategy(self):
        self._open(100000, AUG_2026)
        self._reconciliations(date(2026, 7, 1), SEP_2026, RECONCILIATION_RECONCILED)
        result = self._reanchor(0, SEP_2026, "stmt-sep-2026")
        impact = PeriodImpact.objects.get(event_key=self.opening_key, revision=result.revision)
        self.assertEqual(impact.strategy, "reverse_to_no_post")  # unchanged by D2
        self.assertEqual(
            PeriodImpact.objects.filter(event_key=self.opening_key, revision=result.revision).count(), 1
        )
        self.assertEqual(self._net(self.bank_code), 0)
        self.assertEqual(JournalLine.objects.filter(amount_cents=0).count(), 0)

    # 7. An exact replay writes no second impact and posts nothing ----------------
    def test_exact_replay_records_no_extra_impact(self):
        self._open(0, AUG_2026)
        self._reconciliations(date(2026, 7, 1), AUG_2026, RECONCILIATION_RECONCILED)
        first = self._reanchor(50000, SEP_2026, "stmt-sep-2026")
        # Two handles stand: the first checkpoint's own (D3) and this command's.
        self.assertEqual(PeriodImpact.objects.filter(event_key=self.opening_key).count(), 2)
        before = self._counts()
        again = self._reanchor(50000, SEP_2026, "stmt-sep-2026")
        self.assertFalse(again.created)
        self.assertEqual(again.revision, first.revision)
        self.assertEqual(self._counts(), before)
        self.assertEqual(
            PeriodImpact.objects.filter(event_key=self.opening_key).count(), 2
        )

    # 8. The idempotent replay is resolved before the period guard, so a lock
    #    added afterwards cannot turn an exact repeat into a refusal or a new record
    def test_exact_replay_stays_a_no_op_after_the_period_is_locked(self):
        self._open(0, AUG_2026)
        first = self._reanchor(50000, SEP_2026, "stmt-sep-2026")
        self._reconciliations(date(2026, 7, 1), DEC_2026, RECONCILIATION_LOCKED)
        before = self._counts()
        again = self._reanchor(50000, SEP_2026, "stmt-sep-2026")
        self.assertFalse(again.created)
        self.assertEqual(again.revision, first.revision)
        self.assertEqual(self._counts(), before)

    # 9. D1 preserved: a stale confirmation is refused before the period guard,
    #    even when a locked range would also cover it
    def test_a_stale_confirmation_is_refused_before_the_period_guard(self):
        self._open(0, AUG_2026)
        self._reanchor(50000, SEP_2026, "stmt-sep-2026")
        self._reconciliations(date(2026, 7, 1), DEC_2026, RECONCILIATION_LOCKED)
        before = self._counts()
        with self.assertRaises(cv.CutoverConflict):
            cv.reanchor(
                account=self.bank, new_anchor_date=DEC_2026, new_closing_balance_cents=60000,
                reviewer="owner", reason="stale confirmation",
                source_ref={"kind": "statement", "ref": "stmt-dec-2026"},
                expected_revision=1,
            )
        self.assertEqual(self._counts(), before)
        self.assertEqual(JournalEntry.objects.filter(entry_type="reversal").count(), 0)

    # 10. A bridge reversal inside a locked range refuses the whole reanchor
    def _anchor_then_move_earlier(self):
        """Aug 31 2026 anchor with a Dec 2025 receipt bridged at Aug 31, then a
        verified Jan 1 2026 anchor. Because the receipt predates the new anchor,
        its balance-only offset is relocated to the new checkpoint: the Aug 31
        bridge is reversed at Aug 31 and a new bridge stands at Jan 1 2026."""
        self._open(100000, AUG_2026)
        self._backfill(on=date(2025, 12, 15))
        self._reanchor(80000, JAN_2026, "stmt-jan-2026")
        self.assertEqual(self._net(self.bank_code), 80000)

    def test_a_bridge_removal_inside_a_locked_range_refuses_the_whole_reanchor(self):
        """Moving the anchor earlier has to reverse the bridge at its own date, so
        a formally locked range covering that date refuses the whole command even
        though the new anchor date sits outside the lock. (Before the F2 fix the
        superseded bridge could survive at a date outside both anchors; no active
        bridge now stands outside the checkpoint it supports, so the guard applies
        to the command that actually reverses it.)"""
        self._open(100000, AUG_2026)
        self._backfill(on=date(2025, 12, 15))
        self._reconciliations(date(2026, 7, 1), AUG_2026, RECONCILIATION_LOCKED)
        before = self._counts()
        impacts_before = PeriodImpact.objects.count()
        with self.assertRaises(cv.CutoverBlocked) as caught:
            self._reanchor(80000, JAN_2026, "stmt-jan-2026")
        self.assertIn("formally locked", str(caught.exception))
        self.assertEqual(self._counts(), before)
        self.assertEqual(PeriodImpact.objects.count(), impacts_before)
        # Nothing partial: the Aug 31 2026 anchor and its bridge still stand.
        self.assertEqual([r.revision for r in PostingRecord.objects.filter(event_key=self.opening_key)], [1])
        self.assertEqual(self._net(self.bank_code), 100000)
        active_bridge = PostingRecord.objects.filter(event_key="recv-200::bridge").order_by("-revision").first().entry
        self.assertEqual(active_bridge.economic_date, AUG_2026)
        self.assertFalse(
            JournalEntry.objects.filter(reverses_id=active_bridge.pk, entry_type="reversal").exists()
        )

    # 11. A bridge reversal records its own impact and invalidates its own
    #     period, in addition to the command's own impact
    def test_a_bridge_removal_records_its_own_impact_and_recheck(self):
        """Period-impact bookkeeping for a bridge reversal, over deliberately
        superseding reviewed statements.

        This fixture is not the accepted preservation proof: the Jan 1 2026
        statement (80000, with the 20000 receipt dated Dec 15 2025 before it)
        contradicts the earlier Aug 31 2026 statement (100000), so the later
        dated balance is legitimately restated to 80000, and the Dec 10 2025
        statement (90000) restates it again. The canonical consistent case —
        an earlier 80000 checkpoint that reproduces the previously verified
        later 100000 exactly — is asserted in
        core.tests_m4_005_dated_checkpoint (case H). What this test owns is
        that every reversal records its own impact and recheck mark.

        Whole net after the final command is 110000 = the 90000 verified
        Dec 10 2025 anchor + the 20000 receipt now inside the covered window.
        That is the same value this test asserted before the dated fix; only
        the dates of the bridge actions changed.
        """
        self._open(100000, AUG_2026)
        self._backfill(on=date(2025, 12, 15))
        untouched = self._reconciliations(date(2026, 10, 1), date(2026, 11, 30), RECONCILIATION_RECONCILED, note="quarter four")
        bridged = self._reconciliations(date(2026, 7, 1), AUG_2026, RECONCILIATION_RECONCILED, note="august statement")
        first = self._reanchor(80000, JAN_2026, "stmt-jan-2026")
        self.assertTrue(first.created)

        # Relocating the bridge reverses it at its own economic date. That
        # reversal records its own impact and invalidates the period it touches.
        removal = PeriodImpact.objects.get(event_key="recv-200::bridge::removed", revision=1)
        self.assertEqual(removal.strategy, "cutover_removal")
        self.assertEqual((removal.date_from, removal.date_to), (AUG_2026, AUG_2026))
        self.assertEqual(removal.account_codes, [OPENING_EQUITY, self.bank_code])
        self.assertEqual(removal.actor, "owner")

        # The command impact is the one the accepted correction service already
        # wrote for this checkpoint revision; D2 does not add a second row.
        command = PeriodImpact.objects.get(event_key=self.opening_key, revision=first.revision)
        self.assertEqual(command.strategy, "reverse_and_replace")
        self.assertEqual((command.date_from, command.date_to), (JAN_2026, AUG_2026))

        bridged.refresh_from_db()
        self.assertEqual(bridged.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(bridged.prior_review["note"], "august statement")
        untouched.refresh_from_db()
        self.assertEqual(untouched.status, RECONCILIATION_RECONCILED)  # outside both ranges

        # The historical receipt stands on its own and the new anchor is verified.
        self.assertEqual(self._net(REVENUE), -20000)
        self.assertEqual(self._net(self.bank_code), 80000)

        # A further reanchor to Dec 10 2025 moves the receipt inside the covered
        # window: the relocated bridge is reversed at Jan 1 2026 with its own
        # second impact, and the whole net equals the new verified anchor.
        result = self._reanchor(90000, DEC_2025, "stmt-dec-2025")
        self.assertTrue(result.created)
        second_removal = PeriodImpact.objects.get(event_key="recv-200::bridge::removed", revision=2)
        self.assertEqual((second_removal.date_from, second_removal.date_to), (JAN_2026, JAN_2026))
        # One impact per reviewed action: the first checkpoint (D3), the first
        # reanchor and its bridge reversal, this reanchor and its bridge reversal.
        self.assertEqual(PeriodImpact.objects.count(), 5)
        self.assertEqual(
            PeriodImpact.objects.filter(event_key=self.opening_key, revision=result.revision).count(), 1
        )
        self.assertEqual(self._net(self.bank_code), 110000)  # 90000 verified + the in-window receipt

    # 12. Overlapping marks keep the original prior review, never a re-mark ------
    def test_reanchor_after_backfill_relocates_the_covering_bridge(self):
        self._open(100000, AUG_2026)
        self._backfill(on=date(2025, 11, 15))
        bridged = self._reconciliations(
            date(2026, 7, 1), AUG_2026, RECONCILIATION_RECONCILED, note="august statement"
        )
        # The verified Jan 1 2026 statement balance already includes the Nov 2025
        # receipt, so the new checkpoint is 100000, not 120000. The bridge base
        # sits before the new anchor, so the balance-only offset moves to the new
        # checkpoint: reversed at Aug 31, reposted at Jan 1.
        result = self._reanchor(100000, JAN_2026, "stmt-jan-2026")
        self.assertTrue(result.created)
        active_bridge = (
            PostingRecord.objects.filter(event_key="recv-200::bridge")
            .order_by("-revision").first().entry
        )
        self.assertEqual(active_bridge.entry_type, "bridge")
        self.assertEqual(active_bridge.economic_date, JAN_2026)
        self.assertIsNone(
            JournalEntry.objects.filter(reverses_id=active_bridge.pk, entry_type="reversal").first()
        )
        superseded_bridge = JournalEntry.objects.get(
            entry_type="bridge", economic_date=AUG_2026
        )
        self.assertIsNot(
            JournalEntry.objects.filter(reverses_id=superseded_bridge.pk, entry_type="reversal").first(),
            None,
        )
        # Whole-net invariant: opening 100000 + event 20000 - bridge 20000
        # - reversal 100000 + replacement 100000 + bridge reversal 20000
        # - relocated bridge 20000 = the verified 100000.
        self.assertEqual(self._net(self.bank_code), 100000)
        self.assertEqual(self._net(REVENUE), -20000)  # the receipt appears exactly once
        self.assertEqual(self._net(OPENING_EQUITY), -80000)  # 80000 equity + 20000 revenue = 100000 verified
        self.assertEqual(
            [r.revision for r in PostingRecord.objects.filter(event_key=self.opening_key)], [1, 2, 3]
        )
        # Exactly one impact for the command, over the old/new span; the bridge
        # reversal recorded its own, and the bridged event is unchanged.
        # (The second handle on this event key is the first checkpoint's own, D3.)
        self.assertEqual(PeriodImpact.objects.filter(event_key=self.opening_key).count(), 2)
        command = PeriodImpact.objects.get(event_key=self.opening_key, revision=result.revision)
        self.assertEqual((command.date_from, command.date_to), (JAN_2026, AUG_2026))
        self.assertEqual(PeriodImpact.objects.filter(event_key__endswith="::removed").count(), 1)
        self.assertFalse(PeriodImpact.objects.filter(event_key="recv-200").exists())
        self.assertEqual(
            [r.revision for r in PostingRecord.objects.filter(event_key="recv-200")], [1]
        )
        self.assertEqual(JournalEntry.objects.filter(entry_type="bridge").count(), 2)
        bridged.refresh_from_db()
        self.assertEqual(bridged.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(bridged.prior_review["note"], "august statement")

    def test_overlapping_marks_keep_the_original_prior_review(self):
        self._anchor_then_move_earlier()
        spanning = self._reconciliations(date(2025, 12, 1), AUG_2026, RECONCILIATION_RECONCILED, note="long statement")
        self._reanchor(90000, DEC_2025, "stmt-dec-2025")
        spanning.refresh_from_db()
        self.assertEqual(spanning.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(spanning.prior_review["status"], RECONCILIATION_RECONCILED)
        self.assertEqual(spanning.prior_review["note"], "long statement")
        # Two bridge actions now stand: the relocation reversal at Aug 31 (from
        # the Jan 1 2026 reanchor) and the removal at Jan 1 2026 (from this one).
        self.assertEqual(
            PeriodImpact.objects.filter(event_key="recv-200::bridge::removed").count(), 2
        )

    # 13. A failure after the postings rolls the whole command back ---------------
    def test_a_late_failure_rolls_back_the_reanchor_completely(self):
        self._open(0, AUG_2026)
        reconciliation = self._reconciliations(date(2026, 7, 1), AUG_2026, RECONCILIATION_RECONCILED)
        before = self._counts()
        with patch.object(corrections, "_mark_recheck", side_effect=RuntimeError("late failure")):
            with self.assertRaises(RuntimeError):
                self._reanchor(50000, SEP_2026, "stmt-sep-2026")
        self.assertEqual(self._counts(), before)
        # The surviving handle is the first checkpoint's own (D3), recorded before
        # this command began; the failed command left none behind.
        self.assertEqual(PeriodImpact.objects.count(), 1)
        self.assertEqual(PeriodImpact.objects.get(revision=1).strategy, "opening_checkpoint")
        self.assertEqual([r.revision for r in PostingRecord.objects.filter(event_key=self.opening_key)], [1])
        self.assertEqual(self._net(self.bank_code), 0)
        reconciliation.refresh_from_db()
        self.assertEqual(reconciliation.status, RECONCILIATION_RECONCILED)
