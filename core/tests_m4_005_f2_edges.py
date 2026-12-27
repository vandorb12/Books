"""M4-005 F2 edges: multi-move dated chains and reversal-date replay identity.

Controlling documents: M0_CUTOVER_CONTRACT.md (full reconstruction "replaces the
cutover anchor/bridges through explicit linked reversal and new opening
entries"), M0_POSTING_RULES.md:37 (anchor at the verified statement closing
balance/date, backfill must not duplicate it), M4_004_TICKET.md (corrections are
explicit and immutable; a replay is exact-identity or refused), and the
completed-diff review of 79601ad recorded in M4_PROGRESS (7aa7fc7).

The invariant is the one the checkpoint already claims:

    cumulative(<= checkpoint date) == verified closing balance at that date
    after the anchor: cumulative == anchor balance + events in (anchor, date]

A whole-net sum over all dates cannot prove it: it hides a superseded opening
whose balance stays live across the standing checkpoint. These are dated
regressions against the real service functions, not UI paths.
"""
from datetime import date

from core import ledger_corrections as corrections
from core import ledger_cutover as cv
from core.models import LedgerAccount
from core.tests_m4_005_dated_checkpoint import DatedCheckpointFixture

OPENING_EQUITY = "3000"
AUG_2026 = date(2026, 8, 31)
JAN_2026 = date(2026, 1, 1)
FEB1_2026 = date(2026, 2, 1)
FEB_2026 = date(2026, 2, 15)
MAR_2026 = date(2026, 3, 1)
NOV_2026 = date(2026, 11, 15)
DEC_2025 = date(2025, 12, 15)
DEC_2026 = date(2026, 12, 31)


class DatedChainTest(DatedCheckpointFixture):
    """Repeated reanchors of one account with no events at all: every date in
    the ledger is a verified checkpoint balance, so every dated cumulative is
    determined and must match the verified balance that stands for it."""

    def test_four_no_event_anchors_keep_cumulative_at_the_standing_checkpoint(self):
        # Aug 31 100000 -> Jan 1 100000 (earlier) -> Dec 31 100000 (later)
        # -> Mar 1 100000 (earlier). The later move reverses the Jan 1 opening at
        # Dec 31, so Jan 1 stays live until Dec 31; the Mar 1 move must not simply
        # add another opening on top of it.
        self._open(100000, AUG_2026)
        self._reanchor(100000, JAN_2026)
        self._reanchor(100000, DEC_2026)
        self._reanchor(100000, MAR_2026)

        self.assertEqual(self._cum(self.bank_code, date(2025, 12, 31)), 0)
        self.assertEqual(self._cum(self.bank_code, JAN_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, FEB_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, MAR_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, DEC_2026), 100000)
        self.assertEqual(self._cum("3000", DEC_2026), -100000)  # one opening equity
        self.assertEqual(self._cum("4000", DEC_2026), 0)  # no invented income
        anchor = self._anchor()
        self.assertEqual(anchor["economic_date"], MAR_2026)
        self.assertEqual(anchor["closing_balance_cents"], 100000)

    def test_four_anchors_with_distinct_balances_are_dated_correct(self):
        self._open(100000, AUG_2026)
        self._reanchor(70000, JAN_2026)
        self._reanchor(120000, DEC_2026)
        self._reanchor(90000, MAR_2026)

        self.assertEqual(self._cum(self.bank_code, JAN_2026), 70000)
        self.assertEqual(self._cum(self.bank_code, FEB_2026), 70000)
        self.assertEqual(self._cum(self.bank_code, MAR_2026), 90000)
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 90000)
        self.assertEqual(self._cum(self.bank_code, DEC_2026), 90000)

    def test_inverse_chain_later_then_earlier_then_later_is_dated_correct(self):
        # The inverse direction: Aug 31 -> Dec 31 (later) -> Jan 1 (earlier,
        # crossing the whole span) -> Mar 1 (later). The Jan 1 move must end the
        # Aug 31 carry that the later move left standing at Dec 31.
        self._open(100000, AUG_2026)
        self._reanchor(100000, DEC_2026)
        self._reanchor(100000, JAN_2026)
        self._reanchor(100000, MAR_2026)

        self.assertEqual(self._cum(self.bank_code, JAN_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, MAR_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, DEC_2026), 100000)

    def test_a_later_reanchor_after_the_standing_checkpoint_stays_dated_correct(self):
        self._open(100000, AUG_2026)
        self._reanchor(100000, JAN_2026)
        self._reanchor(100000, DEC_2026)
        self._reanchor(100000, MAR_2026)
        self._reanchor(100000, NOV_2026)

        self.assertEqual(self._cum(self.bank_code, JAN_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, MAR_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, DEC_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, NOV_2026), 100000)
        self.assertEqual(self._anchor()["economic_date"], NOV_2026)

    def test_zero_checkpoint_inside_a_carried_window_is_dated_correct(self):
        # The verified-zero branch (reverse_to_no_post) and the zero-to-positive
        # branch must obey the same dated rule as the replacement branch.
        self._open(100000, AUG_2026)
        self._reanchor(100000, JAN_2026)
        self._reanchor(0, DEC_2026)
        self.assertEqual(self._cum(self.bank_code, DEC_2026), 0)
        self._reanchor(100000, MAR_2026)

        self.assertEqual(self._cum(self.bank_code, JAN_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, MAR_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, DEC_2026), 100000)
        anchor = self._anchor()
        self.assertEqual((anchor["economic_date"], anchor["closing_balance_cents"]),
                         (MAR_2026, 100000))

    def test_card_chain_keeps_the_liability_cumulative_at_the_standing_checkpoint(self):
        self._open(50000, AUG_2026, account=self.card)
        self._reanchor(50000, JAN_2026, account=self.card)
        self._reanchor(50000, DEC_2026, account=self.card)
        self._reanchor(50000, MAR_2026, account=self.card)

        for on in (JAN_2026, MAR_2026, AUG_2026, DEC_2026):
            self.assertEqual(self._cum(self.card_code, on, liability=True), 50000)

    def test_inverse_chain_with_distinct_balances_supersedes_the_effective_carry(self):
        # Aug 31 100000 -> Dec 31 120000 (later) -> Mar 1 90000 (earlier, crossing
        # the Aug carry). The three verified balances cannot all stand on one dated
        # basis at once: the current anchor governs from its date, and the superseded
        # Aug carry is ended through an explicit linked correction of the future
        # removal reversal, never by double-reversing the original opening.
        self._open(100000, AUG_2026)
        self._reanchor(120000, DEC_2026)
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 100000)  # still live
        self.assertEqual(self._cum(self.bank_code, DEC_2026), 120000)
        self._reanchor(90000, MAR_2026)

        self.assertEqual(self._cum(self.bank_code, MAR_2026), 90000)
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 90000)
        self.assertEqual(self._cum(self.bank_code, DEC_2026), 90000)
        self.assertEqual(self._cum("4000", DEC_2026), 0)      # no invented income
        self.assertEqual(self._cum("3000", DEC_2026), -90000)  # one current opening
        anchor = self._anchor()
        self.assertEqual((anchor["economic_date"], anchor["closing_balance_cents"]),
                         (MAR_2026, 90000))
        # The superseded Aug 31 verification is retained, immutable and linked.
        original = cv.JournalEntry.objects.get(
            posting_record__event_key=cv._opening_event_key(self.bank),
            entry_type="opening", economic_date=AUG_2026,
        )
        self.assertTrue(cv.JournalEntry.objects.filter(reverses=original).exists())
        self.assertTrue(any(l.amount_cents == 100000 for l in original.lines.all()))

    def test_a_lock_over_a_moved_carry_end_date_refuses_the_reanchor(self):
        # The date a moved carry end now stands on is part of the affected period,
        # so a formally locked reconciliation there refuses the whole command
        # atomically: nothing is posted, no chain is half-moved.
        self._open(100000, AUG_2026)
        self._reanchor(100000, DEC_2026)
        self._lock(date(2026, 8, 1), AUG_2026)  # where the Aug carry must now end
        before = self._counts()
        with self.assertRaises(cv.CutoverBlocked):
            self._reanchor(100000, JAN_2026)
        self.assertEqual(self._counts(), before)
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, DEC_2026), 100000)

    def test_bridged_chain_survives_repeated_relocation_and_removal(self):        # A pre-anchor receipt keeps its income exactly once while its
        # balance-only offset relocates as the checkpoint relocates.
        self._open(100000, AUG_2026)
        self._backfill(DEC_2025)
        self._reanchor(100000, MAR_2026)   # bridge relocates to Mar 1
        self._reanchor(100000, DEC_2026)   # later move: bridge stays at Mar 1
        self._reanchor(100000, FEB1_2026)  # earlier move: bridge relocates again

        self.assertEqual(self._cum(self.bank_code, date(2025, 12, 14)), 0)
        self.assertEqual(self._cum(self.bank_code, DEC_2025), 20000)
        self.assertEqual(self._cum(self.bank_code, FEB1_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, MAR_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, DEC_2026), 100000)
        self.assertEqual(self._cum("4000", DEC_2026), -20000)  # receipt counted once
        active = cv._current_revision("recv-200::bridge", "default").entry
        self.assertEqual(active.entry_type, "bridge")
        self.assertEqual(active.economic_date, FEB1_2026)

    def test_a_carry_end_moved_many_times_is_still_the_active_carry_end(self):
        # Independent review of 7ee747 (2026-11-25): a carry end an earlier reanchor
        # already moved is a correction replacing the previous carry end. Recognising
        # only a one-step-deep replacement left a twice-moved carry end invisible, so a
        # reanchored dated checkpoint double-counted the verified balance (cumulative
        # 200000 instead of 100000 at and after the new anchor). The chain role must
        # resolve the active carry end at any depth, and the mirror reversals that net
        # the superseded carry ends must never be moved again.
        self._open(100000, AUG_2026)
        moves = [
            JAN_2026, DEC_2026, MAR_2026, date(2026, 11, 1), FEB1_2026,
            date(2026, 10, 1), date(2026, 1, 15), date(2026, 9, 1),
            date(2026, 1, 10), date(2026, 7, 1), date(2026, 1, 5),
        ]
        for on in moves:
            self._reanchor(100000, on)
            self.assertEqual(self._cum(self.bank_code, on), 100000,
                             f"standing checkpoint wrong after move to {on}")
            self.assertEqual(self._cum(self.bank_code, DEC_2026), 100000,
                             f"verified balance double-counted after move to {on}")

        anchor = self._anchor()
        self.assertEqual((anchor["economic_date"], anchor["closing_balance_cents"]),
                         (date(2026, 1, 5), 100000))
        # Every date in the ledger is a verified 100000 checkpoint on the current
        # corrected basis: no window double-counts and none loses the balance.
        for on in (date(2026, 1, 1), date(2026, 1, 10), date(2026, 1, 15), FEB1_2026,
                   MAR_2026, date(2026, 7, 1), AUG_2026, date(2026, 9, 1),
                   date(2026, 10, 1), date(2026, 11, 1)):
            self.assertEqual(self._cum(self.bank_code, on), 100000,
                             f"dated view wrong at {on}")
        self.assertEqual(self._cum(self.bank_code, date(2025, 12, 31)), 0)
        self.assertEqual(self._cum("3000", DEC_2026), -100000)  # exactly one live opening
        self.assertEqual(self._cum("4000", DEC_2026), 0)  # no invented income
        # The original Aug 31 verification is still there, immutable and linked.
        self.assertTrue(cv.JournalEntry.objects.filter(
            posting_record__event_key=cv._opening_event_key(self.bank),
            entry_type="opening", economic_date=AUG_2026,
        ).exists())

    def test_a_deep_chain_with_distinct_balances_stays_dated_correct(self):
        # The same deep relocation with a different verified balance at every step:
        # the current anchor governs from its date, and each superseded carry ends
        # exactly once, whatever depth its replacement chain reached.
        self._open(100000, AUG_2026)
        moves = [
            (70000, JAN_2026), (120000, DEC_2026), (90000, MAR_2026),
            (80000, date(2026, 11, 1)), (60000, FEB1_2026), (75000, date(2026, 1, 15)),
            (55000, date(2026, 9, 1)), (65000, date(2026, 1, 10)),
            (70000, date(2026, 7, 1)), (50000, date(2026, 1, 5)),
        ]
        for cents, on in moves:
            self._reanchor(cents, on)
            self.assertEqual(self._cum(self.bank_code, on), cents,
                             f"standing checkpoint wrong after move to {on}")
            self.assertEqual(self._cum(self.bank_code, DEC_2026), cents,
                             f"verified balance double-counted after move to {on}")
        anchor = self._anchor()
        self.assertEqual((anchor["economic_date"], anchor["closing_balance_cents"]),
                         (date(2026, 1, 5), 50000))
        self.assertEqual(self._cum(self.bank_code, date(2025, 12, 31)), 0)
        self.assertEqual(self._cum("3000", DEC_2026), -50000)  # exactly one live opening
        self.assertEqual(self._cum("4000", DEC_2026), 0)  # no invented income


class ReversalDateReplayTest(DatedCheckpointFixture):
    """``reversal_economic_date`` decides where a linked reversal stands, so it is
    part of the reviewed facts. A replay that changes it is not the same command
    and must be refused without writing anything."""

    def _opening_key(self, account=None):
        return cv._opening_event_key(account or self.bank)

    def _replacement(self, cents):
        bank = LedgerAccount.objects.get(source_account=self.bank)
        equity = LedgerAccount.objects.get(code=OPENING_EQUITY)
        return [
            {"account_id": bank.pk, "direction": "debit", "amount_cents": cents},
            {"account_id": equity.pk, "direction": "credit", "amount_cents": cents},
        ]

    def _ref(self, tag):
        return [{"kind": "statement", "ref": f"stmt-{tag}"}]

    def _chain(self, event_key):
        return {
            "reversals": list(
                cv.JournalEntry.objects.filter(
                    posting_record__event_key=event_key, entry_type="reversal"
                ).order_by("id", "economic_date").values_list("economic_date", flat=True)
            ),
            "links": list(
                cv.JournalEntry.objects.filter(
                    posting_record__event_key=event_key
                ).order_by("id").values_list("entry_type", "reverses_id", "replaces_id")
            ),
        }

    def _replace(self, event_key, *, economic_date, reversal_date=None):
        kwargs = {} if reversal_date is None else {"reversal_economic_date": reversal_date}
        return corrections.reverse_and_replace(
            event_key, target_revision=1, replacement_lines=self._replacement(80000),
            actor="owner", reason="reverified statement", economic_date=economic_date,
            source_refs=self._ref(economic_date.isoformat()), **kwargs,
        )

    def test_reverse_and_replace_changed_reversal_date_conflicts_without_writing(self):
        self._open(100000, AUG_2026)
        key = self._opening_key()
        first = self._replace(key, economic_date=JAN_2026, reversal_date=DEC_2026)
        self.assertTrue(first.created)
        before_entries, before_reversals = self._counts()
        chain_before = self._chain(key)

        with self.assertRaises(corrections.LedgerCorrectionConflict):
            self._replace(key, economic_date=JAN_2026, reversal_date=NOV_2026)

        self.assertEqual(self._counts(), (before_entries, before_reversals))
        self.assertEqual(self._chain(key), chain_before)
        self.assertEqual(
            cv.JournalEntry.objects.get(pk=first.reversal_entry_id).economic_date, DEC_2026
        )

    def test_reverse_and_replace_identical_replay_with_explicit_date_stays_noop(self):
        self._open(100000, AUG_2026)
        key = self._opening_key()
        first = self._replace(key, economic_date=JAN_2026, reversal_date=DEC_2026)
        before = self._counts()
        chain_before = self._chain(key)

        again = self._replace(key, economic_date=JAN_2026, reversal_date=DEC_2026)

        self.assertFalse(again.created)
        self.assertEqual(again.reversal_entry_id, first.reversal_entry_id)
        self.assertEqual(self._counts(), before)
        self.assertEqual(self._chain(key), chain_before)

    def test_reverse_and_replace_default_reversal_date_replay_is_exact(self):
        # Generic default: the reversal carries the reviewed correction date.
        # Replaying with that same date spelled out is the same command; replaying
        # with a different explicit date is a different command.
        self._open(100000, DEC_2025)
        key = self._opening_key(account=self.bank)
        first = self._replace(key, economic_date=JAN_2026)
        self.assertTrue(first.created)
        self.assertEqual(
            cv.JournalEntry.objects.get(pk=first.reversal_entry_id).economic_date, JAN_2026
        )
        before = self._counts()
        chain_before = self._chain(key)

        same = self._replace(key, economic_date=JAN_2026, reversal_date=JAN_2026)
        self.assertFalse(same.created)
        self.assertEqual(self._counts(), before)
        self.assertEqual(self._chain(key), chain_before)

        with self.assertRaises(corrections.LedgerCorrectionConflict):
            self._replace(key, economic_date=JAN_2026, reversal_date=DEC_2025)
        self.assertEqual(self._counts(), before)
        self.assertEqual(self._chain(key), chain_before)

    def test_reverse_to_no_post_changed_reversal_date_conflicts_without_writing(self):
        self._open(100000, AUG_2026)
        key = self._opening_key()
        first = corrections.reverse_to_no_post(
            key, target_revision=1, actor="owner", reason="verified zero",
            economic_date=JAN_2026, reversal_economic_date=AUG_2026,
            source_refs=self._ref("zero"),
        )
        self.assertTrue(first.created)
        before = self._counts()
        chain_before = self._chain(key)

        with self.assertRaises(corrections.LedgerCorrectionConflict):
            corrections.reverse_to_no_post(
                key, target_revision=1, actor="owner", reason="verified zero",
                economic_date=JAN_2026, reversal_economic_date=DEC_2026,
                source_refs=self._ref("zero"),
            )

        self.assertEqual(self._counts(), before)
        self.assertEqual(self._chain(key), chain_before)
        self.assertEqual(
            cv.JournalEntry.objects.get(pk=first.reversal_entry_id).economic_date, AUG_2026
        )

    def test_reverse_to_no_post_identical_replay_stays_noop(self):
        self._open(100000, AUG_2026)
        key = self._opening_key()
        first = corrections.reverse_to_no_post(
            key, target_revision=1, actor="owner", reason="verified zero",
            economic_date=JAN_2026, reversal_economic_date=AUG_2026,
            source_refs=self._ref("zero"),
        )
        before = self._counts()
        chain_before = self._chain(key)

        again = corrections.reverse_to_no_post(
            key, target_revision=1, actor="owner", reason="verified zero",
            economic_date=JAN_2026, reversal_economic_date=AUG_2026,
            source_refs=self._ref("zero"),
        )

        self.assertFalse(again.created)
        self.assertEqual(again.reversal_entry_id, first.reversal_entry_id)
        self.assertEqual(self._counts(), before)
        self.assertEqual(self._chain(key), chain_before)

    def test_reverse_to_no_post_default_reversal_date_replay_is_exact(self):
        self._open(100000, DEC_2025)
        key = self._opening_key()
        first = corrections.reverse_to_no_post(
            key, target_revision=1, actor="owner", reason="verified zero",
            economic_date=JAN_2026, source_refs=self._ref("zero"),
        )
        self.assertTrue(first.created)
        self.assertEqual(
            cv.JournalEntry.objects.get(pk=first.reversal_entry_id).economic_date, JAN_2026
        )
        before = self._counts()
        chain_before = self._chain(key)

        same = corrections.reverse_to_no_post(
            key, target_revision=1, actor="owner", reason="verified zero",
            economic_date=JAN_2026, reversal_economic_date=JAN_2026,
            source_refs=self._ref("zero"),
        )
        self.assertFalse(same.created)
        self.assertEqual(self._counts(), before)
        self.assertEqual(self._chain(key), chain_before)

        with self.assertRaises(corrections.LedgerCorrectionConflict):
            corrections.reverse_to_no_post(
                key, target_revision=1, actor="owner", reason="verified zero",
                economic_date=JAN_2026, reversal_economic_date=DEC_2025,
                source_refs=self._ref("zero"),
            )
        self.assertEqual(self._counts(), before)
        self.assertEqual(self._chain(key), chain_before)
