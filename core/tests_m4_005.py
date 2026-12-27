"""M4-005 acceptance tests: opening positions, backfill bridges, reanchor and
the readable journal / trial-balance diagnostic.

Controlling document: M4_005_TICKET.md synthetic acceptance and
M0_CUTOVER_CONTRACT.md (Registers/checkpoints/backfill, Coverage). Money is
integer cents. No manual journal editor (OPEN M4-UI-001); every posting goes
through core.posting.

The final section covers the zero-balance cutover range: a legitimate zero
business opening balance is an explicit no-post decision, and backfill,
correction, removal and reanchor in both directions work from the preserved
checkpoint metadata without inventing zero-amount journal lines.
"""
from datetime import date

from django.core.exceptions import ValidationError
from django.test import TestCase

from core import ledger, ledger_cutover as cv, posting
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    CURRENCY_USD,
    FinancialAccount,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_PERSONAL,
    PeriodImpact,
    PostingRecord,
    RECONCILIATION_LOCKED,
    StatementReconciliation,
)

REVENUE = "4000"
OPENING_EQUITY = "3000"


def _fa(name, account_type=ACCOUNT_TYPE_CHECKING, ownership=OWNERSHIP_BUSINESS):
    return FinancialAccount.objects.create(
        name=name, account_type=account_type, ownership=ownership
    )


class CutoverTest(TestCase):
    def setUp(self):
        self.bank = _fa("Business Checking")
        self.card = _fa("Business Card", ACCOUNT_TYPE_CREDIT_CARD)
        self.personal_card = _fa(
            "Personal Card", ACCOUNT_TYPE_CREDIT_CARD, OWNERSHIP_PERSONAL
        )
        ledger.ensure_chart()
        self.bank_code = LedgerAccount.objects.get(source_account=self.bank).code
        self.card_code = LedgerAccount.objects.get(source_account=self.card).code
        self.source = {"kind": "statement", "ref": "stmt-aug-2026"}

    def _net(self, code):
        debit = sum(
            l.amount_cents
            for l in JournalLine.objects.filter(account__code=code, direction="debit")
        )
        credit = sum(
            l.amount_cents
            for l in JournalLine.objects.filter(account__code=code, direction="credit")
        )
        return debit - credit

    def _open_bank(self, balance=100000, on=date(2026, 8, 31)):
        return cv.record_opening_position(
            account=self.bank, closing_balance_cents=balance, economic_date=on,
            source_ref=self.source, reviewer="owner",
        )

    def _backfill_200(self, on=date(2026, 2, 15)):
        return cv.record_backfill_batch(
            account=self.bank, anchor_date=date(2026, 8, 31), batch_key="bf-2026",
            items=[{
                "event_key": "recv-200",
                "economic_date": on,
                "reason": "reviewed earlier receipt",
                "source_ref": {"kind": "invoice", "ref": "inv-200"},
                "lines": [
                    {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk, "direction": "debit", "amount_cents": 20000},
                    {"account_id": LedgerAccount.objects.get(code=REVENUE).pk, "direction": "credit", "amount_cents": 20000},
                ],
            }],
            reviewer="owner",
        )

    # Synthetic acceptance 1 -----------------------------------------------
    def test_bank_opening_with_earlier_receipt_bridge(self):
        self._open_bank()
        self._backfill_200()
        # Aug 31 balance stays $1,000; historical revenue is $200.
        self.assertEqual(self._net(self.bank_code), 100000)
        self.assertEqual(self._net(REVENUE), -20000)
        # Exactly one balance-only bridge offsets the receipt at the anchor.
        bridge = JournalEntry.objects.get(entry_type="bridge")
        self.assertTrue(
            JournalLine.objects.filter(entry=bridge, account__code=self.bank_code, direction="credit", amount_cents=20000).exists()
        )
        self.assertTrue(
            JournalLine.objects.filter(entry=bridge, account__code=OPENING_EQUITY, direction="debit", amount_cents=20000).exists()
        )

    # Synthetic acceptance 2 -----------------------------------------------
    def test_repeat_batch_posts_nothing_new(self):
        self._open_bank()
        self._backfill_200()
        before = JournalEntry.objects.count()
        self._backfill_200()
        self.assertEqual(JournalEntry.objects.count(), before)

    def test_failed_batch_leaves_no_partial_bridge_or_event(self):
        self._open_bank()
        before = JournalEntry.objects.count()
        with self.assertRaises(posting.PostingImbalanceError):
            cv.record_backfill_batch(
                account=self.bank, anchor_date=date(2026, 8, 31), batch_key="bf-bad",
                items=[{
                    "event_key": "recv-bad",
                    "economic_date": date(2026, 2, 15),
                    "lines": [
                        {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk, "direction": "debit", "amount_cents": 20000},
                        {"account_id": LedgerAccount.objects.get(code=REVENUE).pk, "direction": "credit", "amount_cents": 15000},
                    ],
                }],
                reviewer="owner",
            )
        self.assertEqual(JournalEntry.objects.count(), before)
        self.assertFalse(PostingRecord.objects.filter(event_key="recv-bad").exists())

    def test_changed_batch_facts_are_a_correction_not_fresh_history(self):
        self._open_bank()
        self._backfill_200()
        before = JournalEntry.objects.count()
        with self.assertRaises(posting.PostingConflict):
            cv.record_backfill_batch(
                account=self.bank, anchor_date=date(2026, 8, 31), batch_key="bf-2026",
                items=[{
                    "event_key": "recv-200",
                    "economic_date": date(2026, 2, 15),
                    "lines": [
                        {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk, "direction": "debit", "amount_cents": 25000},
                        {"account_id": LedgerAccount.objects.get(code=REVENUE).pk, "direction": "credit", "amount_cents": 25000},
                    ],
                }],
                reviewer="owner",
            )
        self.assertEqual(JournalEntry.objects.count(), before)

    # Synthetic acceptance 3 -----------------------------------------------
    def test_card_opening_uses_liability_direction(self):
        cv.record_opening_position(
            account=self.card, closing_balance_cents=50000, economic_date=date(2026, 8, 31),
            source_ref={"kind": "statement", "ref": "stmt-card"}, reviewer="owner",
        )
        # Card opening credits the liability and debits Opening Equity.
        self.assertEqual(self._net(self.card_code), -50000)
        self.assertEqual(self._net(OPENING_EQUITY), 50000)

    def test_personal_card_opening_creates_no_business_liability(self):
        result = cv.record_opening_position(
            account=self.personal_card, closing_balance_cents=50000, economic_date=date(2026, 8, 31),
            source_ref={"kind": "statement", "ref": "stmt-personal"}, reviewer="owner",
        )
        self.assertIsNone(result.entry_id)
        self.assertIsNone(LedgerAccount.objects.filter(source_account=self.personal_card).first())
        # The checkpoint identity is preserved as a no-post decision, not a journal.
        self.assertEqual(PostingRecord.objects.get(event_key=result.event_key).status, "no_post")
        self.assertEqual(JournalEntry.objects.count(), 0)

    # Synthetic acceptance 4 -----------------------------------------------
    def test_correct_backfilled_event_corrects_bridge_atomically(self):
        self._open_bank()
        self._backfill_200()
        cv.correct_backfill_event(
            account=self.bank, item_event_key="recv-200", target_revision=1,
            replacement_lines=[
                {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk, "direction": "debit", "amount_cents": 15000},
                {"account_id": LedgerAccount.objects.get(code=REVENUE).pk, "direction": "credit", "amount_cents": 15000},
            ],
            reviewer="owner", reason="receipt was $150 not $200",
            anchor_date=date(2026, 8, 31),
        )
        # Anchor still $1,000 and net historical revenue $150.
        self.assertEqual(self._net(self.bank_code), 100000)
        self.assertEqual(self._net(REVENUE), -15000)
        # All revisions visible: original event, its reversal+replacement, and the
        # original bridge, its reversal and its corrected bridge.
        self.assertTrue(
            JournalLine.objects.filter(account__code=REVENUE, direction="credit", amount_cents=20000).exists()
        )
        self.assertTrue(
            JournalLine.objects.filter(account__code=REVENUE, direction="credit", amount_cents=15000).exists()
        )
        # Bridge corrected to $150 offset: the original bridge is replaced by a
        # linked correction entry that credits the bank 15000.
        original_bridge = JournalEntry.objects.get(entry_type="bridge")
        replacement_bridge = original_bridge.replaced_by.first()
        self.assertIsNotNone(replacement_bridge)
        self.assertTrue(
            JournalLine.objects.filter(entry=replacement_bridge, account__code=self.bank_code, direction="credit", amount_cents=15000).exists()
        )

    def test_correct_backfill_failure_leaves_no_partial_bridge(self):
        self._open_bank()
        self._backfill_200()
        # Lock the anchor period so the bridge correction is refused; the event
        # correction must then roll back with it (no half-corrected state).
        StatementReconciliation.objects.create(
            account=self.bank, period_start=date(2026, 8, 1), period_end=date(2026, 8, 31),
            status=RECONCILIATION_LOCKED, reviewed_by="owner",
        )
        before = JournalEntry.objects.count()
        with self.assertRaises(ValidationError):
            cv.correct_backfill_event(
                account=self.bank, item_event_key="recv-200", target_revision=1,
                replacement_lines=[
                    {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk, "direction": "debit", "amount_cents": 15000},
                    {"account_id": LedgerAccount.objects.get(code=REVENUE).pk, "direction": "credit", "amount_cents": 15000},
                ],
                reviewer="owner", reason="bridge blocked", anchor_date=date(2026, 8, 31),
            )
        # No residue from a failed correction: the original 3-entry state stands.
        self.assertEqual(JournalEntry.objects.count(), before)

    # Synthetic acceptance 5 -----------------------------------------------
    def test_reanchor_to_verified_january_1(self):
        self._open_bank()
        self._backfill_200()
        cv.reanchor(
            account=self.bank, new_anchor_date=date(2026, 1, 1),
            new_closing_balance_cents=80000, reviewer="owner",
            reason="reanchor to verified January 1", source_ref={"kind": "statement", "ref": "stmt-jan-2026"},
        )
        # Same verified later (August 31) balance reproduced.
        self.assertEqual(self._net(self.bank_code), 100000)
        # Historical income appears once, never duplicated.
        self.assertEqual(self._net(REVENUE), -20000)
        # New verified opening at the new anchor is explicit: the old opening is
        # replaced by a linked correction entry dated at the new anchor.
        old_opening = JournalEntry.objects.get(entry_type="opening")
        new_opening = old_opening.replaced_by.first()
        self.assertIsNotNone(new_opening)
        self.assertEqual(new_opening.economic_date, date(2026, 1, 1))
        self.assertTrue(
            JournalLine.objects.filter(entry=new_opening, account__code=self.bank_code, direction="debit", amount_cents=80000).exists()
        )
        # The old August 31 bridge was explicitly reversed (removed), not hidden.
        self.assertTrue(
            JournalEntry.objects.filter(entry_type="reversal").exists()
        )

    # Synthetic acceptance 6 -----------------------------------------------
    def test_late_anchor_does_not_assert_full_year_coverage(self):
        self._open_bank()
        # A late-year anchor alone creates no full-year reconciliation and no
        # completeness claim; M6 owns coverage/reconciliation.
        self.assertEqual(
            StatementReconciliation.objects.filter(
                account=self.bank, period_start__lte=date(2026, 1, 1)
            ).count(),
            0,
        )
        diagnostic = cv.trial_balance()
        # The ledger balances, but that is not a coverage-complete assertion.
        self.assertTrue(diagnostic["balanced"])
        self.assertGreaterEqual(diagnostic["balance_only_entry_count"], 1)

    # Readable journal + trial balance -------------------------------------
    def test_inspect_journal_is_read_only_and_labels_balance_only(self):
        self._open_bank()
        self._backfill_200()
        before = JournalEntry.objects.count()
        rows = list(cv.inspect_journal(account=self.bank))
        self.assertEqual(JournalEntry.objects.count(), before)  # inspection posts nothing
        kinds = {r["entry_type"] for r in rows}
        self.assertIn("opening", kinds)
        self.assertIn("bridge", kinds)
        for r in rows:
            if r["entry_type"] in ("opening", "bridge"):
                self.assertTrue(r["balance_only"])
            else:
                self.assertFalse(r["balance_only"])
        receipt = next(r for r in rows if r["entry_type"] == "normal")
        self.assertEqual(receipt["source_refs"][0]["ref"], "inv-200")

    def test_trial_balance_balances_and_excludes_balance_only(self):
        self._open_bank()
        self._backfill_200()
        diagnostic = cv.trial_balance()
        self.assertTrue(diagnostic["balanced"])
        self.assertEqual(diagnostic["total_debit"], diagnostic["total_credit"])
        # Operating income reflects only the $200 receipt, not the bridge/opening.
        self.assertEqual(diagnostic["income_net_cents"], 20000)
        self.assertEqual(diagnostic["expense_net_cents"], 0)
        self.assertGreaterEqual(diagnostic["balance_only_entry_count"], 2)

    # Review finding #4a: backfill bound to a verified opening checkpoint ------
    def test_backfill_requires_matching_verified_opening(self):
        before = JournalEntry.objects.count()
        # No opening checkpoint at all: backfill fails closed, posts nothing.
        with self.assertRaises(cv.CutoverNotFound):
            self._backfill_200()
        self.assertEqual(JournalEntry.objects.count(), before)

        self._open_bank()
        after_opening = JournalEntry.objects.count()
        # Anchor date that does not match the verified checkpoint date.
        with self.assertRaises(cv.CutoverError):
            cv.record_backfill_batch(
                account=self.bank, anchor_date=date(2026, 9, 30), batch_key="bf-mismatch",
                items=[{
                    "event_key": "recv-mismatch",
                    "economic_date": date(2026, 2, 15),
                    "lines": [
                        {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk, "direction": "debit", "amount_cents": 20000},
                        {"account_id": LedgerAccount.objects.get(code=REVENUE).pk, "direction": "credit", "amount_cents": 20000},
                    ],
                }],
                reviewer="owner",
            )
        self.assertEqual(JournalEntry.objects.count(), after_opening)

        # An item on or after the anchor belongs in the covered window, not backfill.
        with self.assertRaises(cv.CutoverError):
            cv.record_backfill_batch(
                account=self.bank, anchor_date=date(2026, 8, 31), batch_key="bf-late",
                items=[{
                    "event_key": "recv-late",
                    "economic_date": date(2026, 8, 31),
                    "lines": [
                        {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk, "direction": "debit", "amount_cents": 20000},
                        {"account_id": LedgerAccount.objects.get(code=REVENUE).pk, "direction": "credit", "amount_cents": 20000},
                    ],
                }],
                reviewer="owner",
            )
        self.assertEqual(JournalEntry.objects.count(), after_opening)

    # Review finding #4b: reanchor reverses a corrected bridge -----------------
    def test_reanchor_after_correction_leaves_no_active_bridge(self):
        self._open_bank()
        self._backfill_200()
        cv.correct_backfill_event(
            account=self.bank, item_event_key="recv-200", target_revision=1,
            replacement_lines=[
                {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk, "direction": "debit", "amount_cents": 15000},
                {"account_id": LedgerAccount.objects.get(code=REVENUE).pk, "direction": "credit", "amount_cents": 15000},
            ],
            reviewer="owner", reason="receipt was $150 not $200",
            anchor_date=date(2026, 8, 31),
        )
        # Reanchor to a verified January 1 balance; the corrected event now sits
        # inside the covered window, so its (corrected) bridge must be removed.
        cv.reanchor(
            account=self.bank, new_anchor_date=date(2026, 1, 1),
            new_closing_balance_cents=85000, reviewer="owner",
            reason="reanchor to verified January 1", source_ref={"kind": "statement", "ref": "stmt-jan-2026"},
        )
        # Later verified balance reproduced (850 opening + 150 event = 1000);
        # historical income appears once at $150, never duplicated.
        self.assertEqual(self._net(self.bank_code), 100000)
        self.assertEqual(self._net(REVENUE), -15000)
        # The corrected bridge is explicitly reversed, not left active.
        original_bridge = JournalEntry.objects.get(entry_type="bridge")
        corrected_bridge = original_bridge.replaced_by.first()
        self.assertIsNotNone(corrected_bridge)
        self.assertTrue(
            JournalEntry.objects.filter(
                reverses_id=corrected_bridge.pk, entry_type="reversal"
            ).exists()
        )
        # Retry is idempotent: nothing new posts and the balance is unchanged.
        before = JournalEntry.objects.count()
        cv.reanchor(
            account=self.bank, new_anchor_date=date(2026, 1, 1),
            new_closing_balance_cents=85000, reviewer="owner",
            reason="reanchor retry", source_ref={"kind": "statement", "ref": "stmt-jan-2026"},
        )
        self.assertEqual(JournalEntry.objects.count(), before)
        self.assertEqual(self._net(self.bank_code), 100000)
        self.assertEqual(self._net(REVENUE), -15000)

    # --- Zero-balance checkpoint regressions ----------------------------------
    # A legitimate zero business opening balance is recorded as an explicit
    # no-post decision. It is still a verified checkpoint: backfill bridges,
    # corrections, removals and reanchor in both directions must work from the
    # preserved checkpoint metadata, never by requiring a journal or by inventing
    # zero-amount journal lines, and the coverage claim must stay visible.

    def _zero_opening(self, on=date(2026, 8, 31)):
        return cv.record_opening_position(
            account=self.bank, closing_balance_cents=0, economic_date=on,
            source_ref=self.source, reviewer="owner",
        )

    def _opening_key(self):
        return f"opening::{self.bank.pk}"

    def _counts(self):
        return JournalEntry.objects.count(), PostingRecord.objects.count()

    # A verified zero balance supports the same backfill bridge as a nonzero one.
    def test_zero_business_opening_still_supports_backfill_bridge(self):
        result = self._zero_opening()
        self.assertIsNone(result.entry_id)
        self.assertEqual(
            PostingRecord.objects.get(event_key=result.event_key).status, "no_post"
        )
        self.assertEqual(JournalEntry.objects.count(), 0)

        self._backfill_200()
        # The verified zero anchor is unchanged; historical revenue appears once.
        self.assertEqual(self._net(self.bank_code), 0)
        self.assertEqual(self._net(REVENUE), -20000)
        bridge = JournalEntry.objects.get(entry_type="bridge")
        self.assertTrue(
            JournalLine.objects.filter(entry=bridge, account__code=self.bank_code, direction="credit", amount_cents=20000).exists()
        )
        self.assertTrue(
            JournalLine.objects.filter(entry=bridge, account__code=OPENING_EQUITY, direction="debit", amount_cents=20000).exists()
        )
        # Nothing was invented: no zero-amount journal line exists anywhere.
        self.assertEqual(JournalLine.objects.filter(amount_cents=0).count(), 0)

        # Coverage is reported from the preserved checkpoint metadata.
        anchors = cv.current_opening_anchors()
        self.assertEqual([a["account"].pk for a in anchors], [self.bank.pk])
        self.assertIsNone(anchors[0]["entry_id"])
        self.assertFalse(anchors[0]["has_journal"])
        self.assertEqual(anchors[0]["closing_balance_cents"], 0)
        self.assertEqual(anchors[0]["economic_date"], date(2026, 8, 31))
        self.assertEqual(anchors[0]["revision"], 1)

        diagnostic = cv.trial_balance()
        self.assertTrue(diagnostic["balanced"])
        self.assertEqual(diagnostic["income_net_cents"], 20000)
        self.assertEqual(diagnostic["expense_net_cents"], 0)

    # Zero -> nonzero: nothing to reverse, so the opening posts at the next
    # revision of the same stable opening event.
    def test_zero_checkpoint_reanchors_to_verified_balance(self):
        self._zero_opening()
        result = cv.reanchor(
            account=self.bank, new_anchor_date=date(2026, 1, 1),
            new_closing_balance_cents=80000, reviewer="owner",
            reason="verified statement shows an $800 balance on January 1",
            source_ref={"kind": "statement", "ref": "stmt-jan-2026"},
        )
        self.assertTrue(result.created)
        self.assertTrue(result.has_journal)
        self.assertEqual(result.closing_balance_cents, 80000)
        self.assertEqual(result.anchor_date, date(2026, 1, 1))

        records = list(
            PostingRecord.objects.filter(event_key=self._opening_key()).order_by("revision")
        )
        self.assertEqual([r.revision for r in records], [1, 2])
        # The original zero decision is preserved as history, not overwritten.
        self.assertIsNone(records[0].entry_id)
        self.assertEqual(records[0].status, "no_post")
        # There was no journal to reverse, so no reversal entry appears.
        self.assertEqual(JournalEntry.objects.filter(entry_type="reversal").count(), 0)

        opening = JournalEntry.objects.get(pk=result.entry_id)
        self.assertEqual(opening.entry_type, "opening")
        self.assertEqual(opening.economic_date, date(2026, 1, 1))
        self.assertEqual(self._net(self.bank_code), 80000)
        self.assertEqual(self._net(OPENING_EQUITY), -80000)
        self.assertEqual(JournalLine.objects.filter(amount_cents=0).count(), 0)

        anchors = cv.current_opening_anchors()
        self.assertEqual(anchors[0]["entry_id"], opening.pk)
        self.assertTrue(anchors[0]["has_journal"])
        self.assertEqual(anchors[0]["closing_balance_cents"], 80000)
        self.assertEqual(anchors[0]["economic_date"], date(2026, 1, 1))

        # An identical retry posts nothing new.
        before = self._counts()
        again = cv.reanchor(
            account=self.bank, new_anchor_date=date(2026, 1, 1),
            new_closing_balance_cents=80000, reviewer="owner",
            reason="identical retry", source_ref={"kind": "statement", "ref": "stmt-jan-2026"},
        )
        self.assertFalse(again.created)
        self.assertEqual(self._counts(), before)
        self.assertEqual(self._net(self.bank_code), 80000)

    # Nonzero -> zero: the posted opening is explicitly reversed and the reviewed
    # zero balance stands as an auditable no-post decision.
    def test_verified_balance_reanchors_to_zero_balance(self):
        self._open_bank()
        before = self._counts()
        result = cv.reanchor(
            account=self.bank, new_anchor_date=date(2026, 1, 1),
            new_closing_balance_cents=0, reviewer="owner",
            reason="verified statement shows a zero balance on January 1",
            source_ref={"kind": "statement", "ref": "stmt-jan-2026"},
        )
        self.assertTrue(result.created)
        self.assertFalse(result.has_journal)
        self.assertIsNone(result.entry_id)
        self.assertGreater(result.revision, 1)

        old_opening = JournalEntry.objects.get(entry_type="opening")
        reversal = JournalEntry.objects.filter(
            reverses_id=old_opening.pk, entry_type="reversal"
        ).first()
        self.assertIsNotNone(reversal)
        # F2 remediation: the reversal stands at the superseded opening's own
        # economic date (Aug 31), not at the earlier new anchor. A linked reversal
        # is never dated before the entry it reverses; the zero decision carries
        # the new checkpoint date.
        self.assertEqual(reversal.economic_date, date(2026, 8, 31))
        self.assertTrue(
            JournalLine.objects.filter(entry=reversal, account__code=self.bank_code, direction="credit", amount_cents=100000).exists()
        )
        self.assertTrue(
            JournalLine.objects.filter(entry=reversal, account__code=OPENING_EQUITY, direction="debit", amount_cents=100000).exists()
        )
        # No journal replacement was invented for a zero balance.
        self.assertEqual(old_opening.replaced_by.count(), 0)
        decision = PostingRecord.objects.get(
            event_key=self._opening_key(), revision=result.revision
        )
        self.assertEqual(decision.status, "no_post")
        self.assertIsNone(decision.entry_id)
        checkpoint_ref = next(
            r for r in decision.evidence_refs if r.get("kind") == "opening_checkpoint"
        )
        self.assertEqual(checkpoint_ref["closing_balance_cents"], 0)
        self.assertEqual(checkpoint_ref["closing_date"], "2026-01-01")
        self.assertEqual(checkpoint_ref["reviewer"], "owner")

        # Balance restored exactly, with no zero-amount line anywhere.
        self.assertEqual(self._net(self.bank_code), 0)
        self.assertEqual(self._net(OPENING_EQUITY), 0)
        self.assertEqual(JournalLine.objects.filter(amount_cents=0).count(), 0)

        # The correction is recorded as a period impact, and the reversal keeps
        # the balance-only identity of the checkpoint it reverses.
        impact = PeriodImpact.objects.get(
            event_key=self._opening_key(), revision=result.revision
        )
        self.assertEqual(impact.strategy, "reverse_to_no_post")
        identity = cv.balance_only_identity(reversal)
        self.assertIsNotNone(identity)
        self.assertEqual(identity["root_type"], "opening")

        # Coverage stays visible as a verified zero checkpoint.
        anchors = cv.current_opening_anchors()
        self.assertIsNone(anchors[0]["entry_id"])
        self.assertFalse(anchors[0]["has_journal"])
        self.assertEqual(anchors[0]["closing_balance_cents"], 0)
        self.assertEqual(anchors[0]["economic_date"], date(2026, 1, 1))
        self.assertGreater(anchors[0]["revision"], 1)

        # Identical retry: nothing new posts and the entry is not reversed twice.
        again = cv.reanchor(
            account=self.bank, new_anchor_date=date(2026, 1, 1),
            new_closing_balance_cents=0, reviewer="owner",
            reason="identical retry", source_ref={"kind": "statement", "ref": "stmt-jan-2026"},
        )
        self.assertFalse(again.created)
        self.assertEqual(
            self._counts(), (before[0] + 1, before[1] + 2)
        )
        self.assertEqual(self._net(self.bank_code), 0)

    # Zero -> zero: a re-verified zero balance is a further no-post revision.
    def test_zero_checkpoint_reverified_as_zero(self):
        self._zero_opening()
        before = self._counts()
        result = cv.reanchor(
            account=self.bank, new_anchor_date=date(2026, 9, 30),
            new_closing_balance_cents=0, reviewer="owner",
            reason="a later statement re-verifies a zero balance",
            source_ref={"kind": "statement", "ref": "stmt-sep-2026"},
        )
        self.assertTrue(result.created)
        self.assertFalse(result.has_journal)
        self.assertEqual(result.revision, 2)
        # No journal was invented for a zero balance.
        self.assertEqual(JournalEntry.objects.count(), before[0])
        self.assertEqual(PostingRecord.objects.count(), before[1] + 1)

        anchors = cv.current_opening_anchors()
        self.assertEqual(anchors[0]["economic_date"], date(2026, 9, 30))
        self.assertEqual(anchors[0]["closing_balance_cents"], 0)
        self.assertIsNone(anchors[0]["entry_id"])
        self.assertGreater(anchors[0]["revision"], 1)

        # Identical retry posts nothing new.
        again = cv.reanchor(
            account=self.bank, new_anchor_date=date(2026, 9, 30),
            new_closing_balance_cents=0, reviewer="owner",
            reason="identical retry", source_ref={"kind": "statement", "ref": "stmt-sep-2026"},
        )
        self.assertFalse(again.created)
        self.assertEqual(self._counts(), (before[0], before[1] + 1))

    # A zero anchor with a pre-anchor receipt: a covering reanchor removes the
    # active bridge and the historical event stands on its own.
    def test_zero_anchor_backfill_and_covering_reanchor_removes_bridge(self):
        self._zero_opening()
        self._backfill_200()
        self.assertEqual(self._net(self.bank_code), 0)

        cv.reanchor(
            account=self.bank, new_anchor_date=date(2026, 1, 1),
            new_closing_balance_cents=0, reviewer="owner",
            reason="the January 1 balance is verified at zero",
            source_ref={"kind": "statement", "ref": "stmt-jan-2026"},
        )
        bridge = JournalEntry.objects.get(entry_type="bridge")
        removal = JournalEntry.objects.filter(
            reverses_id=bridge.pk, entry_type="reversal"
        ).first()
        self.assertIsNotNone(removal)
        self.assertEqual(self._net(self.bank_code), 20000)
        self.assertEqual(self._net(REVENUE), -20000)
        self.assertEqual(self._net(OPENING_EQUITY), 0)
        self.assertEqual(JournalLine.objects.filter(amount_cents=0).count(), 0)

        identity = cv.balance_only_identity(removal)
        self.assertIsNotNone(identity)
        self.assertEqual(identity["root_type"], "bridge")

        anchors = cv.current_opening_anchors()
        self.assertIsNone(anchors[0]["entry_id"])
        self.assertEqual(anchors[0]["economic_date"], date(2026, 1, 1))
        self.assertGreater(anchors[0]["revision"], 1)

        diagnostic = cv.trial_balance()
        self.assertTrue(diagnostic["balanced"])
        self.assertEqual(diagnostic["income_net_cents"], 20000)
        self.assertEqual(diagnostic["expense_net_cents"], 0)

    # Correction and removal of a backfilled event against a verified zero anchor:
    # the anchor stays zero and no active bridge is left behind.
    def test_correct_and_remove_backfill_against_zero_anchor(self):
        self._zero_opening()
        self._backfill_200()
        cv.correct_backfill_event(
            account=self.bank, item_event_key="recv-200", target_revision=1,
            replacement_lines=[
                {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk, "direction": "debit", "amount_cents": 15000},
                {"account_id": LedgerAccount.objects.get(code=REVENUE).pk, "direction": "credit", "amount_cents": 15000},
            ],
            reviewer="owner", reason="receipt was $150 not $200",
            anchor_date=date(2026, 8, 31),
        )
        self.assertEqual(self._net(self.bank_code), 0)
        self.assertEqual(self._net(REVENUE), -15000)

        current_revision = (
            PostingRecord.objects.filter(event_key="recv-200", entry__isnull=False)
            .order_by("-revision").first().revision
        )
        # Removing a superseded revision is refused: it would leave the active
        # revision unbridged and the verified zero anchor unbalanced.
        before = self._counts()
        with self.assertRaises(cv.CutoverError):
            cv.correct_backfill_event(
                account=self.bank, item_event_key="recv-200", target_revision=1,
                replacement_lines=[], reviewer="owner",
                reason="remove the superseded revision", anchor_date=date(2026, 8, 31),
            )
        self.assertEqual(self._counts(), before)
        self.assertEqual(self._net(self.bank_code), 0)

        # Removal done against the current revision keeps the anchor at zero.
        cv.correct_backfill_event(
            account=self.bank, item_event_key="recv-200", target_revision=current_revision,
            replacement_lines=[], reviewer="owner",
            reason="the event was not business income", anchor_date=date(2026, 8, 31),
        )
        self.assertEqual(self._net(self.bank_code), 0)
        self.assertEqual(self._net(REVENUE), 0)
        self.assertEqual(self._net(OPENING_EQUITY), 0)
        self.assertEqual(JournalLine.objects.filter(amount_cents=0).count(), 0)

        # No active bridge remains on the chain.
        active_bridge = (
            PostingRecord.objects.filter(event_key="recv-200::bridge")
            .order_by("-revision").first().entry
        )
        self.assertIsNotNone(active_bridge)
        self.assertTrue(
            JournalEntry.objects.filter(
                reverses_id=active_bridge.pk, entry_type="reversal"
            ).exists()
        )
        anchors = cv.current_opening_anchors()
        self.assertIsNone(anchors[0]["entry_id"])
        self.assertEqual(anchors[0]["closing_balance_cents"], 0)

    # A failed zero-balance reanchor leaves no partial state.
    def test_zero_balance_reanchor_blocked_leaves_no_partial_change(self):
        self._zero_opening()
        self._backfill_200()
        StatementReconciliation.objects.create(
            account=self.bank, period_start=date(2026, 8, 1), period_end=date(2026, 8, 31),
            status=RECONCILIATION_LOCKED, reviewed_by="owner",
        )
        before = self._counts()
        with self.assertRaises(cv.CutoverBlocked):
            cv.reanchor(
                account=self.bank, new_anchor_date=date(2026, 8, 15),
                new_closing_balance_cents=0, reviewer="owner",
                reason="blocked by a locked period",
                source_ref={"kind": "statement", "ref": "stmt-blocked"},
            )
        self.assertEqual(self._counts(), before)
        self.assertEqual(self._net(self.bank_code), 0)
        anchors = cv.current_opening_anchors()
        self.assertEqual(anchors[0]["economic_date"], date(2026, 8, 31))
        self.assertEqual(anchors[0]["revision"], 1)
