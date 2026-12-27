"""M6-005 later-opening slice: the remainder recheck, its refusals and its screens.

A reanchor that moves the verified checkpoint to a *later* closing date inside a
stored period leaves that period marked Needs Recheck with its prior review
retained (M4-PERIOD-001) — but the checkpoint's own verified statement now
covers the period's first days (DEC-M6-ANCHOR-001), so the exact stored bounds
can never be reconfirmed, and the retained record would otherwise block every
later overlapping statement. This slice adds the one guided recovery for
exactly that shape and proves, through the real services and the real owner
routes, that:

* the later reanchor marks the stored period, its exact bounds are refused with
  guidance naming the remaining dates, and a fresh period over the gap still
  blocks without a recheck naming that exact target;
* the remainder preview resolves from the current verified closing, names the
  stored bounds, the superseded head and the current checkpoint identity in its
  hashed recheck facts, and counts no superseded-head movement in its
  arithmetic;
* confirmation amends the checkpoint's start to the reviewed remainder as one
  recorded, auditable action, appends the next immutable review revision,
  leaves every earlier snapshot byte-identical, replays exactly, and writes no
  ledger, movement, import or extra checkpoint row;
* every near miss refuses without a write: a changed period end, a start gap, a
  reconciled or locked target, a period the checkpoint does not reach, a fully
  superseded period, a recheck target that does not overlap, a second reanchor
  between preview and confirmation, and an out-of-band change of the target;
* a broken later chain recovers in order — the remainder recheck reopens the
  forward child through the existing predecessor-replacement recheck, and a new
  period bridges from the recovered chain — with the effective-status
  derivation reporting each step;
* no other recheck shape gains the remainder facts, so the digests earlier
  slices hashed are unchanged; and
* the owner pages name the stored bounds, the superseded head and the remainder
  before the Confirm button without touching the signed preview facts, refuse
  the original-bounds attempt honestly, and record the amendment in the review
  history beside the original review.

Synthetic accounts, statements and PDFs only, on the isolated test database and
the isolated ``DJANGO_DATA_DIR`` document storage inherited from the environment.
"""

from __future__ import annotations

import json
import uuid
from datetime import date

from django.core import signing

from core import ledger_cutover
from core.models import (
    RECONCILIATION_LOCKED,
    RECONCILIATION_NEEDS_RECHECK,
    RECONCILIATION_RECONCILED,
    PeriodImpact,
    StatementReconciliation,
    StatementReconciliationReview,
)
from core.statement_reconciliation import (
    StatementReconciliationPeriodError,
    StatementReconciliationRecheckTargetError,
)
from core.statement_reconciliation_confirmation import (
    ConfirmationBlockedError, ConfirmationConflictError, ConfirmationStaleError,
    confirm_statement_reconciliation,
)
from core.statement_reconciliation_status import (
    EFFECTIVE_CURRENT, EFFECTIVE_NEEDS_RECHECK, EFFECTIVE_STALE,
    effective_status_for_period,
)
from core.statement_reconciliation_views import (
    ACTION_CONFIRM, PREVIEW_SIGNER_SALT, _preview_context,
)
from .tests_m6_reconciliation_followup_views import (
    END, REASON, REVIEWER, START, RecheckFollowupTestBase,
)

LATER_ANCHOR = date(2026, 4, 15)
REMAINDER_START = date(2026, 4, 16)
MAY_START = date(2026, 5, 1)
MAY_END = date(2026, 5, 31)
JUNE_START = date(2026, 6, 1)
JUNE_END = date(2026, 6, 30)
FULLY_SUPERSEDING = date(2026, 5, 5)
ANCHOR_CENTS = 100000

# Stable ASCII fragments the guided refusal and the remainder panels render.
GUIDE_REMAINDER = "is rechecked through its remaining dates"
NO_REMAINDER_SHAPE = "only a Needs Recheck checkpoint a reanchor moved"
EXACT_END = "keeps the stored period's exact end"
FORMALLY_LOCKED = "formally locked"
NO_OVERLAP = "never a new period"
DOES_NOT_REACH = "starts after the current verified closing"
EXACT_BOUNDS_INSTEAD = "recheck its exact bounds"
PANEL_HEADING = "Remainder recheck"
PANEL_STORED = "as originally reviewed"
PANEL_HEAD = "now covered by the verified checkpoint"
PANEL_REMAINDER = "Reviewed remainder"
PANEL_NEVER_RECOUNTERD = "never re-counted here"
PANEL_AMENDS = "amends this checkpoint to these dates through the recorded review"
HISTORY_REMAINDER = "amended to the reviewed remainder"
HISTORY_SUPERSEDED = "superseded its first days"

# The recheck facts every shape folds, before any shape-specific fold.
BASE_RECHECK_KEYS = {"reconciliation_id", "period_start", "period_end",
                     "prior_status", "prior_review_revision", "period_impacts"}

# Every refusal an out-of-band change between preview and confirmation can
# surface as: the live re-preview or the recorded-facts comparison must refuse.
ANY_REFUSAL = (StatementReconciliationPeriodError,
               StatementReconciliationRecheckTargetError,
               ConfirmationBlockedError, ConfirmationConflictError,
               ConfirmationStaleError)


class RemainderTestBase(RecheckFollowupTestBase):
    """April is confirmed first forward, then the verified root is reanchored to
    2026-04-15 — inside the stored April period — the one accepted action that
    produces the shape the remainder recheck recovers."""

    def reanchor_later(self, *, on=LATER_ANCHOR, cents=ANCHOR_CENTS,
                       ref="re-read-april-15"):
        return ledger_cutover.reanchor(
            account=self.bank, new_anchor_date=on,
            new_closing_balance_cents=cents, reviewer=REVIEWER,
            reason="Synthetic statement re-read through a later closing date",
            source_ref={"kind": "statement", "ref": ref})

    def confirm_april(self):
        self.confirm_period(start=START, end=END, close=ANCHOR_CENTS)
        return StatementReconciliation.objects.get(period_start=START,
                                                   period_end=END)

    def confirm_may(self):
        self.confirm_period(start=MAY_START, end=MAY_END, close=ANCHOR_CENTS)
        return StatementReconciliation.objects.get(period_start=MAY_START,
                                                   period_end=MAY_END)

    def stored(self, checkpoint):
        """The checkpoint row re-read from the database, not the in-memory copy."""
        return StatementReconciliation.objects.get(pk=checkpoint.pk)

    def review_snapshots(self, checkpoint):
        """``{revision: canonical snapshot JSON}`` for every immutable review."""
        return {
            review.revision: json.dumps(review.snapshot, sort_keys=True)
            for review in StatementReconciliationReview.objects.filter(
                reconciliation=checkpoint)
        }

    def effective(self, checkpoint):
        return effective_status_for_period(
            self.stored(checkpoint),
            root_state=ledger_cutover.current_checkpoint_state(self.bank))


# ---------------------------------------------------------------------------
# The shape, the honest refusal of the original bounds, and the guided path
# ---------------------------------------------------------------------------

class RemainderShapeTests(RemainderTestBase):
    def test_the_later_reanchor_marks_the_stored_period_and_its_bounds_cannot_be_reconfirmed(self):
        april = self.confirm_april()
        self.reanchor_later()
        self.assertEqual(self.stored(april).status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(self.effective(april)["effective_status"],
                         EFFECTIVE_NEEDS_RECHECK)
        self.assertGreater(PeriodImpact.objects.count(), 0)

        before = self.bookkeeping()
        with self.assertRaises(StatementReconciliationPeriodError) as caught:
            self.service_preview(start=START, end=END, recheck_of=april.pk)
        message = str(caught.exception)
        self.assertIn("must start exactly the day after the verified closing date",
                      message)
        self.assertIn(GUIDE_REMAINDER, message)
        self.assertIn(REMAINDER_START.isoformat(), message)
        # The guided refusal is a refusal: nothing moved, nothing was written.
        self.assertEqual(self.bookkeeping(), before)
        self.assertEqual(self.stored(april).status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(self.stored(april).period_start, START)

    def test_a_fresh_period_over_the_gap_still_blocks_without_a_recheck(self):
        april = self.confirm_april()
        self.reanchor_later()
        before = self.bookkeeping()

        preview = self.service_preview(start=REMAINDER_START, end=END,
                                       close=ANCHOR_CENTS)
        self.assertFalse(preview.ready)
        self.assertIn("upstream_stale_review",
                      [blocker["code"] for blocker in preview.blockers])
        # The exemption covers only the named target: a recheck naming a
        # reconciliation that does not overlap this period is refused outright.
        with self.assertRaises(StatementReconciliationRecheckTargetError) as caught:
            self.service_preview(start=REMAINDER_START, end=END,
                                 close=ANCHOR_CENTS, recheck_of=april.pk + 4000)
        self.assertIn(NO_OVERLAP, str(caught.exception))
        self.assertEqual(self.bookkeeping(), before)

    def test_the_remainder_preview_resolves_from_the_current_verified_checkpoint(self):
        april = self.confirm_april()
        self.reanchor_later(cents=90000)

        preview = self.service_preview(start=REMAINDER_START, end=END,
                                       close=90000, recheck_of=april.pk)
        self.assertTrue(preview.ready, preview.blockers)
        # The opening is the current verified closing, never the old April one.
        self.assertEqual(preview.opening_balance_cents, 90000)
        self.assertEqual(preview.computed_closing_balance_cents, 90000)
        self.assertIsNone(preview.prior_review)
        recheck = preview.recheck
        self.assertEqual(recheck["reconciliation_id"], april.pk)
        # The stored bounds the facts name are the *original* April bounds.
        self.assertEqual((recheck["period_start"], recheck["period_end"]),
                         (START.isoformat(), END.isoformat()))
        self.assertEqual(recheck["prior_status"], RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(recheck["superseded_head"],
                         {"start": START.isoformat(),
                          "end": LATER_ANCHOR.isoformat()})
        # The checkpoint identity folded in is the one this preview opens from.
        for key in ("revision", "source_ref", "closing_date",
                    "closing_balance_cents"):
            self.assertEqual(recheck["current_checkpoint"][key],
                             preview.checkpoint[key])
        self.assertEqual(recheck["current_checkpoint"]["closing_date"],
                         LATER_ANCHOR.isoformat())

    def test_the_remainder_arithmetic_never_recounts_the_superseded_head_days(self):
        april = self.confirm_april()
        self.reanchor_later()
        # One movement inside the head the checkpoint now covers, one inside the
        # remainder. Both are still unclaimed rows, so the preview reports them.
        self.movement(self.bank, 5000, on=date(2026, 4, 10))
        self.movement(self.bank, 2500, on=date(2026, 4, 20))

        preview = self.service_preview(start=REMAINDER_START, end=END,
                                       close=102500, recheck_of=april.pk)
        self.assertEqual(preview.movement_count, 1)
        self.assertEqual(preview.movement_total_cents, 2500)
        self.assertEqual(preview.computed_closing_balance_cents, 102500)
        self.assertTrue(preview.arithmetic_match)
        # The only blocker left is the unclaimed row, exactly as for any period:
        # an unresolved movement is still refused at confirmation, remainder or not.
        self.assertEqual([blocker["code"] for blocker in preview.blockers],
                         ["movement_unresolved"])
        before = self.bookkeeping()
        with self.assertRaises(ConfirmationBlockedError):
            self.confirm(preview, recheck_of=april.pk)
        self.assertEqual(self.bookkeeping(), before)
        self.assertEqual(self.stored(april).status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(self.stored(april).period_start, START)

    def test_a_reconciled_target_never_gets_a_remainder_path(self):
        # No reanchor here: a reconciled checkpoint is reconfirmable only at its
        # exact bounds, even when a narrower request would fit inside it.
        april = self.confirm_april()
        may = self.confirm_may()
        before = self.bookkeeping()
        with self.assertRaises(StatementReconciliationRecheckTargetError) as caught:
            self.service_preview(start=MAY_START, end=date(2026, 5, 29),
                                 close=ANCHOR_CENTS, recheck_of=may.pk)
        self.assertIn(NO_REMAINDER_SHAPE, str(caught.exception))
        self.assertEqual(self.bookkeeping(), before)
        self.assertEqual(self.stored(may).period_start, MAY_START)
        self.assertEqual(self.stored(may).period_end, MAY_END)


# ---------------------------------------------------------------------------
# Confirmation: one recorded, auditable amendment; nothing else
# ---------------------------------------------------------------------------

class RemainderConfirmationTests(RemainderTestBase):
    def test_confirmation_amends_the_checkpoint_as_one_recorded_action(self):
        april = self.confirm_april()
        self.reanchor_later()
        earlier_snapshots = self.review_snapshots(april)
        retained_prior_review = self.stored(april).prior_review
        ledger_before = self.ledger_counts()
        impacts_before = PeriodImpact.objects.count()

        confirmed = self.recheck_confirm(self.stored(april),
                                         start=REMAINDER_START, end=END,
                                         close=ANCHOR_CENTS)
        row = self.stored(april)
        # Same checkpoint row, amended to the reviewed remainder and reconciled.
        self.assertEqual(confirmed.reconciliation_id, april.pk)
        self.assertEqual(row.pk, april.pk)
        self.assertEqual(row.period_start, REMAINDER_START)
        self.assertEqual(row.period_end, END)
        self.assertEqual(row.status, RECONCILIATION_RECONCILED)
        self.assertEqual(row.prior_review, retained_prior_review)
        # The review history: revision 1 byte-identical, revision 2 appended.
        later_snapshots = self.review_snapshots(april)
        self.assertEqual(sorted(later_snapshots), [1, 2])
        self.assertEqual(later_snapshots[1], earlier_snapshots[1])
        revision_two = json.loads(later_snapshots[2])
        self.assertEqual(revision_two["period"],
                         {"start": REMAINDER_START.isoformat(),
                          "end": END.isoformat()})
        self.assertEqual(revision_two["recheck"]["superseded_head"],
                         {"start": START.isoformat(),
                          "end": LATER_ANCHOR.isoformat()})
        self.assertEqual(revision_two["recheck"]["period_start"], START.isoformat())
        # No second checkpoint, no ledger posting, no movement or impact change.
        self.assertEqual(StatementReconciliation.objects.count(), 1)
        self.assertEqual(self.ledger_counts(), ledger_before)
        self.assertEqual(PeriodImpact.objects.count(), impacts_before)
        self.assertEqual(self.effective(april)["effective_status"],
                         EFFECTIVE_CURRENT)

    def test_the_same_request_replays_exactly(self):
        april = self.confirm_april()
        self.reanchor_later()
        preview = self.service_preview(start=REMAINDER_START, end=END,
                                       close=ANCHOR_CENTS, recheck_of=april.pk)
        request_id = uuid.uuid4()

        def confirm_again():
            return confirm_statement_reconciliation(
                self.bank.pk, period_start=REMAINDER_START, period_end=END,
                statement_balance_cents=ANCHOR_CENTS,
                evidence_ref=self.evidence.evidence_id,
                coverage_ranges=[{"start": rng.start, "end": rng.end,
                                  "evidence": dict(rng.evidence)}
                                 for rng in preview.coverage_ranges],
                reviewer=REVIEWER, reason=REASON,
                expected_digest=preview.snapshot_digest,
                recheck_of=april.pk, request_id=request_id)

        first = confirm_again()
        replay = confirm_again()
        self.assertEqual(first.pk, replay.pk)
        self.assertEqual(StatementReconciliationReview.objects.count(), 2)
        self.assertEqual(self.stored(april).period_start, REMAINDER_START)

    def test_a_replacement_between_preview_and_confirmation_makes_the_digest_stale(self):
        april = self.confirm_april()
        self.reanchor_later()
        preview = self.service_preview(start=REMAINDER_START, end=END,
                                       close=ANCHOR_CENTS, recheck_of=april.pk)
        # The same closing boundary is re-read under a new source at the same
        # balance between the preview and the confirmation: the arithmetic
        # still stands, but the checkpoint identity this preview bound does not.
        self.reanchor_later(cents=ANCHOR_CENTS, ref="re-read-april-15-again")
        before = self.bookkeeping()
        with self.assertRaises(ConfirmationStaleError):
            self.confirm(preview, recheck_of=april.pk)
        row = self.stored(april)
        self.assertEqual(row.period_start, START)
        self.assertEqual(row.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)
        self.assertEqual(self.bookkeeping()["reviews"], before["reviews"])

    def test_an_out_of_band_change_of_the_target_refuses_without_amending_it(self):
        april = self.confirm_april()
        self.reanchor_later()
        preview = self.service_preview(start=REMAINDER_START, end=END,
                                       close=ANCHOR_CENTS, recheck_of=april.pk)
        # Someone else's action moves the stored period out from under the
        # preview before this confirmation runs.
        StatementReconciliation.objects.filter(pk=april.pk).update(
            period_end=date(2026, 4, 29))
        before = self.bookkeeping()
        with self.assertRaises(ANY_REFUSAL):
            self.confirm(preview, recheck_of=april.pk)
        row = self.stored(april)
        self.assertEqual(row.period_start, START)
        self.assertEqual(row.period_end, date(2026, 4, 29))
        self.assertEqual(row.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(self.bookkeeping(), before)


# ---------------------------------------------------------------------------
# Every near miss stays refused
# ---------------------------------------------------------------------------

class RemainderRefusalTests(RemainderTestBase):
    def setUp(self):
        super().setUp()
        self.april = self.confirm_april()

    def _refused(self, *, start, end, close=ANCHOR_CENTS, recheck_of=None):
        before = self.bookkeeping()
        with self.assertRaises((StatementReconciliationPeriodError,
                                StatementReconciliationRecheckTargetError)) as caught:
            self.service_preview(start=start, end=end, close=close,
                                 recheck_of=recheck_of)
        self.assertEqual(self.bookkeeping(), before)
        row = self.stored(self.april)
        self.assertEqual(row.period_start, START)
        self.assertEqual(row.period_end, END)
        self.assertEqual(row.status, RECONCILIATION_NEEDS_RECHECK)
        return str(caught.exception)

    def test_a_changed_period_end_is_refused(self):
        self.reanchor_later()
        message = self._refused(start=REMAINDER_START, end=date(2026, 4, 29),
                                close=ANCHOR_CENTS, recheck_of=self.april.pk)
        self.assertIn(EXACT_END, message)

    def test_a_start_gap_is_refused_as_an_unbridged_start(self):
        self.reanchor_later()
        message = self._refused(start=date(2026, 4, 17), end=END,
                                close=ANCHOR_CENTS, recheck_of=self.april.pk)
        self.assertIn("bridged", message)

    def test_a_locked_target_stays_locked(self):
        self.reanchor_later()
        StatementReconciliation.objects.filter(pk=self.april.pk).update(
            status=RECONCILIATION_LOCKED)
        before = self.bookkeeping()
        with self.assertRaises(StatementReconciliationRecheckTargetError) as caught:
            self.service_preview(start=REMAINDER_START, end=END,
                                 close=ANCHOR_CENTS, recheck_of=self.april.pk)
        self.assertIn(FORMALLY_LOCKED, str(caught.exception))
        self.assertEqual(self.bookkeeping(), before)
        self.assertEqual(self.stored(self.april).status, RECONCILIATION_LOCKED)

    def test_a_period_the_checkpoint_does_not_reach_is_refused_toward_its_own_bounds(self):
        # A Needs Recheck period starting after the verified closing has no
        # superseded head: only its exact bounds are reconfirmable.
        may = self.confirm_may()
        self.move_to_needs_recheck(may, on_from=MAY_START, on_to=MAY_END)
        self.reanchor_later()
        before = self.bookkeeping()
        with self.assertRaises(StatementReconciliationRecheckTargetError) as caught:
            self.service_preview(start=REMAINDER_START, end=MAY_END,
                                 close=ANCHOR_CENTS, recheck_of=may.pk)
        message = str(caught.exception)
        self.assertIn(DOES_NOT_REACH, message)
        self.assertIn(EXACT_BOUNDS_INSTEAD, message)
        self.assertEqual(self.bookkeeping(), before)
        self.assertEqual(self.stored(may).period_start, MAY_START)
        self.assertEqual(self.stored(may).period_end, MAY_END)

    def test_a_fully_superseded_period_stays_reported_as_it_is(self):
        # A reanchor closing at or after the stored period's end leaves no
        # remaining dates: there is no remainder to recheck, and the retained
        # record blocks nothing, because no legal forward period reaches it.
        self.reanchor_later(on=FULLY_SUPERSEDING)
        message = self._refused(start=REMAINDER_START, end=END,
                                close=ANCHOR_CENTS, recheck_of=self.april.pk)
        self.assertIn(GUIDE_REMAINDER, message)
        row = self.stored(self.april)
        self.assertEqual(row.period_start, START)
        self.assertEqual(row.period_end, END)
        self.assertEqual(row.status, RECONCILIATION_NEEDS_RECHECK)

        # The legal forward start does not overlap the stored period at all, so
        # naming it as a recheck target is refused as reaching a new period.
        before = self.bookkeeping()
        with self.assertRaises(StatementReconciliationRecheckTargetError) as caught:
            self.service_preview(start=date(2026, 5, 6), end=date(2026, 5, 31),
                                 close=ANCHOR_CENTS, recheck_of=self.april.pk)
        self.assertIn(NO_OVERLAP, str(caught.exception))
        forward = self.service_preview(start=date(2026, 5, 6), end=date(2026, 5, 31),
                                       close=ANCHOR_CENTS)
        self.assertTrue(forward.ready, forward.blockers)
        self.assertEqual(self.bookkeeping(), before)


# ---------------------------------------------------------------------------
# The broken later chain recovers in order
# ---------------------------------------------------------------------------

class RemainderChainRecoveryTests(RemainderTestBase):
    def test_the_recovered_remainder_reopens_the_forward_child_and_a_new_period(self):
        april = self.confirm_april()
        may = self.confirm_may()

        self.reanchor_later()
        before = self.bookkeeping()
        # Downstream, May cannot be reconfirmed yet: its predecessor is Needs
        # Recheck, and its own review is stale against the current root.
        with self.assertRaises(StatementReconciliationPeriodError) as caught:
            self.service_preview(start=MAY_START, end=MAY_END,
                                 close=ANCHOR_CENTS, recheck_of=may.pk)
        self.assertIn("only a reconciled or a locked", str(caught.exception))
        self.assertEqual(self.bookkeeping(), before)
        self.assertEqual(self.effective(april)["effective_status"],
                         EFFECTIVE_NEEDS_RECHECK)
        self.assertEqual(self.effective(may)["effective_status"], EFFECTIVE_STALE)

        # Step 1: the April remainder recheck.
        self.recheck_confirm(self.stored(april), start=REMAINDER_START, end=END,
                             close=ANCHOR_CENTS)
        self.assertEqual(self.stored(april).period_start, REMAINDER_START)
        self.assertEqual(self.effective(april)["effective_status"], EFFECTIVE_CURRENT)
        # May is still stale: its own recorded review predates the new root.
        self.assertEqual(self.effective(may)["effective_status"], EFFECTIVE_STALE)

        # Step 2: May is reconfirmed through the existing predecessor-replacement
        # recheck: its stored review names the April review the remainder
        # recheck replaced.
        preview = self.service_preview(start=MAY_START, end=MAY_END,
                                       close=ANCHOR_CENTS, recheck_of=may.pk)
        self.assertTrue(preview.ready, preview.blockers)
        self.assertEqual(preview.recheck["prior_review"]["review_revision"], 1)
        self.assertEqual(preview.recheck["current_prior_review"]["review_revision"], 2)
        self.assertEqual(preview.recheck["current_prior_review"]["period_start"],
                         REMAINDER_START.isoformat())
        self.assertNotIn("superseded_head", preview.recheck)
        self.assertEqual(preview.opening_balance_cents, ANCHOR_CENTS)
        self.confirm(preview, recheck_of=may.pk)
        self.assertEqual(self.effective(may)["effective_status"], EFFECTIVE_CURRENT)

        # Step 3: a new June period bridges from the recovered chain, no recheck.
        june = self.service_preview(start=JUNE_START, end=JUNE_END,
                                    close=ANCHOR_CENTS)
        self.assertTrue(june.ready, june.blockers)
        self.assertEqual(june.prior_review["reconciliation_id"], may.pk)
        self.assertEqual(june.prior_review["review_revision"], 2)
        self.confirm(june)

        # Every period now reports current against the verified root.
        june_row = StatementReconciliation.objects.get(period_start=JUNE_START,
                                                       period_end=JUNE_END)
        for period in (april, may, june_row):
            self.assertEqual(self.stored(period).status, RECONCILIATION_RECONCILED)
            self.assertEqual(self.effective(period)["effective_status"],
                             EFFECTIVE_CURRENT)
        self.assertEqual(StatementReconciliation.objects.count(), 3)
        self.assertEqual(StatementReconciliationReview.objects.count(), 5)

    def test_the_stored_rows_are_never_rewritten_by_the_derivation(self):
        april = self.confirm_april()
        may = self.confirm_may()
        self.reanchor_later()
        # The reanchor moved April; May's stored row is untouched, and the
        # derivation only reports it: the stored bounds and status stand.
        self.assertEqual(self.stored(may).period_start, MAY_START)
        self.assertEqual(self.stored(may).period_end, MAY_END)
        self.assertEqual(self.stored(may).status, RECONCILIATION_RECONCILED)
        self.assertEqual(self.stored(april).period_start, START)
        self.assertEqual(self.effective(may)["effective_status"], EFFECTIVE_STALE)


# ---------------------------------------------------------------------------
# No other recheck shape gains the remainder facts
# ---------------------------------------------------------------------------

class RemainderDigestShapeTests(RemainderTestBase):
    def test_a_plain_needs_recheck_recheck_hashes_only_the_facts_it_always_hashed(self):
        april = self.confirm_april()
        self.move_to_needs_recheck(april, on_from=date(2026, 4, 10),
                                   on_to=date(2026, 4, 20))
        preview = self.service_preview(recheck_of=april.pk)
        self.assertTrue(preview.ready, preview.blockers)
        self.assertEqual(set(preview.recheck), BASE_RECHECK_KEYS)

    def test_a_same_date_replaced_root_recheck_keeps_its_own_fold(self):
        april = self.confirm_april()
        self.reanchor_same_date()
        preview = self.service_preview(recheck_of=april.pk, close=90000)
        self.assertTrue(preview.ready, preview.blockers)
        self.assertEqual(set(preview.recheck),
                         BASE_RECHECK_KEYS | {"recorded_checkpoint",
                                              "current_checkpoint"})
        self.assertNotIn("superseded_head", preview.recheck)

    def test_a_replaced_lineage_recheck_keeps_its_own_fold(self):
        april = self.confirm_april()
        may = self.confirm_may()
        self.reanchor_later()
        self.recheck_confirm(self.stored(april), start=REMAINDER_START, end=END,
                             close=ANCHOR_CENTS)
        preview = self.service_preview(start=MAY_START, end=MAY_END,
                                       close=ANCHOR_CENTS, recheck_of=may.pk)
        self.assertTrue(preview.ready, preview.blockers)
        self.assertEqual(set(preview.recheck),
                         BASE_RECHECK_KEYS | {"prior_review",
                                              "current_prior_review"})


# ---------------------------------------------------------------------------
# The owner screens
# ---------------------------------------------------------------------------

class AcceptanceArithmeticTests(RemainderTestBase):
    def test_the_owner_preview_shows_one_thousand_plus_two_fifty_minus_one_hundred(self):
        # The ticket's acceptance equation, shown through the real owner page.
        self.movement(self.bank, 25000, on=date(2026, 4, 10),
                      description="client deposit")
        self.movement(self.bank, -10000, on=date(2026, 4, 12),
                      description="customer equipment purchase")
        response = self.post_preview(start=START, end=END, close="1150.00")
        self.assertEqual(response.status_code, 200)
        equation = response.context["equation"]
        self.assertEqual(equation["opening"], "1000.00")
        self.assertEqual(equation["movements"], "+150.00")
        self.assertEqual(equation["computed"], "1150.00")
        self.assertEqual(equation["statement"], "1150.00")
        self.assertEqual(equation["variance"], "+0.00")
        # The equation balances, yet the two unclaimed rows still block closing:
        # balanced arithmetic never confirms on its own (DEC-CLOSE-001).
        self.assertIn("movement_unresolved",
                      [blocker["code"] for blocker in
                       response.context["preview"]["blockers"]])
        self.assertEqual(StatementReconciliation.objects.count(), 0)


class RemainderPageTests(RemainderTestBase):
    def test_the_preview_page_names_the_stored_bounds_the_head_and_the_remainder(self):
        april = self.confirm_april()
        self.reanchor_later()
        before = self.bookkeeping()

        response = self.post_preview(start=REMAINDER_START, end=END,
                                     recheck_of=april.pk)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["preview"]["ready"])
        body = self.body(response)
        self.assertIn(PANEL_HEADING, body)
        self.assertIn(PANEL_STORED, body)
        self.assertIn(PANEL_HEAD, body)
        self.assertIn(PANEL_REMAINDER, body)
        self.assertIn(PANEL_NEVER_RECOUNTERD, body)
        self.assertIn(PANEL_AMENDS, body)
        self.assertIn(START.isoformat(), body)
        self.assertIn(LATER_ANCHOR.isoformat(), body)
        # The signed token carries the recheck target and the remainder bounds.
        payload = signing.loads(response.context["token"], salt=PREVIEW_SIGNER_SALT)
        self.assertEqual(payload["recheck_of"], april.pk)
        self.assertEqual(payload["period_start"], REMAINDER_START.isoformat())
        self.assertEqual(payload["period_end"], END.isoformat())
        # A preview writes nothing.
        self.assertEqual(self.bookkeeping(), before)
        self.assertEqual(self.stored(april).status, RECONCILIATION_NEEDS_RECHECK)

    def test_the_display_copy_leaves_the_signed_preview_facts_intact(self):
        april = self.confirm_april()
        self.reanchor_later()
        preview = self.service_preview(start=REMAINDER_START, end=END,
                                       close=ANCHOR_CENTS, recheck_of=april.pk)
        digest = preview.snapshot_digest
        as_dict = json.dumps(preview.as_dict(), sort_keys=True, default=str)
        context = _preview_context(preview, token="display-only")
        self.assertEqual(preview.snapshot_digest, digest)
        self.assertEqual(json.dumps(preview.as_dict(), sort_keys=True, default=str),
                         as_dict)
        panel = context["preview"]["recheck"]
        self.assertEqual(panel["superseded_head"],
                         {"start": START.isoformat(), "end": LATER_ANCHOR.isoformat()})

    def test_the_original_bounds_attempt_refuses_with_the_remainder_guidance(self):
        april = self.confirm_april()
        self.reanchor_later()
        before = self.bookkeeping()
        response = self.post_preview(start=START, end=END, recheck_of=april.pk)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("preview", response.context)
        self.assertTrue(response.context["reconcile_form"].non_field_errors())
        body = self.body(response)
        self.assertIn("must start exactly the day after the verified closing date",
                      body)
        self.assertIn(GUIDE_REMAINDER, body)
        self.assertEqual(self.bookkeeping(), before)

    def test_confirming_through_the_page_amends_the_checkpoint_and_the_history_shows_both_bounds(self):
        april = self.confirm_april()
        self.reanchor_later()
        response = self.post_preview(start=REMAINDER_START, end=END,
                                     recheck_of=april.pk)
        token = response.context["token"]
        response = self.client.post(
            f"/accounts/financial/{self.bank.pk}/reconcile/",
            {"action": ACTION_CONFIRM, "token": token, "reason": REASON},
            follow=True)
        self.assertEqual(response.status_code, 200)
        row = self.stored(april)
        self.assertEqual(row.period_start, REMAINDER_START)
        self.assertEqual(row.status, RECONCILIATION_RECONCILED)
        self.assertEqual(StatementReconciliationReview.objects.count(), 2)

        history = self.client.get(
            f"/accounts/financial/{self.bank.pk}/reconcile/{april.pk}/history/")
        self.assertEqual(history.status_code, 200)
        body = self.body(history)
        self.assertIn(HISTORY_REMAINDER, body)
        self.assertIn(HISTORY_SUPERSEDED, body)
        # Both bounds stay visible: the recheck row names the stored bounds and
        # the superseded head, and the original review is still listed.
        self.assertIn(START.isoformat(), body)
        self.assertIn(END.isoformat(), body)
        self.assertIn(LATER_ANCHOR.isoformat(), body)
        self.assertEqual(sorted(row["revision"] for row in
                                history.context["revision_rows"]), [1, 2])

    def test_the_remainder_panel_never_appears_for_the_other_rechecks(self):
        april = self.confirm_april()
        self.reanchor_same_date()
        response = self.post_preview(start=START, end=END, close="900.00",
                                     recheck_of=april.pk)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["preview"]["ready"])
        self.assertNotIn(PANEL_HEADING, self.body(response))
        self.assertIn("the review was taken against", self.body(response))
