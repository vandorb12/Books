"""M4-005 remediation (F2): dated cumulative arithmetic at checkpoint dates.

Controlling documents: M0_CUTOVER_CONTRACT.md (Registers/checkpoints: a verified
statement closing balance; backfill bridge "keeps the verified August 31 balance"
dated at the checkpoint; full reconstruction "replaces the cutover anchor/bridges
through explicit linked reversal and new opening entries"), M0_POSTING_RULES.md:37
(anchor at the latest statement closing balance/date; backfill must not duplicate
it), M4_005_TICKET.md synthetic acceptance, and the F2 audit
(data/orchestration/m4-extended/audit-f2.md).

The invariant every test here checks is the one the checkpoint already claims:

    cumulative(<= checkpoint date) == verified closing balance at that date
    after the anchor: cumulative == anchor balance + events in (anchor, date]

A whole-net sum over all dates cannot prove this: it hides a reversal dated before
the entry it reverses. These are dated regressions, not UI paths.
"""
from datetime import date

from django.test import TestCase

from core import ledger, ledger_cutover as cv
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    FinancialAccount,
    JournalEntry,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    RECONCILIATION_LOCKED,
    StatementReconciliation,
)

REVENUE = "4000"
OPENING_EQUITY = "3000"
AUG_2026 = date(2026, 8, 31)
JAN_2026 = date(2026, 1, 1)
FEB_2026 = date(2026, 2, 15)
DEC_2025 = date(2025, 12, 15)
DEC_2026 = date(2026, 12, 31)


def _fa(name, account_type=ACCOUNT_TYPE_CHECKING):
    return FinancialAccount.objects.create(
        name=name, account_type=account_type, ownership=OWNERSHIP_BUSINESS
    )


class DatedCheckpointFixture(TestCase):
    """Shared dated-checkpoint scaffolding: the account set, the verified
    checkpoint, reanchor/backfill/lock helpers and the dated cumulative reads.
    Carries no assertions of its own; DatedCheckpointTest and the F2 edge suites
    build on it."""

    def setUp(self):
        self.bank = _fa("Dated Checking")
        self.card = _fa("Dated Card", ACCOUNT_TYPE_CREDIT_CARD)
        ledger.ensure_chart()
        self.bank_code = LedgerAccount.objects.get(source_account=self.bank).code
        self.card_code = LedgerAccount.objects.get(source_account=self.card).code

    # --- helpers -----------------------------------------------------------
    def _lines(self, code, on=None):
        qs = JournalEntry.objects.filter(lines__account__code=code)
        if on is not None:
            qs = qs.filter(economic_date__lte=on)
        return [
            line
            for entry in qs.prefetch_related("lines").order_by("economic_date", "id")
            for line in entry.lines.all()
            if line.account.code == code
        ]

    def _cum(self, code, on, liability=False):
        """The ledger's balance of one account *as of* a date (inclusive)."""
        lines = self._lines(code, on)
        debit = sum(l.amount_cents for l in lines if l.direction == "debit")
        credit = sum(l.amount_cents for l in lines if l.direction == "credit")
        return (credit - debit) if liability else (debit - credit)

    def _open(self, balance, on, account=None):
        account = account or self.bank
        return cv.record_opening_position(
            account=account, closing_balance_cents=balance, economic_date=on,
            source_ref={"kind": "statement", "ref": f"stmt-{on.isoformat()}"},
            reviewer="owner",
        )

    def _backfill(self, on, cents=20000, key="recv-200", anchor=AUG_2026):
        bank = LedgerAccount.objects.get(source_account=self.bank)
        return cv.record_backfill_batch(
            account=self.bank, anchor_date=anchor, batch_key=f"bf-{on.isoformat()}",
            items=[{
                "event_key": key, "economic_date": on,
                "reason": "reviewed earlier receipt",
                "source_ref": {"kind": "invoice", "ref": f"inv-{key}"},
                "lines": [
                    {"account_id": bank.pk, "direction": "debit", "amount_cents": cents},
                    {"account_id": LedgerAccount.objects.get(code=REVENUE).pk,
                     "direction": "credit", "amount_cents": cents},
                ],
            }],
            reviewer="owner",
        )

    def _reanchor(self, balance, on, ref=None, **kwargs):
        return cv.reanchor(
            account=kwargs.pop("account", self.bank), new_anchor_date=on,
            new_closing_balance_cents=balance, reviewer="owner",
            reason="reverified statement",
            source_ref={"kind": "statement", "ref": ref or f"stmt-{on.isoformat()}"},
            **kwargs,
        )

    def _counts(self):
        return (
            JournalEntry.objects.count(),
            JournalEntry.objects.filter(entry_type="reversal").count(),
        )

    def _anchor(self, account=None):
        account = account or self.bank
        return next(
            a for a in cv.current_opening_anchors() if a["account"].pk == account.pk
        )

    def _lock(self, start, end, account=None):
        return StatementReconciliation.objects.create(
            account=account or self.bank, period_start=start, period_end=end,
            status=RECONCILIATION_LOCKED, reviewed_by="owner",
        )


class DatedCheckpointTest(DatedCheckpointFixture):
    # --- H: the canonical acceptance proof: the verified later balance is ----
    # reproduced exactly after the earlier reconstruction.
    # Verified Aug 31 2026 balance 100000. One reviewed Feb 15 2026 receipt of
    # 20000 (bridged at Aug 31 so the verified anchor stayed 100000). The owner
    # then verifies Jan 1 2026 at 80000. Jan 80000 + the Feb 20000 receipt *is*
    # the Aug 100000: no fact is missing, so every dated balance is determined
    # and the previously verified later balance must still stand.
    def test_reanchor_earlier_than_a_bridged_event_keeps_every_date_consistent(self):
        self._open(100000, AUG_2026)
        self._backfill(FEB_2026)
        self._reanchor(80000, JAN_2026)

        self.assertEqual(self._cum(self.bank_code, JAN_2026), 80000)
        self.assertEqual(self._cum(self.bank_code, FEB_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, DEC_2026), 100000)
        # The whole-net total the existing tests assert is still 100000.
        self.assertEqual(self._cum(self.bank_code, DEC_2026), 100000)
        # The receipt income appears exactly once.
        self.assertEqual(self._cum(REVENUE, DEC_2026), -20000)
        # The checkpoint register still states the verified anchor honestly.
        anchor = self._anchor()
        self.assertEqual(anchor["economic_date"], JAN_2026)
        self.assertEqual(anchor["closing_balance_cents"], 80000)

    # --- A: earlier reanchor with no backfill: a superseding re-verification -
    # (not the preservation proof: the new statement contradicts the old one,
    # so the later dated balance is restated to the newly verified amount)
    def test_reanchor_earlier_with_no_backfill_is_dated_correct(self):
        self._open(100000, AUG_2026)
        self._reanchor(80000, JAN_2026)
        self.assertEqual(self._cum(self.bank_code, JAN_2026), 80000)
        self.assertEqual(self._cum(self.bank_code, FEB_2026), 80000)
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 80000)

    # --- C: the bridge the new anchor now has to carry ---------------------
    # The receipt predates the new anchor, so its balance-only offset belongs at
    # the new checkpoint, not only at the superseded one. Like A this is a
    # superseding re-verification: the Jan 1 2026 statement (80000, receipt
    # already inside it) restates the later dated balance to 80000.
    def test_reanchor_earlier_than_the_checkpoint_relocates_a_pre_anchor_bridge(self):
        self._open(100000, AUG_2026)
        self._backfill(DEC_2025)
        self._reanchor(80000, JAN_2026)

        self.assertEqual(self._cum(self.bank_code, date(2025, 12, 14)), 0)
        self.assertEqual(self._cum(self.bank_code, DEC_2025), 20000)
        self.assertEqual(self._cum(self.bank_code, JAN_2026), 80000)
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 80000)
        self.assertEqual(self._cum(REVENUE, DEC_2026), -20000)
        # One active bridge, dated at the checkpoint it now supports.
        active = cv._current_revision("recv-200::bridge", "default").entry
        self.assertEqual(active.economic_date, JAN_2026)
        self.assertEqual(active.entry_type, "bridge")

    # --- E: a card liability keeps its sign at the new anchor --------------
    def test_card_reanchor_earlier_never_reports_a_negative_liability(self):
        self._open(50000, AUG_2026, account=self.card)
        self._reanchor(30000, JAN_2026, account=self.card)
        self.assertEqual(self._cum(self.card_code, JAN_2026, liability=True), 30000)
        self.assertEqual(self._cum(self.card_code, AUG_2026, liability=True), 30000)

    # --- F: reanchor to a verified zero balance -----------------------------
    def test_reanchor_to_verified_zero_leaves_no_negative_dated_balance(self):
        self._open(100000, AUG_2026)
        self._reanchor(0, JAN_2026)
        self.assertEqual(self._cum(self.bank_code, JAN_2026), 0)
        self.assertEqual(self._cum(self.bank_code, FEB_2026), 0)
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 0)
        anchor = self._anchor()
        self.assertEqual(anchor["closing_balance_cents"], 0)
        self.assertFalse(anchor["has_journal"])

    # --- G: a verified zero checkpoint re-verified with a balance -----------
    def test_zero_checkpoint_reverified_with_a_balance_is_dated_correct(self):
        self._open(0, AUG_2026)
        self._reanchor(70000, JAN_2026)
        self.assertEqual(self._cum(self.bank_code, JAN_2026), 70000)
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 70000)

    # --- B and D: the later direction is already dated-correct and stays ---
    def test_reanchor_later_keeps_the_superseded_balance_at_its_own_date(self):
        self._open(100000, AUG_2026)
        self._reanchor(120000, DEC_2026)
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, DEC_2026), 120000)

    def test_reanchor_later_with_a_backfilled_event_stays_dated_correct(self):
        self._open(100000, AUG_2026)
        self._backfill(FEB_2026)
        self._reanchor(120000, DEC_2026)
        # The new anchor is later than the receipt, so the receipt keeps its own
        # dated value; only the checkpoint moves.
        self.assertEqual(self._cum(self.bank_code, FEB_2026), 20000)
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, DEC_2026), 120000)
        self.assertEqual(self._cum(REVENUE, DEC_2026), -20000)

    # --- repeat, replay and stale preview ---------------------------------
    def test_an_identical_reanchor_repeats_without_changing_any_date(self):
        self._open(100000, AUG_2026)
        self._backfill(FEB_2026)
        self._reanchor(80000, JAN_2026)
        before = self._counts()
        again = self._reanchor(80000, JAN_2026)
        self.assertFalse(again.created)
        self.assertEqual(self._counts(), before)
        self.assertEqual(self._cum(self.bank_code, JAN_2026), 80000)
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 100000)

    def test_a_stale_previewed_reanchor_is_refused_and_leaves_the_dates_intact(self):
        self._open(100000, AUG_2026)
        previewed = self._anchor()["revision"]
        self._reanchor(80000, JAN_2026)
        before = self._counts()
        with self.assertRaises(cv.CutoverConflict):
            self._reanchor(90000, DEC_2025, expected_revision=previewed)
        self.assertEqual(self._counts(), before)
        self.assertEqual(self._cum(self.bank_code, JAN_2026), 80000)
        # The reanchor that already stands restated the later date as well; the
        # refused confirmation changed nothing further.
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 80000)

    # --- period safety over every date this command now touches -----------

    def test_a_lock_over_the_superseded_anchor_date_refuses_the_reanchor(self):
        self._open(100000, AUG_2026)
        self._lock(date(2026, 8, 1), AUG_2026)
        before = self._counts()
        with self.assertRaises(cv.CutoverBlocked):
            self._reanchor(80000, JAN_2026)
        self.assertEqual(self._counts(), before)
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 100000)

    def test_a_lock_over_the_new_anchor_date_refuses_the_reanchor(self):
        self._open(100000, AUG_2026)
        self._lock(JAN_2026, date(2026, 1, 31))
        before = self._counts()
        with self.assertRaises(cv.CutoverBlocked):
            self._reanchor(80000, JAN_2026)
        self.assertEqual(self._counts(), before)
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 100000)

    def test_a_lock_over_a_bridge_relocation_date_refuses_the_reanchor(self):
        self._open(100000, AUG_2026)
        self._backfill(DEC_2025)
        self._lock(date(2026, 8, 1), AUG_2026)
        before = self._counts()
        with self.assertRaises(cv.CutoverBlocked):
            self._reanchor(80000, JAN_2026)
        self.assertEqual(self._counts(), before)
        self.assertEqual(self._cum(self.bank_code, DEC_2025), 20000)
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 100000)
