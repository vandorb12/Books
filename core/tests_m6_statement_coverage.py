"""M6-005 coverage read-model slice: tests for ``core.statement_coverage``.

Covered, through the real preview/confirmation/recheck services: a confirmed
zero-activity month is verified forward coverage with no transaction anywhere in
the book; transaction dates, an opening balance and a nonempty label never create
coverage; a verified balance anchor does not itself establish a covered day; explicit
gaps are reported only inside the caller's inclusive range and each names where
the uncovered days sit; a reviewed period claims only the dates its saved
``evidence_lineage`` names, and a lineage range reaching outside the reviewed
period is unknown rather than current; a late anchor never turns the earlier
year into coverage; reconstructed history and verified forward coverage are
reported as separate classes and never summed; a replaced root, a re-accepted
predecessor and a stale reconstruction make the affected dates reviewed-but-stale,
never verified; a period with no accepted review, a review with empty, malformed
or unresolvable lineage, and a lineage citing a source preserved for another
account are all unknown, never silently current; a formally locked period with
intact lineage still counts as read-only coverage while keeping its lock label,
and a locked period with stale lineage does not; one account's coverage never
names another account's periods or sources; and the read model writes nothing —
no period, review, snapshot, lineage, evidence, import, movement, period impact,
opening revision or ledger row.

Synthetic accounts, synthetic PDFs and synthetic statements only, on the isolated
test database and the isolated ``DJANGO_DATA_DIR`` document storage inherited from
the environment. Fixture status changes stand in for what an accepted correction
command does to an overlapping period, and the crafted checkpoints and reviews
stand in for stored records an accepted confirmation could have produced, so the
malformed-lineage and missing-lineage states are reachable at all; the coverage
read model under test itself never writes.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import date, datetime, timedelta

from django.utils import timezone

from core import ledger_cutover
from core.models import (
    RECONCILIATION_LOCKED,
    RECONCILIATION_NEEDS_RECHECK,
    RECONCILIATION_RECONCILED,
    PeriodImpact,
    PostingRecord,
    StatementImport,
    StatementMovement,
    StatementReconciliation,
    StatementReconciliationEvidence,
    StatementReconciliationReview,
)
from core.statement_coverage import (
    CHECKPOINT_ABSENT,
    CHECKPOINT_VERIFIED,
    COVERAGE_CHECKPOINT,
    COVERAGE_FORWARD,
    COVERAGE_RECONSTRUCTED,
    GAP_AFTER_COVERAGE,
    GAP_BEFORE_CHECKPOINT,
    GAP_BETWEEN_COVERAGE,
    GAP_NO_COVERAGE,
    GAP_STALE_REVIEW,
    GAP_UNKNOWN_LINEAGE,
    StatementCoverageAccountMissing,
    StatementCoverageInputError,
    account_statement_coverage,
)
from core.statement_reconciliation import preview_statement_reconciliation
from core.statement_reconciliation_confirmation import confirm_statement_reconciliation, _canonical_digest
from core.statement_reconciliation_evidence import (
    capture_statement_evidence,
    evidence_identity,
)
from core.statement_reconciliation_status import current_root_checkpoint
from .tests_m6_statement_match import MatchTestBase

ANCHOR = date(2026, 3, 31)
APRIL_START, APRIL_END = date(2026, 4, 1), date(2026, 4, 30)
MAY_START, MAY_END = date(2026, 5, 1), date(2026, 5, 31)
JUNE_START, JUNE_END = date(2026, 6, 1), date(2026, 6, 30)
LATE_ANCHOR = date(2026, 11, 30)
DECEMBER_START, DECEMBER_END = date(2026, 12, 1), date(2026, 12, 31)
PDF = b"%PDF-1.7 synthetic M6-005 coverage read-model statement\n%%EOF\n"
CARD_PDF = b"%PDF-1.7 synthetic M6-005 card statement\n%%EOF\n"
REVIEWER = "synthetic owner"
REASON = "Owner confirmed a synthetic statement against the protected PDF."
DIGEST = hashlib.sha256(b"synthetic-coverage-fixture").hexdigest()


class CoverageReadModelTestBase(MatchTestBase):
    """One verified 2026-03-31 anchor at 100000 cents, one protected PDF, and
    zero-activity months that confirm cleanly through the accepted services."""

    def setUp(self):
        super().setUp()
        ledger_cutover.record_opening_position(
            account=self.bank, closing_balance_cents=100000, economic_date=ANCHOR,
            source_ref={"kind": "statement", "ref": "synthetic-march-anchor"},
            reviewer=REVIEWER)
        self.pdf = capture_statement_evidence(
            self.bank.pk, PDF, "synthetic-statement.pdf", "synthetic-owner")

    # --- fixtures ---------------------------------------------------------------
    def coverage(self, start, end, evidence=None):
        return [{"start": start, "end": end,
                 "evidence": evidence_identity(evidence or self.pdf)}]

    def confirm_period(self, start, end, *, account=None, evidence=None,
                       close=100000, historical_opening=None, recheck_of=None):
        account = account or self.bank
        preview = preview_statement_reconciliation(
            account.pk, period_start=start, period_end=end,
            statement_balance_cents=close,
            statement_evidence=evidence_identity(evidence or self.pdf),
            coverage_ranges=self.coverage(start, end, evidence),
            recheck_of=recheck_of, historical_opening_cents=historical_opening)
        self.assertTrue(preview.ready, preview.blockers)
        review = confirm_statement_reconciliation(
            account.pk, period_start=start, period_end=end,
            statement_balance_cents=close,
            evidence_ref=(evidence or self.pdf).evidence_id,
            coverage_ranges=self.coverage(start, end, evidence),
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
        """Move the period to Needs Recheck and recheck it through the accepted
        recheck path, appending its next review revision."""
        self.move_to_recheck(period)
        self.confirm_period(start, end, close=close, recheck_of=period.pk)
        period.refresh_from_db()
        return period

    def lock(self, period):
        """Stand-in for a formally locked checkpoint: the stored status and its
        lock timestamp, exactly as M4 records them."""
        period.status = RECONCILIATION_LOCKED
        period.locked_at = timezone.now()
        period.save(update_fields=["status", "locked_at", "updated_at"])
        period.refresh_from_db()
        return period

    def reanchor_root(self, account=None):
        """Reanchor to an earlier verified checkpoint. The reanchor's impact span
        (2026-02-28..2026-03-31) does not overlap April, so April stays stored as
        Reconciled while its reviewed root no longer matches."""
        ledger_cutover.reanchor(
            account=account or self.bank, new_anchor_date=date(2026, 2, 28),
            new_closing_balance_cents=90000, reviewer=REVIEWER,
            reason="Synthetic reanchor for the coverage read model.",
            source_ref={"kind": "statement", "ref": "synthetic-feb-reanchor"})

    def root_checkpoint(self, account=None):
        """The current verified checkpoint in exactly the shape the accepted
        lineage walk compares, so a crafted review names a real root."""
        return current_root_checkpoint(
            ledger_cutover.current_checkpoint_state(account or self.bank))

    def account_evidence(self, account):
        """The protected statement of the account a crafted review belongs to.
        A card's own review reads a card statement, never another account's."""
        if account.pk == self.bank.pk:
            return self.pdf
        return capture_statement_evidence(
            account.pk, CARD_PDF, "synthetic-card-statement.pdf", "synthetic-owner")

    def bridge_link(self, predecessor):
        """The exact prior-review link a bridged period's review records, in the
        shape ``_prior_review_facts`` compares: a crafted period needs one to
        stand for a real reviewed bridge."""
        review = (predecessor.reconciliation_reviews
                  .order_by("-revision", "-id").first())
        return {
            "reconciliation_id": predecessor.pk,
            "review_id": str(review.review_id),
            "review_revision": review.revision,
            "period_start": predecessor.period_start.isoformat(),
            "period_end": predecessor.period_end.isoformat(),
            "closing_balance_cents": 100000,
        }

    def craft_period(self, start, end, *, account=None,
                     status=RECONCILIATION_RECONCILED, lineage="default",
                     snapshot_extra=None):
        """One stored checkpoint with one accepted review of its own, for the
        states an accepted confirmation cannot produce: a period wider than its
        lineage, a lineage that reaches outside the period, empty, malformed or
        unresolvable lineage, and a checkpoint with no review at all."""
        account = account or self.bank
        own_evidence = self.account_evidence(account)
        period = StatementReconciliation.objects.create(
            account=account, period_start=start, period_end=end, status=status,
            reviewed_by=REVIEWER, reviewed_at=timezone.now(), note=REASON)
        if lineage is None:
            return period
        lineage_rows = {
            "default": [self.lineage_entry(start, end, evidence=own_evidence)],
            "partial": [self.lineage_entry(start, _mid(start, end),
                                           evidence=own_evidence)],
            "outside": [self.lineage_entry(start, end, evidence=own_evidence),
                        self.lineage_entry(end + timedelta(days=1),
                                           end + timedelta(days=10),
                                           evidence=own_evidence)],
            "empty": [],
            "malformed": [{"kind": "statement-pdf"},
                          {"range": {"start": start.isoformat(),
                                     "end": end.isoformat()},
                           "kind": "not-a-source-kind", "evidence_id": "not-a-uuid"}],
            "absent_source": [self.lineage_entry(
                start, end, evidence=own_evidence, evidence_id=str(uuid.uuid4()))],
            # Another account's protected statement: never this account's
            # coverage, even though the saved entry is otherwise well-formed.
            "other_account": [self.lineage_entry(start, end)],
        }[lineage]
        snapshot = {
            "version": "m6-005-preview-1",
            "account": {"id": account.pk, "name": account.name,
                        "type": account.account_type, "ownership": account.ownership,
                        "currency": account.currency},
            "checkpoint": self.root_checkpoint(account),
            "period": {"start": start.isoformat(), "end": end.isoformat()},
            "statement": {"balance_cents": 100000,
                          "evidence": evidence_identity(own_evidence)},
            "coverage_ranges": [], "movements": [], "unsupported_movements": [],
            "unregistered_rows": [], "reviewed_periods": [],
        }
        snapshot["coverage_ranges"] = [
            {"start": row["range"]["start"], "end": row["range"]["end"],
             "evidence": {"kind": row.get("kind"), "ref": row.get("evidence_id")},
             "counts_as_coverage": True}
            for row in lineage_rows if isinstance(row, dict)
            and isinstance(row.get("range"), dict)
            and "start" in row["range"] and "end" in row["range"]
        ]
        snapshot.update(snapshot_extra or {})
        StatementReconciliationReview.objects.create(
            request_id=uuid.uuid4(), reconciliation=period,
            evidence=own_evidence, reviewer=REVIEWER, reviewed_at=timezone.now(),
            review_reason=REASON, revision=1, snapshot=snapshot,
            evidence_lineage=lineage_rows, preview_digest=_canonical_digest(snapshot),
            request_fingerprint=DIGEST)
        return period

    def lineage_entry(self, start, end, *, evidence=None, evidence_id=None):
        source = evidence or self.pdf
        return {
            "range": {"start": start.isoformat(), "end": end.isoformat()},
            "kind": "statement-pdf",
            "evidence_id": evidence_id or str(source.evidence_id),
            "original_filename": source.original_filename,
            "file_sha256": source.file_sha256,
            "byte_length": source.byte_length,
        }

    # --- reads ------------------------------------------------------------------
    def read(self, start, end, account=None):
        account_pk = getattr(account, "pk", account if account is not None
                             else self.bank.pk)
        return account_statement_coverage(account_pk, range_start=start,
                                          range_end=end)

    def gap_kinds(self, result):
        return [(gap["start"], gap["end"], gap["kind"]) for gap in result["gaps"]]

    def stored_facts(self):
        """Byte-exact stored facts of everything the read model reads, so a write
        can never be mistaken for a derivation."""
        periods = [(row.pk, row.status, row.updated_at, row.locked_at,
                    row.reviewed_by, row.reviewed_at, row.note,
                    json.dumps(row.prior_review, sort_keys=True))
                   for row in StatementReconciliation.objects.order_by("pk")]
        reviews = [(row.pk, row.revision, row.preview_digest,
                    row.request_fingerprint, row.review_reason,
                    json.dumps(row.snapshot, sort_keys=True),
                    json.dumps(row.evidence_lineage, sort_keys=True))
                   for row in StatementReconciliationReview.objects.order_by("pk")]
        evidence = [(row.evidence_id, row.storage_key, row.original_filename,
                     row.file_sha256, row.byte_length)
                    for row in StatementReconciliationEvidence.objects.order_by("pk")]
        return periods, reviews, evidence

    def book_counts(self):
        counts = self.ledger_counts()
        counts["evidence"] = StatementReconciliationEvidence.objects.count()
        counts["imports"] = StatementImport.objects.count()
        counts["movements"] = StatementMovement.objects.count()
        counts["opening_revisions"] = PostingRecord.objects.count()
        counts["impacts"] = PeriodImpact.objects.count()
        return counts


def _mid(start, end):
    return start + (end - start) // 2


# ---------------------------------------------------------------------------
# Verified forward coverage, and what never creates it
# ---------------------------------------------------------------------------

class VerifiedForwardCoverageTests(CoverageReadModelTestBase):
    def test_a_zero_activity_reviewed_month_is_verified_coverage(self):
        period = self.confirm_period(APRIL_START, APRIL_END)
        self.assertEqual(StatementMovement.objects.count(), 0)
        result = self.read(APRIL_START, APRIL_END)

        self.assertEqual(result["version"], "m6-005-coverage-read-model-1")
        self.assertEqual(result["account"]["id"], self.bank.pk)
        self.assertEqual(result["checkpoint_status"], CHECKPOINT_VERIFIED)
        self.assertEqual(result["verified_checkpoint"]["closing_date"],
                         ANCHOR.isoformat())
        self.assertEqual(result["verified_checkpoint"]["closing_balance_cents"],
                         100000)
        self.assertEqual(result["checkpoint_reason"], "")

        summary = result["day_summary"]
        self.assertEqual((summary["requested_days"], summary["verified_days"]),
                         (30, 30))
        self.assertEqual(summary["verified_forward_days"], 30)
        self.assertEqual((summary["reconstructed_days"],
                          summary["checkpoint_anchor_days"]), (0, 0))
        self.assertEqual((summary["gap_days"], summary["gap_count"]), (0, 0))
        self.assertEqual(result["gaps"], [])
        self.assertEqual(result["verified_range_overlaps"], [])
        self.assertEqual(result["verified_ranges"], [
            {"start": "2026-04-01", "end": "2026-04-30", "days": 30,
             "coverage_classes": [COVERAGE_FORWARD]}])
        self.assertTrue(result["claims"]["requested_range_fully_covered"])
        self.assertEqual(result["claims"]["earliest_verified_forward_date"], "2026-04-01")
        self.assertEqual(result["claims"]["latest_verified_forward_date"],
                         "2026-04-30")

        entry, = result["coverage_entries"]
        self.assertEqual(entry["reconciliation_id"], period.pk)
        self.assertEqual(entry["review_revision"], 1)
        self.assertTrue(entry["verified"])
        self.assertEqual(entry["coverage_class"], COVERAGE_FORWARD)
        self.assertEqual(entry["coverage_kind"], "statement-pdf")
        self.assertTrue(entry["within_reviewed_period"])
        self.assertEqual(entry["reason"], "")
        self.assertEqual(entry["range"]["start"], "2026-04-01")
        self.assertEqual(entry["range"]["end"], "2026-04-30")
        self.assertEqual(entry["source"]["evidence_id"], str(self.pdf.evidence_id))
        self.assertEqual(entry["source"]["file_sha256"], self.pdf.file_sha256)

        row, = result["reviewed_periods"]
        self.assertEqual(row["reconciliation_id"], period.pk)
        self.assertEqual(row["stored_status"], RECONCILIATION_RECONCILED)
        self.assertEqual(row["stored_status_label"], "Reconciled")
        self.assertEqual(row["effective_status"], "current")
        self.assertEqual(row["lineage_kind"], "forward")
        self.assertEqual(row["stale_reason"], "")
        self.assertTrue(row["lineage_counts_today"])
        self.assertEqual(row["coverage_class"], COVERAGE_FORWARD)
        self.assertEqual(row["accepted_review_count"], 1)
        self.assertEqual(row["latest_review"]["revision"], 1)
        self.assertEqual(row["latest_review"]["review_reason"], REASON)
        self.assertTrue(row["overlaps_requested_range"])

    def test_coverage_is_never_inferred_from_transaction_dates(self):
        self.movement(self.bank, 250000, on=date(2026, 4, 10),
                      description="Synthetic deposit")
        self.movement(self.bank, -40000, on=date(2026, 5, 20),
                      description="Synthetic purchase")
        result = self.read(ANCHOR, MAY_END)

        self.assertEqual(StatementMovement.objects.count(), 2)
        self.assertEqual(result["reviewed_periods"], [])
        self.assertEqual(result["coverage_entries"], [])
        # Neither movements nor a verified opening balance establish coverage.
        self.assertEqual(result["verified_ranges"], [])
        summary = result["day_summary"]
        self.assertEqual((summary["verified_days"],
                          summary["checkpoint_anchor_days"]), (0, 0))
        self.assertEqual((summary["verified_forward_days"],
                          summary["unreviewed_days"]), (0, 62))
        self.assertEqual(self.gap_kinds(result),
                         [("2026-03-31", "2026-03-31", GAP_BEFORE_CHECKPOINT),
                          ("2026-04-01", "2026-05-31", GAP_NO_COVERAGE)])
        self.assertFalse(result["claims"]["requested_range_fully_covered"])
        self.assertIsNone(result["claims"]["earliest_verified_forward_date"])

        # With no anchor and no reviewed period there is no coverage at all.
        empty = self.read(APRIL_START, MAY_END, account=self.personal_card)
        self.assertEqual(empty["checkpoint_status"], CHECKPOINT_ABSENT)
        self.assertEqual(empty["day_summary"]["verified_days"], 0)
        self.assertEqual(self.gap_kinds(empty),
                         [("2026-04-01", "2026-05-31", GAP_NO_COVERAGE)])

    def test_the_verified_anchor_does_not_establish_coverage(self):
        self.confirm_period(APRIL_START, APRIL_END)
        result = self.read(ANCHOR, APRIL_END)
        self.assertIn("does not itself establish covered dates", result["claims"]["coverage_note"])
        self.assertIn("may have gaps", result["claims"]["coverage_note"])
        self.assertEqual(result["verified_ranges"], [
            {"start": "2026-04-01", "end": "2026-04-30", "days": 30,
             "coverage_classes": [COVERAGE_FORWARD]}])
        self.assertEqual(result["day_summary"]["checkpoint_anchor_days"], 0)
        self.assertFalse(result["claims"]["checkpoint_anchor_counted_in_range"])
        self.assertEqual(result["verified_range_overlaps"], [])

        earlier = self.read(date(2026, 3, 1), APRIL_END)
        self.assertEqual(self.gap_kinds(earlier),
                         [("2026-03-01", "2026-03-31", GAP_BEFORE_CHECKPOINT)])
        self.assertEqual(earlier["day_summary"]["unreviewed_days"], 31)
        self.assertEqual(earlier["day_summary"]["checkpoint_anchor_days"], 0)
        self.assertIn("never coverage of the earlier history",
                      earlier["gaps"][0]["reason"])


# ---------------------------------------------------------------------------
# Explicit gaps, only inside the caller's range
# ---------------------------------------------------------------------------

class GapTests(CoverageReadModelTestBase):
    def test_lineage_must_match_the_digested_reviewed_range(self):
        period = self.confirm_period(APRIL_START, APRIL_END)
        review = period.reconciliation_reviews.get()
        altered = [dict(review.evidence_lineage[0])]
        altered[0]["range"] = {"start": APRIL_START.isoformat(),
                               "end": date(2026, 4, 15).isoformat()}
        StatementReconciliationReview.objects.filter(pk=review.pk).update(
            evidence_lineage=altered)
        result = self.read(APRIL_START, APRIL_END)
        self.assertEqual(result["day_summary"]["verified_days"], 0)
        self.assertFalse(result["claims"]["requested_range_fully_covered"])

    def test_a_changed_snapshot_digest_cannot_establish_coverage(self):
        period = self.confirm_period(APRIL_START, APRIL_END)
        review = period.reconciliation_reviews.get()
        StatementReconciliationReview.objects.filter(pk=review.pk).update(
            preview_digest="0" * 64)
        result = self.read(APRIL_START, APRIL_END)
        self.assertEqual(result["day_summary"]["verified_days"], 0)
        self.assertFalse(result["claims"]["requested_range_fully_covered"])

    def test_days_after_verified_coverage_are_one_explicit_gap(self):
        self.confirm_period(APRIL_START, APRIL_END)
        result = self.read(APRIL_START, JUNE_END)
        self.assertEqual(self.gap_kinds(result),
                         [("2026-05-01", "2026-06-30", GAP_AFTER_COVERAGE)])
        self.assertEqual(result["gaps"][0]["days"], 61)
        self.assertIn("verified coverage stops at 2026-04-30",
                      result["gaps"][0]["reason"])
        self.assertEqual(result["day_summary"]["verified_forward_days"], 30)
        self.assertEqual(result["day_summary"]["unreviewed_days"], 61)
        self.assertFalse(result["claims"]["requested_range_fully_covered"])

    def test_a_reviewed_period_claims_only_the_dates_its_saved_lineage_names(self):
        self.craft_period(APRIL_START, APRIL_END, lineage="partial")
        result = self.read(APRIL_START, APRIL_END)

        entry, = result["coverage_entries"]
        self.assertTrue(entry["verified"])
        self.assertEqual(entry["range"]["end"], "2026-04-15")
        row, = result["reviewed_periods"]
        self.assertEqual(row["period_days"], 30)
        self.assertEqual(len(row["verified_coverage_ranges"]), 1)
        self.assertEqual(row["verified_coverage_ranges"][0]["end"], "2026-04-15")
        self.assertEqual(row["unverified_coverage_ranges"], [])
        self.assertEqual(result["day_summary"]["verified_forward_days"], 15)
        self.assertEqual(result["day_summary"]["unreviewed_days"], 15)
        self.assertEqual(self.gap_kinds(result),
                         [("2026-04-16", "2026-04-30", GAP_AFTER_COVERAGE)])

    def test_a_lineage_range_outside_the_reviewed_period_is_unknown(self):
        self.craft_period(APRIL_START, APRIL_END, lineage="outside")
        result = self.read(APRIL_START, MAY_END)

        first, second = result["coverage_entries"]
        self.assertTrue(first["verified"])
        self.assertFalse(second["verified"])
        self.assertFalse(second["within_reviewed_period"])
        self.assertIn("outside the reviewed period", second["reason"])
        self.assertEqual(result["day_summary"]["verified_forward_days"], 30)
        self.assertEqual(result["day_summary"]["unknown_lineage_days"], 10)
        self.assertEqual(self.gap_kinds(result), [
            ("2026-05-01", "2026-05-10", GAP_UNKNOWN_LINEAGE),
            ("2026-05-11", "2026-05-31", GAP_AFTER_COVERAGE)])

    def test_gaps_are_reported_only_inside_the_requested_range(self):
        self.confirm_period(APRIL_START, APRIL_END)
        result = self.read(MAY_START, MAY_END)
        self.assertEqual(result["verified_ranges"], [])
        self.assertEqual(self.gap_kinds(result),
                         [("2026-05-01", "2026-05-31", GAP_AFTER_COVERAGE)])
        for gap in result["gaps"]:
            self.assertGreaterEqual(gap["start"], "2026-05-01")
            self.assertLessEqual(gap["end"], "2026-05-31")
        row, = result["reviewed_periods"]
        self.assertFalse(row["overlaps_requested_range"])
        self.assertEqual(row["period_end"], "2026-04-30")

    def test_a_gap_inside_the_reviewed_history_is_never_skipped(self):
        april = self.craft_period(APRIL_START, APRIL_END, lineage="partial")
        self.craft_period(MAY_START, MAY_END,
                          snapshot_extra={"prior_review": self.bridge_link(april)})
        result = self.read(APRIL_START, MAY_END)
        self.assertEqual(self.gap_kinds(result),
                         [("2026-04-16", "2026-04-30", GAP_BETWEEN_COVERAGE)])
        self.assertEqual(result["day_summary"]["verified_forward_days"], 46)
        self.assertEqual(result["day_summary"]["unreviewed_days"], 15)
        self.assertIn("between the verified coverage ending 2026-04-15",
                      result["gaps"][0]["reason"])
        self.assertIn("starting 2026-05-01", result["gaps"][0]["reason"])


# ---------------------------------------------------------------------------
# A late anchor, and reconstructed history beside forward coverage
# ---------------------------------------------------------------------------

class LateAnchorTests(CoverageReadModelTestBase):
    def test_a_late_anchor_never_claims_the_year_before_it(self):
        ledger_cutover.record_opening_position(
            account=self.card, closing_balance_cents=100000,
            economic_date=LATE_ANCHOR,
            source_ref={"kind": "statement", "ref": "synthetic-november-anchor"},
            reviewer=REVIEWER)
        card_pdf = capture_statement_evidence(
            self.card.pk, CARD_PDF, "card-december.pdf", "synthetic-owner")
        self.confirm_period(DECEMBER_START, DECEMBER_END, account=self.card,
                            evidence=card_pdf)

        result = self.read(date(2026, 1, 1), DECEMBER_END, account=self.card)
        self.assertEqual(result["verified_checkpoint"]["closing_date"],
                         LATE_ANCHOR.isoformat())
        summary = result["day_summary"]
        self.assertEqual(summary["requested_days"], 365)
        self.assertEqual(summary["verified_days"], 31)
        self.assertEqual(summary["verified_forward_days"], 31)
        self.assertEqual(summary["checkpoint_anchor_days"], 0)
        self.assertEqual(summary["unreviewed_days"], 334)
        self.assertEqual(self.gap_kinds(result),
                         [("2026-01-01", "2026-11-30", GAP_BEFORE_CHECKPOINT)])
        self.assertIn("late anchor is never coverage",
                      result["gaps"][0]["reason"])
        self.assertFalse(result["claims"]["requested_range_fully_covered"])
        self.assertEqual(result["claims"]["checkpoint_anchor_date"],
                         "2026-11-30")
        self.assertEqual(result["claims"]["earliest_verified_forward_date"], "2026-12-01")
        self.assertIsNone(result["claims"]["earliest_reconstructed_date"])

    def test_a_late_anchor_does_not_make_the_forward_period_look_anchored(self):
        self.confirm_period(APRIL_START, APRIL_END)
        result = self.read(APRIL_START, APRIL_END)
        self.assertEqual(result["day_summary"]["checkpoint_anchor_days"], 0)
        self.assertFalse(result["claims"]["checkpoint_anchor_counted_in_range"])


class ReconstructedCoverageTests(CoverageReadModelTestBase):
    def test_reconstruction_and_forward_coverage_are_separate_classes(self):
        historical = self.confirm_period(date(2026, 3, 1), ANCHOR,
                                         historical_opening=100000)
        self.confirm_period(APRIL_START, APRIL_END)
        result = self.read(date(2026, 3, 1), APRIL_END)

        self.assertEqual(result["verified_ranges"], [
            {"start": "2026-03-01", "end": "2026-03-31", "days": 31,
             "coverage_classes": [COVERAGE_RECONSTRUCTED]},
            {"start": "2026-04-01", "end": "2026-04-30", "days": 30,
             "coverage_classes": [COVERAGE_FORWARD]}])
        summary = result["day_summary"]
        self.assertEqual((summary["reconstructed_days"],
                          summary["verified_forward_days"]), (31, 30))
        # The reconstruction already names the anchor's closing day, so the
        # anchor is not counted twice and no overlap is invented.
        self.assertEqual(summary["checkpoint_anchor_days"], 0)
        self.assertFalse(result["claims"]["checkpoint_anchor_counted_in_range"])
        self.assertEqual(result["verified_range_overlaps"], [])
        self.assertEqual((summary["gap_days"], summary["gap_count"]), (0, 0))
        self.assertEqual(result["claims"]["earliest_reconstructed_date"], "2026-03-01")
        self.assertEqual(result["claims"]["latest_reconstructed_date"], "2026-03-31")
        self.assertEqual(result["claims"]["earliest_verified_forward_date"], "2026-04-01")

        classes = {row["reconciliation_id"]: row["coverage_class"]
                   for row in result["reviewed_periods"]}
        self.assertEqual(classes[historical.pk], COVERAGE_RECONSTRUCTED)
        self.assertEqual(result["reviewed_periods"][0]["lineage_kind"],
                         "historical")
        self.assertEqual(result["reviewed_periods"][0]["latest_review"]
                         ["snapshot_records_historical"], True)
        entries = [entry for entry in result["coverage_entries"]
                   if entry["reconciliation_id"] == historical.pk]
        self.assertEqual([(entry["verified"], entry["coverage_class"])
                          for entry in entries],
                         [(True, COVERAGE_RECONSTRUCTED)])

        earlier = self.read(date(2026, 2, 1), ANCHOR)
        self.assertEqual(earlier["day_summary"]["reconstructed_days"], 31)
        self.assertEqual(self.gap_kinds(earlier),
                         [("2026-02-01", "2026-02-28", GAP_BEFORE_CHECKPOINT)])

    def test_a_stale_reconstruction_is_reviewed_but_not_verified(self):
        historical = self.confirm_period(date(2026, 3, 1), ANCHOR,
                                         historical_opening=100000)
        self.confirm_period(APRIL_START, APRIL_END)
        self.reanchor_root()
        historical.refresh_from_db()
        self.assertEqual(historical.status, RECONCILIATION_NEEDS_RECHECK)

        result = self.read(date(2026, 3, 1), ANCHOR)
        self.assertEqual(result["day_summary"]["verified_days"], 0)
        self.assertEqual(result["day_summary"]["reconstructed_days"], 0)
        self.assertEqual(result["day_summary"]["stale_review_days"], 31)
        self.assertEqual(self.gap_kinds(result),
                         [("2026-03-01", "2026-03-31", GAP_STALE_REVIEW)])
        row = [row for row in result["reviewed_periods"]
               if row["reconciliation_id"] == historical.pk][0]
        self.assertEqual(row["stored_status"], RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(row["coverage_class"], "")
        self.assertFalse(row["lineage_counts_today"])
        entry = [entry for entry in result["coverage_entries"]
                 if entry["reconciliation_id"] == historical.pk][0]
        self.assertFalse(entry["verified"])
        self.assertTrue(entry["stale_review"])
        self.assertIn("Needs Recheck", entry["reason"])


# ---------------------------------------------------------------------------
# Stale lineage: a replaced root and a re-accepted predecessor
# ---------------------------------------------------------------------------

class StaleLineageTests(CoverageReadModelTestBase):
    def test_a_replaced_root_makes_a_stored_period_reviewed_but_stale(self):
        self.confirm_period(APRIL_START, APRIL_END)
        before = self.stored_facts()
        self.reanchor_root()

        result = self.read(APRIL_START, APRIL_END)
        self.assertEqual(result["day_summary"]["verified_days"], 0)
        self.assertEqual(result["day_summary"]["stale_review_days"], 30)
        self.assertEqual(result["verified_ranges"], [])
        self.assertEqual(self.gap_kinds(result),
                         [("2026-04-01", "2026-04-30", GAP_STALE_REVIEW)])
        self.assertIn("root checkpoint changed", result["gaps"][0]["reason"])
        entry, = result["coverage_entries"]
        self.assertFalse(entry["verified"])
        self.assertTrue(entry["stale_review"])
        self.assertIn("root checkpoint changed", entry["reason"])
        row, = result["reviewed_periods"]
        self.assertEqual(row["stored_status"], RECONCILIATION_RECONCILED)
        self.assertEqual(row["effective_status"], "stale")
        self.assertIn("root checkpoint changed", row["stale_reason"])
        self.assertFalse(row["lineage_counts_today"])

        self.assertEqual(self.stored_facts(), before)

    def test_a_re_accepted_predecessor_stops_only_the_period_behind_it(self):
        self.confirm_period(APRIL_START, APRIL_END)
        may = self.confirm_period(MAY_START, MAY_END)
        june = self.confirm_period(JUNE_START, JUNE_END)
        self.reconfirm(may, MAY_START, MAY_END)

        result = self.read(APRIL_START, JUNE_END)
        self.assertEqual(result["day_summary"]["verified_forward_days"], 61)
        self.assertEqual(result["claims"]["latest_verified_forward_date"],
                         "2026-05-31")
        self.assertEqual(self.gap_kinds(result),
                         [("2026-06-01", "2026-06-30", GAP_STALE_REVIEW)])
        states = {row["reconciliation_id"]: row["lineage_counts_today"]
                  for row in result["reviewed_periods"]}
        self.assertEqual(states[june.pk], False)
        june_row = [row for row in result["reviewed_periods"]
                    if row["reconciliation_id"] == june.pk][0]
        self.assertIn("immediate predecessor", june_row["stale_reason"])
        self.assertEqual(sum(1 for value in states.values() if value), 2)
        for period in (may, june):
            period.refresh_from_db()
            self.assertEqual(period.status, RECONCILIATION_RECONCILED)

    def test_a_period_moved_to_needs_recheck_is_not_verified_coverage(self):
        period = self.confirm_period(APRIL_START, APRIL_END)
        self.move_to_recheck(period)
        result = self.read(APRIL_START, APRIL_END)
        row, = result["reviewed_periods"]
        self.assertEqual(row["stored_status"], RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(row["effective_status"], "needs_recheck")
        self.assertFalse(row["lineage_counts_today"])
        self.assertEqual(result["day_summary"]["stale_review_days"], 30)
        self.assertEqual(self.gap_kinds(result),
                         [("2026-04-01", "2026-04-30", GAP_STALE_REVIEW)])
        period.refresh_from_db()
        self.assertEqual(period.status, RECONCILIATION_NEEDS_RECHECK)


# ---------------------------------------------------------------------------
# Missing, empty, malformed and unresolvable lineage is unknown
# ---------------------------------------------------------------------------

class MissingLineageTests(CoverageReadModelTestBase):
    def test_a_review_with_no_saved_lineage_is_unknown_not_current(self):
        self.craft_period(APRIL_START, APRIL_END, lineage="empty")
        result = self.read(APRIL_START, APRIL_END)

        self.assertEqual(result["coverage_entries"], [])
        self.assertEqual(result["verified_ranges"], [])
        self.assertEqual(result["day_summary"]["verified_days"], 0)
        self.assertEqual(result["day_summary"]["unknown_lineage_days"], 30)
        self.assertEqual(self.gap_kinds(result),
                         [("2026-04-01", "2026-04-30", GAP_UNKNOWN_LINEAGE)])
        row, = result["reviewed_periods"]
        # The period's own lineage re-resolves today; that still names no date.
        self.assertEqual(row["effective_status"], "current")
        self.assertTrue(row["lineage_counts_today"])
        self.assertEqual(len(row["unknown_ranges"]), 1)
        self.assertEqual(row["unknown_ranges"][0]["days"], 30)
        self.assertIn("preserves no saved evidence lineage",
                      row["unknown_ranges"][0]["reason"])
        self.assertIn("never silently current", result["gaps"][0]["reason"])

    def test_malformed_lineage_entries_are_reported_with_their_problem(self):
        self.craft_period(APRIL_START, APRIL_END, lineage="malformed")
        result = self.read(APRIL_START, APRIL_END)

        missing_range, bad_kind = result["coverage_entries"]
        self.assertFalse(missing_range["verified"])
        self.assertIsNone(missing_range["range"])
        self.assertIn("no usable date range", missing_range["reason"])
        self.assertFalse(bad_kind["verified"])
        self.assertIn("not one of the accepted coverage kinds", bad_kind["reason"])
        self.assertIn("names no stable", missing_range["reason"])
        self.assertEqual(result["day_summary"]["unknown_lineage_days"], 30)
        self.assertEqual(self.gap_kinds(result),
                         [("2026-04-01", "2026-04-30", GAP_UNKNOWN_LINEAGE)])

    def test_a_saved_lineage_source_that_is_absent_is_unknown(self):
        self.craft_period(APRIL_START, APRIL_END, lineage="absent_source")
        result = self.read(APRIL_START, APRIL_END)

        entry, = result["coverage_entries"]
        self.assertFalse(entry["verified"])
        self.assertIn("is not preserved for account", entry["reason"])
        self.assertEqual(result["day_summary"]["verified_days"], 0)
        self.assertEqual(result["day_summary"]["unknown_lineage_days"], 30)
        self.assertEqual(self.gap_kinds(result),
                         [("2026-04-01", "2026-04-30", GAP_UNKNOWN_LINEAGE)])

    def test_a_checkpoint_with_no_accepted_review_is_unknown(self):
        self.craft_period(date(2026, 2, 1), date(2026, 2, 28), lineage=None)
        result = self.read(date(2026, 2, 1), date(2026, 2, 28))

        row, = result["reviewed_periods"]
        self.assertIsNone(row["latest_review"])
        self.assertEqual(row["accepted_review_count"], 0)
        self.assertFalse(row["lineage_counts_today"])
        self.assertEqual(row["effective_status"], "stale")
        self.assertIn("no accepted review snapshot", row["stale_reason"])
        self.assertEqual(len(row["unknown_ranges"]), 1)
        self.assertEqual(self.gap_kinds(result),
                         [("2026-02-01", "2026-02-28", GAP_UNKNOWN_LINEAGE)])
        self.assertEqual(result["day_summary"]["unknown_lineage_days"], 28)


# ---------------------------------------------------------------------------
# A lock is read-only, and a stale lock is still not coverage
# ---------------------------------------------------------------------------

class LockedStatusTests(CoverageReadModelTestBase):
    def test_a_locked_period_with_intact_lineage_stays_current_read_only(self):
        period = self.confirm_period(APRIL_START, APRIL_END)
        self.lock(period)
        result = self.read(APRIL_START, APRIL_END)

        row, = result["reviewed_periods"]
        self.assertEqual(row["stored_status"], RECONCILIATION_LOCKED)
        self.assertEqual(row["stored_status_label"],
                         "Formally locked (corrections blocked pending review)")
        self.assertTrue(row["is_locked"])
        self.assertIsNotNone(row["locked_at"])
        self.assertEqual(row["effective_status"], "locked")
        self.assertEqual(row["stale_reason"], "")
        self.assertTrue(row["lineage_counts_today"])
        self.assertEqual(row["coverage_class"], COVERAGE_FORWARD)
        self.assertEqual(result["day_summary"]["verified_forward_days"], 30)
        self.assertEqual(result["gaps"], [])
        self.assertTrue(result["claims"]["requested_range_fully_covered"])
        entry, = result["coverage_entries"]
        self.assertTrue(entry["verified"])
        self.assertEqual(entry["coverage_class"], COVERAGE_FORWARD)
        period.refresh_from_db()
        self.assertEqual(period.status, RECONCILIATION_LOCKED)

    def test_a_locked_period_with_stale_lineage_is_not_verified_coverage(self):
        period = self.lock(self.confirm_period(APRIL_START, APRIL_END))
        locked_at = period.locked_at
        self.reanchor_root()

        result = self.read(APRIL_START, APRIL_END)
        row, = result["reviewed_periods"]
        self.assertEqual(row["stored_status"], RECONCILIATION_LOCKED)
        self.assertTrue(row["is_locked"])
        self.assertEqual(row["effective_status"], "locked")
        self.assertIn("root checkpoint changed", row["stale_reason"])
        self.assertFalse(row["lineage_counts_today"])
        self.assertEqual(result["day_summary"]["verified_days"], 0)
        self.assertEqual(result["day_summary"]["stale_review_days"], 30)
        self.assertEqual(self.gap_kinds(result),
                         [("2026-04-01", "2026-04-30", GAP_STALE_REVIEW)])
        entry, = result["coverage_entries"]
        self.assertIn("formally locked", entry["reason"])
        self.assertIn("never an unlock", entry["reason"])
        period.refresh_from_db()
        self.assertEqual(period.status, RECONCILIATION_LOCKED)
        self.assertEqual(period.locked_at, locked_at)


# ---------------------------------------------------------------------------
# Coverage is account-scoped
# ---------------------------------------------------------------------------

class AccountIsolationTests(CoverageReadModelTestBase):
    def test_one_account_never_names_another_account_s_periods_or_sources(self):
        bank_period = self.confirm_period(APRIL_START, APRIL_END)
        card_period = self.craft_period(APRIL_START, APRIL_END, account=self.card,
                                        lineage="other_account")

        card_result = self.read(APRIL_START, APRIL_END, account=self.card)
        self.assertEqual([row["reconciliation_id"]
                          for row in card_result["reviewed_periods"]],
                         [card_period.pk])
        self.assertEqual(card_result["checkpoint_status"], CHECKPOINT_ABSENT)
        self.assertIn("no opening checkpoint lineage",
                      card_result["checkpoint_reason"])
        entry, = card_result["coverage_entries"]
        self.assertEqual(entry["source"]["evidence_id"], str(self.pdf.evidence_id))
        self.assertFalse(entry["verified"])
        self.assertIn(f"not preserved for account {self.card.pk}", entry["reason"])
        self.assertEqual(card_result["day_summary"]["verified_days"], 0)
        self.assertEqual(card_result["day_summary"]["unknown_lineage_days"], 30)

        bank_result = self.read(APRIL_START, APRIL_END)
        self.assertEqual([row["reconciliation_id"]
                          for row in bank_result["reviewed_periods"]],
                         [bank_period.pk])
        self.assertEqual(bank_result["day_summary"]["verified_forward_days"], 30)
        self.assertEqual(bank_result["day_summary"]["unknown_lineage_days"], 0)
        self.assertTrue(bank_result["claims"]["requested_range_fully_covered"])


# ---------------------------------------------------------------------------
# The read model writes nothing
# ---------------------------------------------------------------------------

class NoWritesTests(CoverageReadModelTestBase):
    def test_the_coverage_read_model_writes_nothing(self):
        self.confirm_period(date(2026, 3, 1), ANCHOR, historical_opening=100000)
        self.confirm_period(APRIL_START, APRIL_END)
        self.confirm_period(MAY_START, MAY_END)
        self.craft_period(JUNE_START, JUNE_END, lineage="malformed")
        self.lock(StatementReconciliation.objects.get(
            period_start=APRIL_START, period_end=APRIL_END))
        before_periods, before_reviews, before_evidence = self.stored_facts()
        before_counts = self.book_counts()

        for _ in range(3):
            full = self.read(date(2026, 1, 1), date(2026, 12, 31))
            self.read(APRIL_START, MAY_END, account=self.card)
            self.read(date(2026, 3, 1), ANCHOR)
        # 31 reconstructed days (1 Mar - 31 Mar) plus 61 forward days
        # (1 Apr - 31 May, the locked April period still counting read-only).
        self.assertEqual(full["day_summary"]["verified_days"], 92)
        self.assertEqual(full["day_summary"]["reconstructed_days"], 31)
        self.assertEqual(full["day_summary"]["verified_forward_days"], 61)

        after_periods, after_reviews, after_evidence = self.stored_facts()
        self.assertEqual(after_periods, before_periods)
        self.assertEqual(after_reviews, before_reviews)
        self.assertEqual(after_evidence, before_evidence)
        self.assertEqual(self.book_counts(), before_counts)
        self.assertEqual(StatementReconciliationReview.objects.count(), 4)
        self.assertEqual(PeriodImpact.objects.count(),
                         before_counts["impacts"])
        for period in StatementReconciliation.objects.order_by("pk"):
            self.assertIn(period.status,
                          (RECONCILIATION_RECONCILED, RECONCILIATION_LOCKED))


class RequestValidationTests(CoverageReadModelTestBase):
    def test_datetime_bounds_and_fractional_account_ids_are_refused(self):
        with self.assertRaises(StatementCoverageInputError):
            account_statement_coverage(self.bank.pk, range_start=datetime(2026, 4, 1),
                                       range_end=APRIL_END)
        with self.assertRaises(StatementCoverageInputError):
            account_statement_coverage(float(self.bank.pk), range_start=APRIL_START,
                                       range_end=APRIL_END)

    def test_a_reversed_or_malformed_range_is_refused(self):
        before = self.book_counts()
        with self.assertRaises(StatementCoverageInputError) as caught:
            self.read(APRIL_END, APRIL_START)
        self.assertIn("falls before range_start", str(caught.exception))
        with self.assertRaises(StatementCoverageInputError):
            account_statement_coverage(self.bank.pk, range_start="2026-04-01",
                                       range_end=APRIL_END)
        with self.assertRaises(StatementCoverageInputError):
            account_statement_coverage(True, range_start=APRIL_START,
                                       range_end=APRIL_END)
        with self.assertRaises(StatementCoverageInputError):
            account_statement_coverage("not-an-id", range_start=APRIL_START,
                                       range_end=APRIL_END)
        self.assertEqual(self.book_counts(), before)

    def test_an_unknown_account_is_refused_instead_of_invented(self):
        before = self.book_counts()
        with self.assertRaises(StatementCoverageAccountMissing) as caught:
            self.read(APRIL_START, APRIL_END, account=999999)
        self.assertIn("no tracked account with id 999999", str(caught.exception))
        self.assertEqual(self.book_counts(), before)
