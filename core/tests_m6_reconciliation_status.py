"""M6-005 effective-status slice: tests for the read-only effective status
shown beside each stored reconciliation period.

Covered, through the real preview/confirmation/recheck services and the real
owner page: a forward period confirmed against the current verified checkpoint
derives as current; a bridged period whose whole reviewed chain re-resolves
derives as current; a reanchored root makes a stored Reconciled period
effectively stale with a reason naming both checkpoints while the stored row,
reviews and digests stay byte-identical; a removed (reversed, no-replacement)
opening root is reported as unavailable; a period with no opening lineage and
a period with no accepted review are reported stale; a re-accepted immediate
predecessor makes the later period stale while the rechecked predecessor
itself stays current; a predecessor moved to Needs Recheck breaks the bridge
for the period behind it; a stale ancestor deeper in the chain is reported by
the accepted chain walk even though the immediate predecessor still resolves;
a stored Needs Recheck keeps its stored status and a stored lock stays locked
while reporting stale lineage; a historical
reconstruction is labelled separately and stays current against an intact
root, keeps the Needs Recheck marking an accepted overlapping reanchor gives
it, and is reported as a stale reconstruction (not forward work) when an
out-of-band root revision moves underneath a stored Reconciled period; and
derivation plus the owner page write nothing — not a status, review, snapshot,
digest, impact, evidence or ledger row.

Synthetic accounts, synthetic PDFs and synthetic statements only, on the
isolated test database and the isolated ``DJANGO_DATA_DIR`` document storage
inherited from the environment. Fixture status changes stand in for what an
accepted correction command does to an overlapping period, and the one
out-of-band opening revision is a synthetic legacy-shaped root change that
never ran the period-marking command; the derivation under test itself never
writes.
"""

from __future__ import annotations

import json
from datetime import date

from django.utils import timezone

from core import ledger_corrections, ledger_cutover
from core.models import (
    CURRENCY_USD,
    JOURNAL_ENTRY_OPENING,
    RECONCILIATION_LOCKED,
    RECONCILIATION_NEEDS_RECHECK,
    RECONCILIATION_RECONCILED,
    PeriodImpact,
    StatementReconciliation,
    StatementReconciliationEvidence,
    StatementReconciliationReview,
)
from core.posting import post_event
from core.statement_reconciliation import preview_statement_reconciliation
from core.statement_reconciliation_confirmation import confirm_statement_reconciliation
from core.statement_reconciliation_evidence import (
    capture_statement_evidence,
    evidence_identity,
)
from core.statement_reconciliation_status import (
    EFFECTIVE_CURRENT,
    EFFECTIVE_LOCKED,
    EFFECTIVE_NEEDS_RECHECK,
    EFFECTIVE_STALE,
    LINEAGE_BRIDGED,
    LINEAGE_FORWARD,
    LINEAGE_HISTORICAL,
    effective_status_for_period,
)
from .tests_m6_reconciliation_views import ReconcilePageTestBase

ANCHOR = date(2026, 3, 31)
APRIL_START, APRIL_END = date(2026, 4, 1), date(2026, 4, 30)
MAY_START, MAY_END = date(2026, 5, 1), date(2026, 5, 31)
JUNE_START, JUNE_END = date(2026, 6, 1), date(2026, 6, 30)
PDF = b"%PDF-1.7 synthetic M6-005 effective-status statement\n%%EOF\n"
REVIEWER = "synthetic owner"
REASON = "Owner confirmed a synthetic statement against the protected PDF."


class EffectiveStatusTestBase(ReconcilePageTestBase):
    """One verified 2026-03-31 anchor at 100000 cents, one protected PDF, and
    zero-activity months that confirm cleanly through the accepted services."""

    def setUp(self):
        super().setUp()
        self.pdf = capture_statement_evidence(
            self.bank.pk, PDF, "synthetic-statement.pdf", "synthetic-owner")

    # --- fixtures ---------------------------------------------------------------
    def coverage(self, start, end):
        return [{"start": start, "end": end, "evidence": evidence_identity(self.pdf)}]

    def confirm_period(self, start, end, *, close=100000, historical_opening=None,
                       recheck_of=None):
        preview = preview_statement_reconciliation(
            self.bank.pk, period_start=start, period_end=end,
            statement_balance_cents=close,
            statement_evidence=evidence_identity(self.pdf),
            coverage_ranges=self.coverage(start, end),
            recheck_of=recheck_of, historical_opening_cents=historical_opening)
        self.assertTrue(preview.ready, preview.blockers)
        review = confirm_statement_reconciliation(
            self.bank.pk, period_start=start, period_end=end,
            statement_balance_cents=close, evidence_ref=self.pdf.evidence_id,
            coverage_ranges=self.coverage(start, end),
            reviewer=REVIEWER, reason=REASON,
            expected_digest=preview.snapshot_digest,
            historical_opening_cents=historical_opening, recheck_of=recheck_of)
        return review.reconciliation

    def move_to_recheck(self, period):
        """Stand-in for what an accepted correction does to an overlapping
        period: Needs Recheck with the prior review retained."""
        period.status = RECONCILIATION_NEEDS_RECHECK
        period.save(update_fields=["status", "updated_at"])
        return period

    def reconfirm(self, period, start, end, *, close=100000):
        """Move the period to Needs Recheck and recheck it through the
        accepted recheck path, appending its next review revision."""
        self.move_to_recheck(period)
        self.confirm_period(start, end, close=close, recheck_of=period.pk)
        period.refresh_from_db()  # the recheck holds it reconciled again
        return period

    def reanchor_root(self):
        """Reanchor to an earlier verified checkpoint. The reanchor's impact
        span (2026-02-28..2026-03-31) does not overlap April, so April stays
        stored as Reconciled while its reviewed root no longer matches."""
        ledger_cutover.reanchor(
            account=self.bank, new_anchor_date=date(2026, 2, 28),
            new_closing_balance_cents=90000, reviewer=REVIEWER,
            reason="Synthetic reanchor for effective-status derivation.",
            source_ref={"kind": "statement", "ref": "synthetic-feb-reanchor"})

    def derive(self, period):
        root = ledger_cutover.current_checkpoint_state(self.bank)
        return effective_status_for_period(period, root_state=root)

    def stored_facts(self):
        """Byte-exact stored facts of every period and review, so a write is
        never mistaken for a derivation."""
        periods = [(row.pk, row.status, row.updated_at, row.locked_at,
                    row.reviewed_by, row.reviewed_at, row.note,
                    json.dumps(row.prior_review, sort_keys=True))
                   for row in StatementReconciliation.objects.order_by("pk")]
        reviews = [(row.pk, row.revision, row.preview_digest,
                    row.request_fingerprint,
                    json.dumps(row.snapshot, sort_keys=True),
                    json.dumps(row.evidence_lineage, sort_keys=True))
                   for row in StatementReconciliationReview.objects.order_by("pk")]
        return periods, reviews


class CurrentLineageTests(EffectiveStatusTestBase):
    def test_a_forward_period_confirmed_against_the_current_root_is_current(self):
        period = self.confirm_period(APRIL_START, APRIL_END)
        result = self.derive(period)
        self.assertEqual(result["effective_status"], EFFECTIVE_CURRENT)
        self.assertEqual(result["lineage_kind"], LINEAGE_FORWARD)
        self.assertEqual(result["stale_reason"], "")
        period.refresh_from_db()
        self.assertEqual(period.status, RECONCILIATION_RECONCILED)

    def test_a_bridged_period_whose_chain_re_resolves_is_current(self):
        april = self.confirm_period(APRIL_START, APRIL_END)
        may = self.confirm_period(MAY_START, MAY_END)
        self.assertEqual(self.derive(may)["effective_status"], EFFECTIVE_CURRENT)
        self.assertEqual(self.derive(may)["lineage_kind"], LINEAGE_BRIDGED)
        self.assertEqual(self.derive(april)["lineage_kind"], LINEAGE_FORWARD)


class RootChangeTests(EffectiveStatusTestBase):
    def test_a_reanchored_root_makes_a_stored_period_stale_without_touching_it(self):
        period = self.confirm_period(APRIL_START, APRIL_END)
        before_periods, before_reviews = self.stored_facts()
        self.reanchor_root()
        result = self.derive(period)
        self.assertEqual(result["effective_status"], EFFECTIVE_STALE)
        self.assertIn("root checkpoint changed", result["stale_reason"])
        self.assertIn("closing 2026-03-31", result["stale_reason"])
        self.assertIn("closing 2026-02-28", result["stale_reason"])
        after_periods, after_reviews = self.stored_facts()
        self.assertEqual(after_periods, before_periods)
        self.assertEqual(after_reviews, before_reviews)
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)

    def test_a_root_replaced_by_a_no_checkpoint_revision_is_reported_unavailable(self):
        period = self.confirm_period(APRIL_START, APRIL_END)
        ledger_corrections.reverse_to_no_post(
            ledger_cutover._opening_event_key(self.bank), target_revision=1,
            actor=REVIEWER, reason="Synthetic opening removal for derivation.",
            economic_date=ANCHOR)
        root = ledger_cutover.current_checkpoint_state(self.bank)
        self.assertIsNotNone(root)
        self.assertFalse(root["is_checkpoint"])
        result = effective_status_for_period(period, root_state=root)
        self.assertEqual(result["effective_status"], EFFECTIVE_STALE)
        self.assertIn("not a verified checkpoint", result["stale_reason"])
        period.refresh_from_db()
        self.assertEqual(period.status, RECONCILIATION_RECONCILED)

    def test_a_stored_period_on_an_account_without_any_lineage_is_stale(self):
        row = StatementReconciliation.objects.create(
            account=self.card, period_start=APRIL_START, period_end=APRIL_END,
            status=RECONCILIATION_RECONCILED)
        result = effective_status_for_period(
            row, root_state=ledger_cutover.current_checkpoint_state(self.card))
        self.assertEqual(result["effective_status"], EFFECTIVE_STALE)
        self.assertIn("no opening checkpoint", result["stale_reason"])
        row.refresh_from_db()
        self.assertEqual(row.status, RECONCILIATION_RECONCILED)

    def test_a_reconciled_period_without_an_accepted_review_is_stale(self):
        row = StatementReconciliation.objects.create(
            account=self.bank, period_start=date(2026, 2, 1),
            period_end=date(2026, 2, 28), status=RECONCILIATION_RECONCILED)
        result = self.derive(row)
        self.assertEqual(result["effective_status"], EFFECTIVE_STALE)
        self.assertIn("no accepted review snapshot", result["stale_reason"])


class PredecessorChangeTests(EffectiveStatusTestBase):
    def test_a_reaccepted_predecessor_makes_the_later_period_stale(self):
        april = self.confirm_period(APRIL_START, APRIL_END)
        may = self.confirm_period(MAY_START, MAY_END)
        june = self.confirm_period(JUNE_START, JUNE_END)
        self.reconfirm(may, MAY_START, MAY_END)

        june_result = self.derive(june)
        self.assertEqual(june_result["effective_status"], EFFECTIVE_STALE)
        self.assertIn("immediate predecessor", june_result["stale_reason"])
        self.assertIn("revision 1", june_result["stale_reason"])
        self.assertIn("revision 2", june_result["stale_reason"])
        # The rechecked predecessor and its own root stay current.
        self.assertEqual(self.derive(may)["effective_status"], EFFECTIVE_CURRENT)
        self.assertEqual(self.derive(april)["effective_status"], EFFECTIVE_CURRENT)
        june.refresh_from_db()
        self.assertEqual(june.status, RECONCILIATION_RECONCILED)
        self.assertEqual(StatementReconciliationReview.objects.count(), 4)

    def test_a_predecessor_moved_to_needs_recheck_breaks_the_bridge_behind_it(self):
        self.confirm_period(APRIL_START, APRIL_END)
        may = self.confirm_period(MAY_START, MAY_END)
        june = self.confirm_period(JUNE_START, JUNE_END)
        self.move_to_recheck(may)

        # The stored actionable status is kept for the period a correction moved.
        may_result = self.derive(may)
        self.assertEqual(may_result["effective_status"], EFFECTIVE_NEEDS_RECHECK)
        self.assertEqual(may_result["stale_reason"], "")
        # The period behind it can no longer bridge over the unreviewed link.
        june_result = self.derive(june)
        self.assertEqual(june_result["effective_status"], EFFECTIVE_STALE)
        self.assertIn("only a reconciled or a locked", june_result["stale_reason"])


class StaleAncestorTests(EffectiveStatusTestBase):
    def test_a_stale_ancestor_is_reported_behind_an_intact_immediate_predecessor(self):
        april = self.confirm_period(APRIL_START, APRIL_END)
        may = self.confirm_period(MAY_START, MAY_END)
        june = self.confirm_period(JUNE_START, JUNE_END)
        # April (the chain root's child) gains a new accepted review; May and
        # June are untouched, so June's immediate predecessor (May) still
        # resolves exactly as June recorded it while the deeper ancestor does not.
        self.reconfirm(april, APRIL_START, APRIL_END)

        june_result = self.derive(june)
        self.assertEqual(june_result["effective_status"], EFFECTIVE_STALE)
        self.assertIn("the ancestor is stale against the current records",
                      june_result["stale_reason"])
        self.assertIn("chain from this period back to the verified checkpoint",
                      june_result["stale_reason"])
        # May sits between them: its own immediate link is the replaced one.
        may_result = self.derive(may)
        self.assertEqual(may_result["effective_status"], EFFECTIVE_STALE)
        self.assertIn("immediate predecessor", may_result["stale_reason"])
        for period in (april, may, june):
            period.refresh_from_db()
        self.assertEqual(april.status, RECONCILIATION_RECONCILED)
        self.assertEqual(may.status, RECONCILIATION_RECONCILED)
        self.assertEqual(june.status, RECONCILIATION_RECONCILED)


class StoredStatusPreservedTests(EffectiveStatusTestBase):
    def test_needs_recheck_keeps_its_stored_status_even_after_the_root_moves(self):
        period = self.confirm_period(APRIL_START, APRIL_END)
        self.move_to_recheck(period)
        self.reanchor_root()
        result = self.derive(period)
        self.assertEqual(result["effective_status"], EFFECTIVE_NEEDS_RECHECK)
        self.assertEqual(result["stale_reason"], "")
        period.refresh_from_db()
        self.assertEqual(period.status, RECONCILIATION_NEEDS_RECHECK)

    def test_a_locked_period_keeps_its_lock_and_reports_stale_lineage(self):
        period = self.confirm_period(APRIL_START, APRIL_END)
        period.status = RECONCILIATION_LOCKED
        period.locked_at = timezone.now()
        period.save(update_fields=["status", "locked_at", "updated_at"])
        locked_at = period.locked_at
        self.reanchor_root()
        result = self.derive(period)
        self.assertEqual(result["effective_status"], EFFECTIVE_LOCKED)
        self.assertIn("root checkpoint changed", result["stale_reason"])
        period.refresh_from_db()
        self.assertEqual(period.status, RECONCILIATION_LOCKED)
        self.assertEqual(period.locked_at, locked_at)
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)


class HistoricalSeparationTests(EffectiveStatusTestBase):
    def test_a_reconstruction_is_current_and_labelled_separately_from_forward(self):
        historical = self.confirm_period(
            date(2026, 3, 1), ANCHOR, close=100000, historical_opening=100000)
        april = self.confirm_period(APRIL_START, APRIL_END)
        result = self.derive(historical)
        self.assertEqual(result["effective_status"], EFFECTIVE_CURRENT)
        self.assertEqual(result["lineage_kind"], LINEAGE_HISTORICAL)
        # The forward period beside it keeps its own forward lineage.
        self.assertEqual(self.derive(april)["lineage_kind"], LINEAGE_FORWARD)

    def test_a_reanchor_marks_an_overlapping_reconstruction_and_it_stays_marked(self):
        # The accepted reanchor's impact span always includes the old anchor
        # date, and a reconstruction ends exactly on it, so the command itself
        # moves the reconstruction to Needs Recheck. The derivation keeps that
        # stored actionable marking instead of re-deriving it as stale.
        historical = self.confirm_period(
            date(2026, 3, 1), ANCHOR, close=100000, historical_opening=100000)
        april = self.confirm_period(APRIL_START, APRIL_END)
        self.reanchor_root()
        historical.refresh_from_db()
        april.refresh_from_db()
        self.assertEqual(historical.status, RECONCILIATION_NEEDS_RECHECK)
        result = self.derive(historical)
        self.assertEqual(result["effective_status"], EFFECTIVE_NEEDS_RECHECK)
        self.assertEqual(result["stale_reason"], "")
        # April sits outside the reanchor's span: stored Reconciled, derived stale.
        self.assertEqual(april.status, RECONCILIATION_RECONCILED)
        self.assertEqual(self.derive(april)["effective_status"], EFFECTIVE_STALE)

    def test_a_reconstruction_stored_reconciled_behind_a_moved_root_is_stale(self):
        # A legacy-shaped out-of-band opening revision — a root change that
        # never ran the period-marking command — leaves the reconstruction
        # stored as Reconciled while its restated root no longer stands. The
        # derivation reports it as a stale reconstruction, never as forward work.
        historical = self.confirm_period(
            date(2026, 3, 1), ANCHOR, close=100000, historical_opening=100000)
        post_event(
            event_key=ledger_cutover._opening_event_key(self.bank), revision=2,
            currency=CURRENCY_USD, economic_date=date(2026, 2, 28), actor=REVIEWER,
            reason="Synthetic out-of-band opening revision for derivation.",
            lines=[], no_business_posting=True, entry_type=JOURNAL_ENTRY_OPENING,
            source_refs=[{"kind": "opening_checkpoint",
                          "ref": "synthetic-out-of-band-anchor",
                          "account_id": self.bank.pk,
                          "closing_balance_cents": 90000,
                          "closing_date": "2026-02-28", "reviewer": REVIEWER}],
            confirmed=True)
        historical.refresh_from_db()
        self.assertEqual(historical.status, RECONCILIATION_RECONCILED)
        result = self.derive(historical)
        self.assertEqual(result["effective_status"], EFFECTIVE_STALE)
        self.assertEqual(result["lineage_kind"], LINEAGE_HISTORICAL)
        self.assertIn("no longer restates", result["stale_reason"])
        self.assertIn("reconstruction", result["stale_reason"])


class NoWritesTests(EffectiveStatusTestBase):
    def test_derivation_and_the_owner_page_write_nothing(self):
        self.confirm_period(APRIL_START, APRIL_END)
        self.confirm_period(MAY_START, MAY_END)
        before_periods, before_reviews = self.stored_facts()
        before_ledger = self.ledger_counts()
        before_impacts = PeriodImpact.objects.count()
        before_evidence = 1

        periods = list(StatementReconciliation.objects.order_by("pk"))
        for period in periods:
            self.derive(period)
        response = self.page()
        for period in periods:
            self.derive(period)

        after_periods, after_reviews = self.stored_facts()
        self.assertEqual(after_periods, before_periods)
        self.assertEqual(after_reviews, before_reviews)
        self.assertEqual(self.ledger_counts(), before_ledger)
        self.assertEqual(PeriodImpact.objects.count(), before_impacts)
        self.assertEqual(StatementReconciliationEvidence.objects.count(),
                         before_evidence)
        rows = response.context["period_rows"]
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertIn(row["effective_status"],
                          (EFFECTIVE_CURRENT, EFFECTIVE_STALE,
                           EFFECTIVE_NEEDS_RECHECK, EFFECTIVE_LOCKED))
            self.assertEqual(row["effective_status"], EFFECTIVE_CURRENT)


class PageDisplayTests(EffectiveStatusTestBase):
    def test_the_page_shows_stored_and_effective_status_side_by_side(self):
        self.confirm_period(APRIL_START, APRIL_END)
        row = self.page().context["period_rows"][0]
        self.assertEqual(row["status_label"], "Reconciled")
        self.assertEqual(row["effective_status"], EFFECTIVE_CURRENT)
        content = self.page().content.decode()
        self.assertIn("lineage intact", content)
        self.assertNotIn("stale — recheck needed", content)

    def test_the_page_shows_the_stale_reason_beside_the_unchanged_stored_label(self):
        self.confirm_period(APRIL_START, APRIL_END)
        self.reanchor_root()
        response = self.page()
        row = response.context["period_rows"][0]
        self.assertEqual(row["status_label"], "Reconciled")
        self.assertEqual(row["effective_status"], EFFECTIVE_STALE)
        self.assertIn("root checkpoint changed", row["stale_reason"])
        content = response.content.decode()
        self.assertIn("stale — review needed", content)
        self.assertIn("root checkpoint changed", content)
        self.assertIn("Effective status", content)

    def test_the_page_labels_a_reconstruction_and_keeps_forward_periods_separate(self):
        self.confirm_period(date(2026, 3, 1), ANCHOR, close=100000,
                            historical_opening=100000)
        self.confirm_period(APRIL_START, APRIL_END)
        rows = self.page().context["period_rows"]
        self.assertEqual([row["lineage_kind"] for row in rows],
                         [LINEAGE_HISTORICAL, LINEAGE_FORWARD])
        content = self.page().content.decode()
        self.assertIn("reconstruction", content)
