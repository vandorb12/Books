"""M6-005 (checkpoints 2b-2c): tests for the first forward confirmation and recheck.

Covered through the real services: a confirmable preview becomes exactly one
immutable ``StatementReconciliationReview`` beside its reconciled
``StatementReconciliation`` checkpoint, recording the exact previewed snapshot
at the digest the owner reviewed, the protected statement file, and what each
cited coverage range actually resolved to — while the ledger, movements, and
imports stay untouched. An exact retry replays the recorded review; a changed
payload under the same request id is refused; a fresh request over an already
reconciled overlapping range is refused; a preview that moved, carries a
blocker, or no longer honors the anchor day is refused as stale or blocked. The
protected bytes are always re-verified: a tampered or missing statement file
blocks even a perfectly digested request, and evidence preserved for another
account is never usable. Coverage resolves only to same-account protected
evidence or registered same-account imports whose preserved file matches,
carries no file errors, and has in-range rows free of parse errors. Accepted
reviews are immutable and undeletable.

Checkpoint 2c adds the recheck: ``recheck_of`` reconfirms the exact Needs Recheck
checkpoint a correction moved, appending that same checkpoint's next revision
with the prior review revision and overlapping ``PeriodImpact`` rows bound into
the digest, while every other stale, locked or reconciled overlap, another
account, another period and a missing row stay refused. Without ``recheck_of``
the digest and request fingerprint are unchanged, so an approval recorded before
rechecks existed still replays.

The M6-005 root-recheck slice adds the second reconciled case: a stored
first-forward review whose verified root checkpoint has since been replaced at the
same closing date. The current root must still close the day exactly before that
checkpoint, the stored review must name a different verified root, and both root
identities are bound into the recheck digest; the unchanged root, a moved anchor, a
narrower period and a locked range stay refused, a further replacement makes the
reviewed preview stale, and each accepted recheck retains the earlier immutable
review snapshot and posts nothing. The earlier-root bridge extends that case only
when the stored review had no prior review of its own, its old root closed the day
exactly before the checkpoint, the current root moved earlier, and a reviewed bridge
now ends the day exactly before it; the old root, the current root and the current
bridge identity are then bound into the digest, and a missing or stale bridge, a root
that did not move earlier or a misbounded stored root stay refused.

The review-reason slice closes the audit gap the owner review of the review-history
checkpoint found: the typed confirmation reason is now stored inside each accepted
revision, so a recheck records its own words without losing an earlier revision's.
A review accepted before the nullable column existed keeps NULL — unknown, and never
inferred from the checkpoint note, a retained prior-review note or a hash. The stored
reason is guarded as immutably as every other review fact, an exact replay returns the
recorded reason untouched, and the snapshot digest and request fingerprint keep the
exact shape they had before the column existed: the reason was already hashed into the
fingerprint, and it enters no digest. Migration 0058 is one nullable column with no
backfill, and a row written without the column reads back as unknown.

Synthetic accounts, synthetic PDFs and CSVs, and the isolated test database and
``DATA_DIR`` document storage only. Nothing here posts, corrects, or exports; the
root-recheck cases replace the verified root through the accepted reviewed M4
reanchor command so the replacement is the real auditable one.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from datetime import date
from unittest import mock

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connections, transaction
from django.db.models import ProtectedError
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.utils import timezone

from core import ledger
from core import ledger_cutover
from core import statement_imports
from core import statement_reconciliation_evidence as evidence_svc
from core import statement_reconciliation_confirmation
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    MOVEMENT_SOURCE_ORIGINAL,
    OWNERSHIP_BUSINESS,
    RECONCILIATION_LOCKED,
    RECONCILIATION_NEEDS_RECHECK,
    RECONCILIATION_RECONCILED,
    EvidenceLink,
    FinancialAccount,
    PeriodImpact,
    StatementImport,
    StatementImportProfile,
    StatementImportRow,
    StatementMovement,
    StatementMovementSource,
    StatementReconciliation,
    StatementReconciliationReview,
    StatementReviewImmutableError,
)
from core.statement_reconciliation import (
    StatementReconciliationPeriodError,
    StatementReconciliationRecheckTargetError,
    preview_statement_reconciliation,
)
from core.statement_reconciliation_confirmation import (
    COVERAGE_KIND_IMPORT,
    ConfirmationBlockedError,
    ConfirmationConflictError,
    ConfirmationCoverageError,
    ConfirmationEvidenceError,
    ConfirmationInputError,
    ConfirmationStaleError,
    confirm_statement_reconciliation,
)
from .tests_m6_statement_match import MAPPING
from .tests_m6_statement_reconciliation import ANCHOR, END, START, PreviewTestBase

SAMPLE_PDF = b"%PDF-1.7 synthetic M6-005 April 2026 statement\n%%EOF\n"
REVIEWER = "synthetic owner"
REASON = "Owner confirmed the April 2026 statement against the protected PDF."
REASON_B = ("Rechecked April 2026 after the synthetic correction: the protected "
            "statement still matches every recorded movement.")
EVIDENCE_KIND = evidence_svc.EVIDENCE_KIND


def _protected_dirs() -> list:
    return [os.path.join(str(settings.DATA_DIR), name)
            for name in (evidence_svc.STORAGE_DIR_NAME,
                         statement_imports.STORAGE_DIR_NAME)]


def _stored_files() -> set:
    """Every stored document name under the two protected directories."""
    found: set = set()
    for location in _protected_dirs():
        if not os.path.isdir(location):
            continue
        for _, _, names in os.walk(location):
            found.update(names)
    return found


class ConfirmTestBase(PreviewTestBase):
    """One verified anchor (100000 cents on 2026-03-31) and one protected PDF.

    April 2026 is the exact first forward period; the zero-activity month is
    the confirmable baseline, so every refusal under test is the refusal this
    slice is responsible for, not an artifact of a busy period.
    """

    def setUp(self):
        super().setUp()
        self.evidence = evidence_svc.capture_statement_evidence(
            self.bank.pk, SAMPLE_PDF, "April 2026 statement.pdf", "owner")
        self._files_before = _stored_files()

    def tearDown(self):
        # Remove only the documents this test created.
        for location in _protected_dirs():
            for name in _stored_files() - self._files_before:
                path = os.path.join(location, name)
                if os.path.isfile(path):
                    os.remove(path)

    # --- fixtures ---------------------------------------------------------------
    def coverage(self, evidence=None, *, start=START, end=END):
        identity = evidence_svc.evidence_identity(evidence or self.evidence)
        return {"start": start, "end": end, "evidence": identity}

    def reviewed_preview(self, *, account=None, start=START, end=END,
                         close=100000, ranges=None):
        return preview_statement_reconciliation(
            (account or self.bank).pk, period_start=start, period_end=end,
            statement_balance_cents=close,
            statement_evidence=evidence_svc.evidence_identity(self.evidence),
            coverage_ranges=([self.coverage(end=end)] if ranges is None
                              else list(ranges)))

    def confirm(self, preview, **overrides):
        """Confirm exactly what ``preview`` reviewed, unless overridden."""
        facts = {
            "period_start": preview.period_start,
            "period_end": preview.period_end,
            "statement_balance_cents": preview.statement_balance_cents,
            "evidence_ref": self.evidence.evidence_id,
            "coverage_ranges": [{"start": rng.start, "end": rng.end,
                                 "evidence": dict(rng.evidence)}
                                for rng in preview.coverage_ranges],
            "reviewer": REVIEWER, "reason": REASON,
            "expected_digest": preview.snapshot_digest,
        }
        facts.update(overrides)
        return confirm_statement_reconciliation(preview.account_id, **facts)

    def real_import(self, account, content: bytes, filename="april.csv"):
        """Register one import through the real preview/confirm path, so its
        preserved file really exists in protected storage."""
        _parse_preview, token = statement_imports.preview_import(
            account.pk, MAPPING, content, filename, "owner")
        return statement_imports.confirm_import(
            account.pk, MAPPING, content, filename, "owner", token)

    def movement_from_row(self, row):
        movement = StatementMovement.objects.create(
            account=row.statement_import.profile.account,
            original_row=row, statement_date=row.statement_date,
            amount_cents=row.amount_cents, currency=row.currency,
            description=row.description, actor="owner")
        StatementMovementSource.objects.create(
            movement=movement, source_row=row, kind=MOVEMENT_SOURCE_ORIGINAL,
            actor="owner", reason="synthetic original occurrence")
        return movement

    def checkpoint_rows(self):
        return list(StatementReconciliation.objects.order_by("id"))


class ConfirmationHappyPathTests(ConfirmTestBase):
    def test_confirmation_appends_one_review_and_reconciles_the_period(self):
        preview = self.reviewed_preview()
        self.assertTrue(preview.ready, preview.blockers)

        review = self.confirm(preview)

        self.assertIsInstance(review, StatementReconciliationReview)
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)
        checkpoints = self.checkpoint_rows()
        self.assertEqual(len(checkpoints), 1)
        checkpoint = checkpoints[0]
        self.assertEqual(checkpoint.account_id, self.bank.pk)
        self.assertEqual((checkpoint.period_start, checkpoint.period_end),
                         (START, END))
        self.assertEqual(checkpoint.status, RECONCILIATION_RECONCILED)
        self.assertEqual(checkpoint.reviewed_by, REVIEWER)
        self.assertEqual(checkpoint.note, REASON)
        self.assertIsNotNone(checkpoint.reviewed_at)

        # The review is bound to that checkpoint and to the protected file.
        self.assertEqual(review.reconciliation_id, checkpoint.pk)
        self.assertEqual(review.evidence_id, self.evidence.pk)
        self.assertEqual(review.revision, 1)
        self.assertEqual(review.reviewer, REVIEWER)
        uuid.UUID(str(review.review_id))
        uuid.UUID(str(review.request_id))
        self.assertEqual(
            list(checkpoint.reconciliation_reviews.all()), [review])

    def test_review_snapshot_is_the_previewed_facts_at_the_reviewed_digest(self):
        preview = self.reviewed_preview()
        review = self.confirm(preview)

        self.assertEqual(review.preview_digest, preview.snapshot_digest)
        # The stored snapshot re-hashes, canonically, to the stored digest.
        recomputed = hashlib.sha256(
            json.dumps(review.snapshot, sort_keys=True,
                       separators=(",", ":")).encode("utf-8")).hexdigest()
        self.assertEqual(recomputed, review.preview_digest)
        self.assertEqual(len(review.request_fingerprint), 64)

        snapshot = review.snapshot
        self.assertEqual(snapshot["account"]["id"], self.bank.pk)
        self.assertEqual(snapshot["period"],
                         {"start": START.isoformat(), "end": END.isoformat()})
        self.assertEqual(snapshot["checkpoint"]["closing_date"],
                         "2026-03-31")
        self.assertEqual(snapshot["checkpoint"]["closing_balance_cents"], 100000)
        self.assertEqual(snapshot["statement"]["balance_cents"], 100000)
        self.assertEqual(snapshot["statement"]["evidence"]["ref"],
                         str(self.evidence.evidence_id))
        self.assertEqual(snapshot["statement"]["evidence"]["kind"],
                         EVIDENCE_KIND)
        self.assertEqual(snapshot["coverage_ranges"][0]["counts_as_coverage"],
                         True)
        self.assertEqual(snapshot["movements"], [])
        self.assertEqual(snapshot["reviewed_periods"], [])

    def test_confirmation_writes_no_ledger_movement_or_import_rows(self):
        preview = self.reviewed_preview()
        before = self.ledger_counts()
        imports_before = StatementImport.objects.count()
        links_before = EvidenceLink.objects.count()

        self.confirm(preview)

        after = self.ledger_counts()
        expected = dict(before)
        expected["reconciliations"] = before["reconciliations"] + 1
        self.assertEqual(after, expected)
        self.assertEqual(StatementImport.objects.count(), imports_before)
        self.assertEqual(EvidenceLink.objects.count(), links_before)

    def test_evidence_lineage_records_the_protected_source(self):
        preview = self.reviewed_preview()
        review = self.confirm(preview)

        lineage = review.evidence_lineage
        self.assertEqual(len(lineage), 1)
        entry = lineage[0]
        self.assertEqual(entry["kind"], EVIDENCE_KIND)
        self.assertEqual(entry["range"],
                         {"start": START.isoformat(), "end": END.isoformat()})
        self.assertEqual(entry["evidence_id"], str(self.evidence.evidence_id))
        self.assertEqual(entry["original_filename"],
                         self.evidence.original_filename)
        self.assertEqual(entry["file_sha256"], self.evidence.file_sha256)
        self.assertEqual(entry["byte_length"], self.evidence.byte_length)


class ConfirmationReplayTests(ConfirmTestBase):
    def test_exact_retry_replays_the_recorded_review(self):
        preview = self.reviewed_preview()
        request_id = uuid.uuid4()
        first = self.confirm(preview, request_id=request_id)
        counts = (StatementReconciliationReview.objects.count(),
                  StatementReconciliation.objects.count())

        again = self.confirm(preview, request_id=request_id)

        self.assertEqual(again.pk, first.pk)
        self.assertEqual(again.review_id, first.review_id)
        self.assertEqual((StatementReconciliationReview.objects.count(),
                          StatementReconciliation.objects.count()), counts)

    def test_a_fresh_request_over_the_same_period_is_refused(self):
        preview = self.reviewed_preview()
        self.confirm(preview)
        counts = (StatementReconciliationReview.objects.count(),
                  StatementReconciliation.objects.count())

        with self.assertRaises(ConfirmationBlockedError) as caught:
            self.confirm(preview)

        self.assertIn("already reconciled", str(caught.exception))
        self.assertEqual((StatementReconciliationReview.objects.count(),
                          StatementReconciliation.objects.count()), counts)

    def test_a_fresh_request_over_an_overlapping_period_is_refused(self):
        preview = self.reviewed_preview()
        self.confirm(preview)

        half = self.reviewed_preview(
            end=date(2026, 4, 15),
            ranges=[self.coverage(end=date(2026, 4, 15))])
        with self.assertRaises(ConfirmationBlockedError) as caught:
            self.confirm(half)
        self.assertIn("already reconciled", str(caught.exception))
        self.assertEqual(StatementReconciliation.objects.count(), 1)

    def test_changed_payload_under_the_same_request_id_is_refused(self):
        preview = self.reviewed_preview()
        request_id = uuid.uuid4()
        recorded = self.confirm(preview, request_id=request_id)

        with self.assertRaises(ConfirmationConflictError):
            self.confirm(preview, request_id=request_id,
                         reason="A different confirmation word for the same id")

        stored = StatementReconciliationReview.objects.get(pk=recorded.pk)
        self.assertEqual(stored.snapshot, recorded.snapshot)
        self.assertEqual(stored.request_fingerprint,
                         recorded.request_fingerprint)
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)


class ConfirmationStalenessTests(ConfirmTestBase):
    def test_a_preview_that_moved_is_refused(self):
        preview = self.reviewed_preview()
        self.movement(self.bank, 0, on=START)  # changes the reviewed facts

        with self.assertRaises(ConfirmationStaleError):
            self.confirm(preview)

        self.assertEqual(StatementReconciliationReview.objects.count(), 0)
        self.assertEqual(StatementReconciliation.objects.count(), 0)

    def test_a_blocked_preview_is_refused_even_at_its_own_digest(self):
        preview = self.reviewed_preview(
            ranges=[self.coverage(end=date(2026, 4, 20))])
        self.assertFalse(preview.ready)

        with self.assertRaises(ConfirmationBlockedError) as caught:
            self.confirm(preview)

        self.assertIn("coverage_gap", str(caught.exception))
        self.assertEqual(StatementReconciliation.objects.count(), 0)

    def test_a_period_that_no_longer_honors_the_anchor_day_is_refused(self):
        preview = self.reviewed_preview()
        with self.assertRaises(ConfirmationStaleError):
            self.confirm(preview, period_start=date(2026, 3, 31))
        self.assertEqual(StatementReconciliation.objects.count(), 0)


class ConfirmationEvidenceTests(ConfirmTestBase):
    def test_evidence_preserved_for_another_account_is_refused(self):
        card_evidence = evidence_svc.capture_statement_evidence(
            self.card.pk, SAMPLE_PDF, "Card April 2026.pdf", "owner")
        preview = self.reviewed_preview()

        with self.assertRaises(ConfirmationEvidenceError) as caught:
            self.confirm(preview, evidence_ref=card_evidence.evidence_id)

        self.assertIn("not account", str(caught.exception))
        self.assertEqual(StatementReconciliationReview.objects.count(), 0)

    def test_unknown_evidence_is_refused(self):
        preview = self.reviewed_preview()
        with self.assertRaises(ConfirmationEvidenceError):
            self.confirm(preview, evidence_ref=uuid.uuid4())
        self.assertEqual(StatementReconciliation.objects.count(), 0)

    def test_tampered_protected_bytes_block_the_confirmation(self):
        preview = self.reviewed_preview()
        path = os.path.join(str(settings.DATA_DIR),
                            evidence_svc.STORAGE_DIR_NAME,
                            self.evidence.storage_key)
        with open(path, "rb") as handle:
            original = handle.read()
        try:
            with open(path, "wb") as handle:
                handle.write(original + b" tampered")

            with self.assertRaises(ConfirmationEvidenceError) as caught:
                self.confirm(preview)
        finally:
            with open(path, "wb") as handle:
                handle.write(original)

        self.assertIn("no longer match", str(caught.exception))
        self.assertEqual(StatementReconciliationReview.objects.count(), 0)
        self.assertEqual(StatementReconciliation.objects.count(), 0)

    def test_a_missing_protected_file_blocks_the_confirmation(self):
        preview = self.reviewed_preview()
        os.remove(os.path.join(str(settings.DATA_DIR),
                               evidence_svc.STORAGE_DIR_NAME,
                               self.evidence.storage_key))

        with self.assertRaises(ConfirmationEvidenceError):
            self.confirm(preview)
        self.assertEqual(StatementReconciliation.objects.count(), 0)


def import_coverage(statement_import, *, start=START, end=END):
    return {"start": start, "end": end,
            "evidence": {"kind": COVERAGE_KIND_IMPORT,
                         "ref": str(statement_import.request_id)}}


class ConfirmationCoverageTests(ConfirmTestBase):
    def test_coverage_from_a_registered_import_records_its_lineage(self):
        statement_import = self.real_import(
            self.bank, b"date,description,amount\n2026-04-05,synthetic zero,0.00\n")
        self.movement_from_row(StatementImportRow.objects.get(
            statement_import=statement_import))
        preview = self.reviewed_preview(
            ranges=[import_coverage(statement_import)])
        self.assertTrue(preview.ready, preview.blockers)

        review = self.confirm(preview)

        entry = review.evidence_lineage[0]
        self.assertEqual(entry["kind"], COVERAGE_KIND_IMPORT)
        self.assertEqual(entry["statement_import_request_id"],
                         str(statement_import.request_id))
        self.assertEqual(entry["original_filename"], "april.csv")
        self.assertEqual(entry["file_sha256"], statement_import.file_sha256)
        self.assertEqual(entry["row_count"], 1)
        self.assertEqual(entry["range"],
                         {"start": START.isoformat(), "end": END.isoformat()})

    def test_coverage_citing_an_unregistered_import_is_refused(self):
        preview = self.reviewed_preview(ranges=[{
            "start": START, "end": END,
            "evidence": {"kind": COVERAGE_KIND_IMPORT,
                         "ref": str(uuid.uuid4())}}])
        with self.assertRaises(ConfirmationCoverageError) as caught:
            self.confirm(preview)
        self.assertIn("never registered", str(caught.exception))

    def test_coverage_citing_an_import_with_no_preserved_file_is_refused(self):
        # A row that exists but whose protected file is gone is not coverage:
        # the review must be able to re-read the source it claims.
        profile, _ = StatementImportProfile.objects.get_or_create(
            account=self.bank, mapping_hash="0" * 64,
            defaults={"mapping": MAPPING})
        statement_import = StatementImport.objects.create(
            request_id=uuid.uuid4(), profile=profile,
            storage_key=f"missing-{uuid.uuid4().hex}.csv",
            original_filename="gone.csv",
            file_sha256=hashlib.sha256(b"gone").hexdigest(), byte_length=4,
            header=["date", "description", "amount"], actor="owner")
        preview = self.reviewed_preview(
            ranges=[import_coverage(statement_import)])

        with self.assertRaises(ConfirmationCoverageError) as caught:
            self.confirm(preview)
        self.assertIn("cannot be opened", str(caught.exception))

    def test_coverage_citing_an_import_of_another_account_is_refused(self):
        statement_import = self.real_import(
            self.card, b"date,description,amount\n2026-04-05,card row,0.00\n")
        preview = self.reviewed_preview(
            ranges=[import_coverage(statement_import)])
        with self.assertRaises(ConfirmationCoverageError) as caught:
            self.confirm(preview)
        self.assertIn("another account", str(caught.exception))

    def test_coverage_over_rows_with_parse_errors_is_refused(self):
        statement_import = self.real_import(
            self.bank,
            b"date,description,amount\n2026-04-05,unreadable amount,12.3456\n")
        preview = self.reviewed_preview(
            ranges=[import_coverage(statement_import)])

        with self.assertRaises(ConfirmationCoverageError) as caught:
            self.confirm(preview)
        self.assertIn("parse errors", str(caught.exception))
        self.assertEqual(StatementReconciliationReview.objects.count(), 0)

    def test_coverage_over_an_import_with_no_rows_in_range_is_refused(self):
        statement_import = self.real_import(
            self.bank, b"date,description,amount\n2026-03-20,march row,1.00\n")
        preview = self.reviewed_preview(
            ranges=[import_coverage(statement_import)])

        with self.assertRaises(ConfirmationCoverageError) as caught:
            self.confirm(preview)
        self.assertIn("no data rows over", str(caught.exception))

    def test_coverage_over_an_import_with_an_unparseable_row_date_is_refused(self):
        # One known valid in-range row plus one row whose date the parser could
        # not read. The valid row's membership in the cited range is known; the
        # null-date row's is not, so the range's coverage cannot be established
        # and the import is refused even though a covered row exists beside it.
        statement_import = self.real_import(
            self.bank,
            b"date,description,amount\n2026-04-05,known zero,0.00\n"
            b"invalid-date,unknown transaction,15.00\n")
        self.movement_from_row(StatementImportRow.objects.get(
            statement_import=statement_import, ordinal=1))
        preview = self.reviewed_preview(
            ranges=[import_coverage(statement_import)])

        with self.assertRaises(ConfirmationCoverageError) as caught:
            self.confirm(preview)
        self.assertIn("no parseable statement date", str(caught.exception))
        self.assertEqual(StatementReconciliationReview.objects.count(), 0)
        self.assertEqual(StatementReconciliation.objects.count(), 0)

    def test_coverage_over_an_import_with_file_errors_is_refused(self):
        statement_import = self.real_import(
            self.bank, b"dia,desc,amnt\n2026-04-05,mislabelled,1.00\n")
        self.assertTrue(statement_import.file_errors)
        preview = self.reviewed_preview(
            ranges=[import_coverage(statement_import)])

        with self.assertRaises(ConfirmationCoverageError) as caught:
            self.confirm(preview)
        self.assertIn("file-level parse errors", str(caught.exception))

    def test_coverage_citing_unknown_statement_evidence_is_refused(self):
        preview = self.reviewed_preview(ranges=[{
            "start": START, "end": END,
            "evidence": {"kind": EVIDENCE_KIND, "ref": str(uuid.uuid4())}}])
        with self.assertRaises(ConfirmationCoverageError) as caught:
            self.confirm(preview)
        self.assertIn("not preserved statement evidence", str(caught.exception))


class ConfirmationUpstreamStateTests(ConfirmTestBase):
    def test_a_locked_overlap_blocks_the_confirmation(self):
        StatementReconciliation.objects.create(
            account=self.bank, period_start=date(2026, 4, 10),
            period_end=date(2026, 4, 20), status=RECONCILIATION_LOCKED)
        preview = self.reviewed_preview()

        with self.assertRaises(ConfirmationBlockedError) as caught:
            self.confirm(preview)
        self.assertIn("upstream_locked", str(caught.exception))
        self.assertEqual(StatementReconciliationReview.objects.count(), 0)

    def test_a_needs_recheck_overlap_blocks_the_confirmation(self):
        StatementReconciliation.objects.create(
            account=self.bank, period_start=START, period_end=END,
            status=RECONCILIATION_NEEDS_RECHECK)
        preview = self.reviewed_preview()

        with self.assertRaises(ConfirmationBlockedError) as caught:
            self.confirm(preview)
        self.assertIn("upstream_stale_review", str(caught.exception))
        self.assertEqual(StatementReconciliationReview.objects.count(), 0)


class RecheckConfirmationTests(ConfirmTestBase):
    """Checkpoint 2c: rechecking the exact checkpoint a correction moved.

    Each case starts from a real first forward confirmation, then moves the
    checkpoint the way a reviewed ledger correction does (retained prior review,
    Needs Recheck status, one overlapping ``PeriodImpact``), and asks the
    confirmation to reconfirm it.
    """

    def move_to_needs_recheck(self, checkpoint, *, event_key="synthetic-correction",
                              revision=1):
        """Mimic ``core.ledger_corrections``: retain the prior review, move the
        checkpoint to Needs Recheck, record the overlapping period impact."""
        checkpoint.prior_review = {
            "reviewer": checkpoint.reviewed_by,
            "reviewed_at": checkpoint.reviewed_at.isoformat(),
            "note": checkpoint.note,
        }
        checkpoint.status = RECONCILIATION_NEEDS_RECHECK
        checkpoint.save(update_fields=["prior_review", "status", "updated_at"])
        PeriodImpact.objects.create(
            event_key=event_key, revision=revision,
            strategy="reversal_and_replacement", actor="synthetic owner",
            reason="synthetic correction overlapping April 2026",
            account_codes=[f"FA-{self.bank.pk}", "5000"],
            date_from=date(2026, 4, 12), date_to=date(2026, 4, 14))
        return checkpoint

    def corrected_checkpoint(self):
        """First forward confirmation, then a correction moved it to Needs Recheck."""
        review = self.confirm(self.reviewed_preview())
        return self.move_to_needs_recheck(review.reconciliation)

    def recheck_preview(self, checkpoint, **overrides):
        facts = {"period_start": START, "period_end": END,
                 "statement_balance_cents": 100000,
                 "statement_evidence": evidence_svc.evidence_identity(self.evidence),
                 "coverage_ranges": [self.coverage()]}
        facts.update(overrides)
        return preview_statement_reconciliation(
            self.bank.pk, recheck_of=checkpoint.pk, **facts)

    # --- the authorized recheck -------------------------------------------------
    def test_a_recheck_appends_the_next_revision_of_the_same_checkpoint(self):
        checkpoint = self.corrected_checkpoint()
        first = StatementReconciliationReview.objects.get(reconciliation=checkpoint)
        self.assertEqual(first.revision, 1)

        preview = self.recheck_preview(checkpoint)
        self.assertTrue(preview.ready, preview.blockers)
        self.assertEqual(preview.recheck["reconciliation_id"], checkpoint.pk)
        self.assertEqual(preview.recheck["prior_review_revision"], 1)
        self.assertEqual(
            [(row["event_key"], row["revision"]) for row in
             preview.recheck["period_impacts"]],
            [("synthetic-correction", 1)])

        before = self.ledger_counts()
        review = self.confirm(preview, recheck_of=checkpoint.pk)
        after = self.ledger_counts()

        # Append-only: the checkpoint keeps two immutable revisions, and the same
        # checkpoint row is reconciled again instead of a second one being minted.
        self.assertEqual(review.revision, 2)
        self.assertEqual(review.reconciliation_id, checkpoint.pk)
        stored = StatementReconciliationReview.objects.filter(
            reconciliation=checkpoint).order_by("revision")
        self.assertEqual([row.revision for row in stored], [1, 2])
        self.assertEqual(stored[0].snapshot, first.snapshot)
        self.assertEqual(stored[0].preview_digest, first.preview_digest)
        self.assertEqual(self.checkpoint_rows(), [checkpoint])
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.status, RECONCILIATION_RECONCILED)
        self.assertEqual(checkpoint.reviewed_by, REVIEWER)
        self.assertEqual(checkpoint.note, REASON)
        self.assertIsNotNone(checkpoint.reviewed_at)
        # The retained prior review and the impact it rechecks stay intact.
        self.assertEqual(checkpoint.prior_review["reviewer"], REVIEWER)
        self.assertEqual(checkpoint.prior_review["note"], REASON)
        self.assertEqual(after["period"], before["period"])
        # The recheck review is bound to what the recheck preview hashed.
        self.assertEqual(review.snapshot["recheck"]["prior_review_revision"], 1)
        self.assertEqual(review.preview_digest, preview.snapshot_digest)
        # Nothing about the recheck posts, moves money, or mints a checkpoint.
        self.assertEqual(after, before)

    def test_a_recheck_digest_binds_facts_a_first_forward_preview_never_has(self):
        """A first forward preview and review carry no recheck facts at all."""
        plain = self.reviewed_preview()
        self.assertIsNone(plain.recheck)
        review = self.confirm(plain)
        self.assertEqual(review.preview_digest, plain.snapshot_digest)
        self.assertNotIn("recheck", review.snapshot)

        checkpoint = self.move_to_needs_recheck(review.reconciliation)
        recheck = self.recheck_preview(checkpoint)
        self.assertNotEqual(recheck.snapshot_digest, plain.snapshot_digest)

    # --- recheck mode is required, and authorizes only its exact target ---------
    def test_the_same_period_still_blocks_without_the_recheck_mode(self):
        checkpoint = self.corrected_checkpoint()
        preview = self.reviewed_preview()
        self.assertFalse(preview.ready)

        with self.assertRaises(ConfirmationBlockedError) as caught:
            self.confirm(preview)
        self.assertIn("upstream_stale_review", str(caught.exception))
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.status, RECONCILIATION_NEEDS_RECHECK)

    def test_a_second_needs_recheck_overlap_is_not_authorized_by_a_recheck(self):
        checkpoint = self.corrected_checkpoint()
        StatementReconciliation.objects.create(
            account=self.bank, period_start=date(2026, 4, 10),
            period_end=date(2026, 4, 20), status=RECONCILIATION_NEEDS_RECHECK)
        preview = self.recheck_preview(checkpoint)

        self.assertFalse(preview.ready)
        with self.assertRaises(ConfirmationBlockedError) as caught:
            self.confirm(preview, recheck_of=checkpoint.pk)
        self.assertIn("upstream_stale_review", str(caught.exception))
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)

    def test_a_recheck_never_reopens_a_formally_locked_checkpoint(self):
        """A locked range is refused by the preview and by the confirmation."""
        locked = StatementReconciliation.objects.create(
            account=self.bank, period_start=START, period_end=END,
            status=RECONCILIATION_LOCKED)
        with self.assertRaises(StatementReconciliationRecheckTargetError):
            self.recheck_preview(locked)
        with self.assertRaises(ConfirmationBlockedError) as caught:
            self.confirm(self.reviewed_preview(), recheck_of=locked.pk)
        self.assertIn("locked", str(caught.exception))
        self.assertEqual(StatementReconciliationReview.objects.count(), 0)
        locked.refresh_from_db()
        self.assertEqual(locked.status, RECONCILIATION_LOCKED)

    def test_a_recheck_of_an_already_reconciled_checkpoint_is_refused(self):
        """A fresh confirmation of the same facts is never a recheck."""
        reconciled = self.confirm(self.reviewed_preview()).reconciliation

        with self.assertRaises(StatementReconciliationRecheckTargetError):
            self.recheck_preview(reconciled)
        with self.assertRaises(ConfirmationBlockedError) as caught:
            self.confirm(self.reviewed_preview(), recheck_of=reconciled.pk)
        self.assertIn("not Needs Recheck", str(caught.exception))
        reconciled.refresh_from_db()
        self.assertEqual(reconciled.status, RECONCILIATION_RECONCILED)
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)
        self.assertEqual(StatementReconciliation.objects.count(), 1)

    def test_a_recheck_cannot_reach_another_account_period_or_row(self):
        other = StatementReconciliation.objects.create(
            account=self.card, period_start=START, period_end=END,
            status=RECONCILIATION_NEEDS_RECHECK)
        with self.subTest(target="another account"):
            with self.assertRaises(ConfirmationBlockedError) as caught:
                self.confirm(self.reviewed_preview(), recheck_of=other.pk)
            self.assertIn("not a reconciliation of account", str(caught.exception))

        checkpoint = self.corrected_checkpoint()
        with self.subTest(target="a narrower period"):
            with self.assertRaises(ConfirmationBlockedError) as caught:
                self.confirm(self.reviewed_preview(end=date(2026, 4, 20)),
                             recheck_of=checkpoint.pk)
            self.assertIn("not the requested", str(caught.exception))

        with self.subTest(target="a row that does not exist"):
            with self.assertRaises(ConfirmationBlockedError) as caught:
                self.confirm(self.reviewed_preview(), recheck_of=999_999)
            self.assertIn("recheck target 999999", str(caught.exception))

        with self.subTest(target="a malformed id"):
            with self.assertRaises(ConfirmationInputError):
                self.confirm(self.reviewed_preview(), recheck_of="not-an-id")
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)
        self.assertEqual(StatementReconciliation.objects.count(), 2)

    def test_a_stale_recheck_preview_is_refused(self):
        checkpoint = self.corrected_checkpoint()
        preview = self.recheck_preview(checkpoint)
        # A second overlapping impact lands after the owner was shown the preview.
        PeriodImpact.objects.create(
            event_key="synthetic-correction", revision=2,
            strategy="linked_adjustment", actor="synthetic owner",
            reason="a later correction overlapping the same period",
            account_codes=[f"FA-{self.bank.pk}"],
            date_from=date(2026, 4, 20), date_to=date(2026, 4, 21))

        with self.assertRaises(ConfirmationStaleError) as caught:
            self.confirm(preview, recheck_of=checkpoint.pk)
        self.assertIn("no longer hashes", str(caught.exception))
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.status, RECONCILIATION_NEEDS_RECHECK)

    def test_an_exact_recheck_retry_replays_and_a_changed_payload_is_refused(self):
        checkpoint = self.corrected_checkpoint()
        preview = self.recheck_preview(checkpoint)
        request_id = uuid.uuid4()

        review = self.confirm(preview, recheck_of=checkpoint.pk,
                              request_id=request_id)
        replay = self.confirm(preview, recheck_of=checkpoint.pk,
                              request_id=request_id)
        self.assertEqual(replay.pk, review.pk)
        self.assertEqual(StatementReconciliationReview.objects.count(), 2)
        self.assertEqual(self.checkpoint_rows(), [checkpoint])

        with self.assertRaises(ConfirmationConflictError):
            self.confirm(preview, recheck_of=checkpoint.pk, request_id=request_id,
                         reason="a different reason under the same request id")
        self.assertEqual(StatementReconciliationReview.objects.count(), 2)

    def test_an_approval_recorded_before_rechecks_existed_still_replays(self):
        request_id = uuid.uuid4()
        preview = self.reviewed_preview()
        first = self.confirm(preview, request_id=request_id)
        self.assertNotIn("recheck", first.snapshot)

        replay = self.confirm(preview, request_id=request_id)
        self.assertEqual(replay.pk, first.pk)
        self.assertEqual(replay.request_fingerprint, first.request_fingerprint)
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)

        # The same request id cannot be reused as a recheck of that checkpoint.
        self.move_to_needs_recheck(first.reconciliation)
        with self.assertRaises(ConfirmationConflictError):
            self.confirm(self.recheck_preview(first.reconciliation),
                         recheck_of=first.reconciliation_id, request_id=request_id)
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)


class ReplacedRootRecheckTests(ConfirmTestBase):
    """M6-005 root-recheck slice: a stored reconciled first-forward review whose
    verified root checkpoint has since been replaced.

    Each case confirms April 2026 for real, then replaces the March 31 root
    through the reviewed M4 reanchor *at that same closing date* — the one
    reviewed command that replaces a verified root without moving the anchor, and
    one whose affected range (the root date alone) leaves the following period
    reconciled instead of moving it to Needs Recheck. The recheck then reconfirms
    that same checkpoint: the current root still closes the day exactly before
    it, the stored review names a different verified root, and both root
    identities are bound into the recheck digest. The unchanged root, a narrower
    period, a moved anchor and a locked range stay refused, the preview goes
    stale when the root moves again, and every accepted recheck keeps the earlier
    immutable review snapshot and posts nothing.
    """

    def reconciled_forward(self):
        """One real first forward confirmation of April 2026 at 100000 cents."""
        return self.confirm(self.reviewed_preview())

    def replace_root(self, *, cents=90000, ref="corrected-march-anchor", on=ANCHOR):
        """Replace the verified root at the same closing date through the reviewed
        reanchor, the way a re-read March statement replaces it."""
        return ledger_cutover.reanchor(
            account=self.bank, new_anchor_date=on,
            new_closing_balance_cents=cents, reviewer="synthetic owner",
            reason="March 2026 statement re-read at the same closing date",
            source_ref={"kind": "statement", "ref": ref})

    def recheck_preview(self, checkpoint, *, start=START, end=END, close=90000):
        return preview_statement_reconciliation(
            self.bank.pk, period_start=start, period_end=end,
            statement_balance_cents=close,
            statement_evidence=evidence_svc.evidence_identity(self.evidence),
            coverage_ranges=[self.coverage(start=start, end=end)],
            recheck_of=checkpoint.pk)

    def test_incomplete_recorded_root_cannot_authorize_a_recheck(self):
        from core.statement_reconciliation import _replaced_root_facts

        first = self.reconciled_forward()
        self.replace_root()
        preview = self.recheck_preview(first.reconciliation)
        malformed = dict(first.snapshot["checkpoint"])
        del malformed["revision"]
        with self.assertRaises(StatementReconciliationRecheckTargetError):
            _replaced_root_facts(
                first.reconciliation_id, first.reconciliation, first,
                {"checkpoint": malformed}, preview.checkpoint, START, END)

    # --- the authorized same-date replacement ---------------------------------
    def test_a_same_date_root_replacement_is_rechecked_on_the_same_checkpoint(self):
        first = self.reconciled_forward()
        checkpoint = first.reconciliation
        self.replace_root()
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.status, RECONCILIATION_RECONCILED)

        preview = self.recheck_preview(checkpoint)
        self.assertTrue(preview.ready, preview.blockers)
        self.assertEqual(preview.opening_balance_cents, 90000)
        self.assertEqual(preview.recheck["reconciliation_id"], checkpoint.pk)
        # The checkpoint this recheck reconfirms is the reconciled one itself.
        self.assertEqual(preview.recheck["prior_status"], RECONCILIATION_RECONCILED)
        self.assertEqual(preview.recheck["prior_review_revision"], 1)
        # The replacement stands at the root date, so it left no in-period impact.
        self.assertEqual(preview.recheck["period_impacts"], [])
        # Both root identities are bound into the recheck facts: the root the
        # stored review was taken against, and the one standing now.
        self.assertEqual(preview.recheck["recorded_checkpoint"],
                         first.snapshot["checkpoint"])
        current = preview.recheck["current_checkpoint"]
        self.assertEqual((current["closing_date"], current["closing_balance_cents"],
                          current["source_ref"]),
                         ("2026-03-31", 90000, "corrected-march-anchor"))
        self.assertNotEqual(current["revision"],
                            preview.recheck["recorded_checkpoint"]["revision"])
        # The replaced-lineage keys a bridged recheck carries stay absent, so the
        # earlier recheck digest shapes are untouched.
        self.assertNotIn("prior_review", preview.recheck)
        self.assertNotIn("current_prior_review", preview.recheck)

        before = self.ledger_counts()
        review = self.confirm(preview, recheck_of=checkpoint.pk)
        after = self.ledger_counts()

        self.assertEqual(review.revision, 2)
        self.assertEqual(review.reconciliation_id, checkpoint.pk)
        self.assertEqual(self.checkpoint_rows(), [checkpoint])
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.status, RECONCILIATION_RECONCILED)
        self.assertEqual(review.preview_digest, preview.snapshot_digest)
        recorded = review.snapshot["recheck"]["recorded_checkpoint"]
        self.assertEqual(recorded["closing_balance_cents"], 100000)
        self.assertEqual(recorded["source_ref"], "synthetic-march-anchor")
        self.assertEqual(review.snapshot["recheck"]["current_checkpoint"],
                         review.snapshot["checkpoint"])
        # A root recheck posts nothing of its own: the ledger stands exactly where
        # the reviewed reanchor left it.
        self.assertEqual(after, before)

    def test_a_reconciled_checkpoint_whose_root_still_stands_is_refused(self):
        checkpoint = self.reconciled_forward().reconciliation

        with self.assertRaises(StatementReconciliationRecheckTargetError) as caught:
            self.recheck_preview(checkpoint, close=100000)
        self.assertIn("not Needs Recheck", str(caught.exception))
        self.assertIn("still the current verified root", str(caught.exception))

        with self.assertRaises(ConfirmationBlockedError) as caught:
            self.confirm(self.reviewed_preview(), recheck_of=checkpoint.pk)
        self.assertIn("still the current verified root", str(caught.exception))
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)
        self.assertEqual(StatementReconciliation.objects.count(), 1)
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.status, RECONCILIATION_RECONCILED)

    def test_mismatched_bounds_and_a_moved_anchor_stay_outside_this_recheck(self):
        checkpoint = self.reconciled_forward().reconciliation
        self.replace_root()

        with self.subTest(target="a narrower period"):
            with self.assertRaises(StatementReconciliationRecheckTargetError) as caught:
                self.recheck_preview(checkpoint, end=date(2026, 4, 20))
            self.assertIn("not the requested", str(caught.exception))

        with self.subTest(target="a root whose closing date moved"):
            self.replace_root(cents=80000, ref="march-statement-re-anchored",
                              on=date(2026, 3, 20))
            with self.assertRaises(StatementReconciliationPeriodError):
                self.recheck_preview(checkpoint, close=80000)

        self.assertEqual(StatementReconciliationReview.objects.count(), 1)
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.status, RECONCILIATION_RECONCILED)

    def test_the_preview_goes_stale_when_the_root_is_replaced_again(self):
        checkpoint = self.reconciled_forward().reconciliation
        self.replace_root()
        preview = self.recheck_preview(checkpoint)
        self.assertTrue(preview.ready, preview.blockers)

        # A second reviewed replacement lands after the owner was shown the
        # preview: same closing date and cents, a different verified statement.
        self.replace_root(ref="march-statement-re-read-again")

        with self.assertRaises(ConfirmationStaleError) as caught:
            self.confirm(preview, recheck_of=checkpoint.pk)
        self.assertIn("no longer hashes", str(caught.exception))
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)
        self.assertEqual(StatementReconciliation.objects.count(), 1)
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.status, RECONCILIATION_RECONCILED)

    def test_the_root_recheck_keeps_the_earlier_review_snapshot_intact(self):
        first = self.reconciled_forward()
        checkpoint = first.reconciliation
        self.replace_root()
        self.confirm(self.recheck_preview(checkpoint), recheck_of=checkpoint.pk)

        stored = StatementReconciliationReview.objects.filter(
            reconciliation=checkpoint).order_by("revision")
        self.assertEqual([row.revision for row in stored], [1, 2])
        self.assertEqual(stored[0].snapshot, first.snapshot)
        self.assertEqual(stored[0].preview_digest, first.preview_digest)
        self.assertEqual(stored[0].review_id, first.review_id)
        self.assertEqual(stored[0].request_fingerprint, first.request_fingerprint)
        # The retained snapshot still names the root it was reviewed against, and
        # carries no recheck facts at all.
        self.assertNotIn("recheck", stored[0].snapshot)
        self.assertEqual(stored[0].snapshot["checkpoint"]["closing_balance_cents"],
                         100000)
        # The appended revision hashes the replacement root beside the replaced one.
        self.assertEqual(stored[1].snapshot["checkpoint"]["closing_balance_cents"],
                         90000)
        self.assertEqual(stored[1].snapshot["recheck"]["recorded_checkpoint"],
                         stored[0].snapshot["checkpoint"])
        self.assertEqual(stored[1].snapshot["recheck"]["current_checkpoint"],
                         stored[1].snapshot["checkpoint"])

    def test_a_replaced_root_never_reopens_a_formally_locked_checkpoint(self):
        locked = StatementReconciliation.objects.create(
            account=self.bank, period_start=START, period_end=END,
            status=RECONCILIATION_LOCKED, reviewed_by="owner")
        self.replace_root()

        with self.assertRaises(StatementReconciliationRecheckTargetError) as caught:
            self.recheck_preview(locked)
        self.assertIn("formally locked", str(caught.exception))
        with self.assertRaises(ConfirmationBlockedError) as caught:
            self.confirm(self.reviewed_preview(close=90000), recheck_of=locked.pk)
        self.assertIn("locked", str(caught.exception))
        self.assertEqual(StatementReconciliationReview.objects.count(), 0)
        locked.refresh_from_db()
        self.assertEqual(locked.status, RECONCILIATION_LOCKED)


class EarlierRootBridgeRecheckTests(ConfirmTestBase):
    """M6-005 earlier-root bridge recheck: a stored reconciled first-forward
    review whose verified root has since been moved *earlier*, with the dates
    between carried by an explicitly reviewed and confirmed bridge.

    Each case confirms April 2026 for real, moves the verified opening earlier
    through the reviewed M4 reanchor (leaving the following period reconciled,
    because the reanchor's affected range ends before it), then confirms a March
    bridge reviewed against the moved root. The recheck then reconfirms the same
    April checkpoint: the freshly validated bridge ends the day exactly before it,
    the stored review names the older root and no prior review of its own, and the
    old root, the current root and the current bridge identity are bound into the
    recheck digest. A missing or stale bridge, a further change after the preview,
    a locked range, a root that did not move earlier and a misbounded stored root
    stay refused, and every accepted recheck keeps the earlier immutable review
    snapshot and posts nothing.
    """

    def reconciled_forward(self):
        return self.confirm(self.reviewed_preview())

    def move_root_earlier(self, *, cents=100000, ref="earlier-feb-anchor",
                          on=date(2026, 2, 28)):
        return ledger_cutover.reanchor(
            account=self.bank, new_anchor_date=on,
            new_closing_balance_cents=cents, reviewer="owner",
            reason="Synthetic earlier opening",
            source_ref={"kind": "statement", "ref": ref})

    def confirm_bridge(self, *, start=date(2026, 3, 1), end=date(2026, 3, 31),
                       cents=100000):
        """Confirm one reviewed bridge period against the current (moved) root."""
        evidence = evidence_svc.capture_statement_evidence(
            self.bank.pk, b"%PDF-1.7 synthetic March\n%%EOF\n",
            "earlier-root-bridge-march.pdf", "owner")
        preview = preview_statement_reconciliation(
            self.bank.pk, period_start=start, period_end=end,
            statement_balance_cents=cents,
            statement_evidence=evidence_svc.evidence_identity(evidence),
            coverage_ranges=[self.coverage(evidence, start=start, end=end)])
        self.assertTrue(preview.ready, preview.blockers)
        return self.confirm(preview, evidence_ref=evidence.evidence_id)

    def bridge_recheck_preview(self, checkpoint, *, start=START, end=END,
                               close=100000):
        return preview_statement_reconciliation(
            self.bank.pk, period_start=start, period_end=end,
            statement_balance_cents=close,
            statement_evidence=evidence_svc.evidence_identity(self.evidence),
            coverage_ranges=[self.coverage(start=start, end=end)],
            recheck_of=checkpoint.pk)

    def bridged_preview(self, *, start=START, end=END, close=100000):
        """A bridged forward preview with no recheck mode, for the confirm refusal."""
        return preview_statement_reconciliation(
            self.bank.pk, period_start=start, period_end=end,
            statement_balance_cents=close,
            statement_evidence=evidence_svc.evidence_identity(self.evidence),
            coverage_ranges=[self.coverage(start=start, end=end)])

    def current_checkpoint_dict(self):
        state = ledger_cutover.current_checkpoint_state(self.bank)
        return {
            "revision": state["revision"], "entry_id": state.get("entry_id"),
            "has_journal": state["has_journal"],
            "closing_date": state["closing_date"].isoformat(),
            "closing_balance_cents": state["closing_balance_cents"],
            "source_ref": state["source_ref"], "reviewer": state.get("reviewer"),
        }

    # --- the authorized earlier-root bridge recheck -----------------------------
    def test_a_moved_earlier_root_is_rechecked_through_a_reviewed_bridge(self):
        first = self.reconciled_forward()
        checkpoint = first.reconciliation
        self.move_root_earlier()
        bridge = self.confirm_bridge()
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.status, RECONCILIATION_RECONCILED)

        preview = self.bridge_recheck_preview(checkpoint)
        self.assertTrue(preview.ready, preview.blockers)
        self.assertEqual(preview.prior_review["review_id"], str(bridge.review_id))
        self.assertEqual(preview.opening_balance_cents, 100000)
        self.assertEqual(preview.recheck["reconciliation_id"], checkpoint.pk)
        self.assertEqual(preview.recheck["prior_status"], RECONCILIATION_RECONCILED)
        self.assertEqual(preview.recheck["prior_review_revision"], 1)
        # The reanchor's affected range ends before April, so it left no impact.
        self.assertEqual(preview.recheck["period_impacts"], [])

        before = self.ledger_counts()
        review = self.confirm(preview, recheck_of=checkpoint.pk)
        after = self.ledger_counts()

        self.assertEqual(review.revision, 2)
        self.assertEqual(review.reconciliation_id, checkpoint.pk)
        # No second April checkpoint was minted: the recheck reconfirmed the one.
        self.assertEqual(
            [row for row in self.checkpoint_rows() if row.period_start == START],
            [checkpoint])
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.status, RECONCILIATION_RECONCILED)
        self.assertEqual(review.preview_digest, preview.snapshot_digest)
        # A bridge recheck posts nothing of its own and moves no ledger record.
        self.assertEqual(after, before)

    def test_the_bridge_recheck_binds_old_root_current_root_and_bridge(self):
        first = self.reconciled_forward()
        checkpoint = first.reconciliation
        self.move_root_earlier()
        bridge = self.confirm_bridge()

        preview = self.bridge_recheck_preview(checkpoint)
        recheck = preview.recheck
        # The root the stored first-forward review was taken against, unchanged.
        self.assertEqual(recheck["recorded_checkpoint"], first.snapshot["checkpoint"])
        self.assertEqual(
            (recheck["recorded_checkpoint"]["closing_date"],
             recheck["recorded_checkpoint"]["closing_balance_cents"],
             recheck["recorded_checkpoint"]["source_ref"]),
            ("2026-03-31", 100000, "synthetic-march-anchor"))
        # The root standing now: earlier than the stored one.
        current = recheck["current_checkpoint"]
        self.assertEqual(
            (current["closing_date"], current["closing_balance_cents"],
             current["source_ref"]),
            ("2026-02-28", 100000, "earlier-feb-anchor"))
        self.assertNotEqual(current["revision"],
                            recheck["recorded_checkpoint"]["revision"])
        # The freshly validated current bridge this recheck reconfirms through.
        self.assertEqual(recheck["current_prior_review"], preview.prior_review)
        self.assertEqual(recheck["current_prior_review"]["period_end"], "2026-03-31")
        self.assertEqual(recheck["current_prior_review"]["reconciliation_id"],
                         bridge.reconciliation_id)
        # The replaced-lineage key a bridged-target recheck carries stays absent.
        self.assertNotIn("prior_review", recheck)
        # The bridge recheck digest is not the first-forward digest it reconfirms.
        self.assertNotEqual(preview.snapshot_digest, first.preview_digest)

    # --- the bridge is required, and must stay fresh ----------------------------
    def test_a_recheck_without_a_bridge_is_refused(self):
        checkpoint = self.reconciled_forward().reconciliation
        self.move_root_earlier()  # earlier root, but no reviewed bridge in between
        with self.assertRaises(StatementReconciliationPeriodError) as caught:
            self.bridge_recheck_preview(checkpoint)
        self.assertIn("bridged only by the reviewed statement", str(caught.exception))
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.status, RECONCILIATION_RECONCILED)

    def test_a_bridge_stale_against_a_newer_replacement_is_refused(self):
        checkpoint = self.reconciled_forward().reconciliation
        self.move_root_earlier()
        self.confirm_bridge()
        # A further earlier replacement lands after the bridge was reviewed: the
        # bridge no longer names the root this preview opens from.
        self.move_root_earlier(ref="earlier-jan-anchor", on=date(2026, 1, 31))
        with self.assertRaises(StatementReconciliationPeriodError) as caught:
            self.bridge_recheck_preview(checkpoint)
        self.assertIn("stale against the current root checkpoint",
                      str(caught.exception))
        self.assertEqual(StatementReconciliationReview.objects.count(), 2)

    def test_the_bridge_recheck_preview_goes_stale_on_another_change(self):
        checkpoint = self.reconciled_forward().reconciliation
        self.move_root_earlier()
        self.confirm_bridge()
        preview = self.bridge_recheck_preview(checkpoint)
        self.assertTrue(preview.ready, preview.blockers)
        # An overlapping impact lands after the owner was shown the preview.
        PeriodImpact.objects.create(
            event_key="synthetic-correction", revision=1,
            strategy="reversal_and_replacement", actor="synthetic owner",
            reason="a later correction overlapping April 2026",
            account_codes=[f"FA-{self.bank.pk}"],
            date_from=date(2026, 4, 12), date_to=date(2026, 4, 14))

        with self.assertRaises(ConfirmationStaleError) as caught:
            self.confirm(preview, recheck_of=checkpoint.pk)
        self.assertIn("no longer hashes", str(caught.exception))
        self.assertEqual(StatementReconciliationReview.objects.count(), 2)
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.status, RECONCILIATION_RECONCILED)

    # --- a locked range and a non-bridge shape stay refused ---------------------
    def test_a_replaced_root_bridge_never_reopens_a_formally_locked_checkpoint(self):
        locked = StatementReconciliation.objects.create(
            account=self.bank, period_start=START, period_end=END,
            status=RECONCILIATION_LOCKED, reviewed_by="owner")
        self.move_root_earlier()
        self.confirm_bridge()

        with self.assertRaises(StatementReconciliationRecheckTargetError) as caught:
            self.bridge_recheck_preview(locked)
        self.assertIn("formally locked", str(caught.exception))
        with self.assertRaises(ConfirmationBlockedError) as caught:
            self.confirm(self.bridged_preview(), recheck_of=locked.pk)
        self.assertIn("locked", str(caught.exception))
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)
        locked.refresh_from_db()
        self.assertEqual(locked.status, RECONCILIATION_LOCKED)

    def test_a_bridge_recheck_refuses_a_root_that_did_not_move_earlier(self):
        from core.statement_reconciliation import _replaced_root_facts

        first = self.reconciled_forward()
        self.move_root_earlier(on=ANCHOR)  # same closing date, not earlier
        fake_bridge = {
            "reconciliation_id": 999, "review_id": "bridge", "review_revision": 1,
            "period_start": "2026-03-01", "period_end": "2026-03-31",
            "closing_balance_cents": 100000,
        }
        with self.assertRaises(StatementReconciliationRecheckTargetError) as caught:
            _replaced_root_facts(
                first.reconciliation_id, first.reconciliation, first,
                first.snapshot, self.current_checkpoint_dict(), START, END,
                fake_bridge)
        self.assertIn("not earlier than the root", str(caught.exception))

    def test_a_bridge_recheck_refuses_a_misbounded_stored_root(self):
        from core.statement_reconciliation import _replaced_root_facts

        first = self.reconciled_forward()
        self.move_root_earlier()
        malformed = dict(first.snapshot)
        recorded = dict(malformed["checkpoint"])
        recorded["closing_date"] = "2026-03-15"  # not the day before April
        malformed["checkpoint"] = recorded
        fake_bridge = {
            "reconciliation_id": 999, "review_id": "bridge", "review_revision": 1,
            "period_start": "2026-03-01", "period_end": "2026-03-31",
            "closing_balance_cents": 100000,
        }
        with self.assertRaises(StatementReconciliationRecheckTargetError) as caught:
            _replaced_root_facts(
                first.reconciliation_id, first.reconciliation, first,
                malformed, self.current_checkpoint_dict(), START, END, fake_bridge)
        self.assertIn("not the day exactly before this", str(caught.exception))

    # --- the earlier review snapshot and the ledger stay intact -----------------
    def test_the_bridge_recheck_keeps_the_earlier_review_snapshot_intact(self):
        first = self.reconciled_forward()
        checkpoint = first.reconciliation
        self.move_root_earlier()
        bridge = self.confirm_bridge()
        self.confirm(self.bridge_recheck_preview(checkpoint),
                     recheck_of=checkpoint.pk)

        stored = StatementReconciliationReview.objects.filter(
            reconciliation=checkpoint).order_by("revision")
        self.assertEqual([row.revision for row in stored], [1, 2])
        self.assertEqual(stored[0].snapshot, first.snapshot)
        self.assertEqual(stored[0].preview_digest, first.preview_digest)
        self.assertEqual(stored[0].review_id, first.review_id)
        self.assertEqual(stored[0].request_fingerprint, first.request_fingerprint)
        # The retained first-forward snapshot carries no recheck facts at all.
        self.assertNotIn("recheck", stored[0].snapshot)
        self.assertNotIn("prior_review", stored[0].snapshot)
        self.assertEqual(stored[0].snapshot["checkpoint"]["closing_balance_cents"],
                         100000)
        # The appended revision binds the old root, the current root and the bridge.
        recheck = stored[1].snapshot["recheck"]
        self.assertEqual(recheck["recorded_checkpoint"], stored[0].snapshot["checkpoint"])
        self.assertEqual(recheck["current_checkpoint"], stored[1].snapshot["checkpoint"])
        self.assertEqual(recheck["current_prior_review"]["period_end"], "2026-03-31")
        self.assertEqual(recheck["current_prior_review"]["reconciliation_id"],
                         bridge.reconciliation_id)


class ConfirmationInputTests(ConfirmTestBase):
    def test_malformed_requests_are_refused_before_anything_is_written(self):
        preview = self.reviewed_preview()
        malformed = {
            "period_start": "2026-04-01",
            "period_end": date(2026, 3, 1),
            "statement_balance_cents": 1000.50,
            "evidence_ref": "not-a-uuid",
            "expected_digest": "deadbeef",
            "reviewer": "   ",
            "reason": "",
            "coverage_ranges": None,
            "request_id": "not-a-uuid",
        }
        for field, value in malformed.items():
            with self.subTest(field=field):
                with self.assertRaises(ConfirmationInputError):
                    self.confirm(preview, **{field: value})
        self.assertEqual(StatementReconciliationReview.objects.count(), 0)
        self.assertEqual(StatementReconciliation.objects.count(), 0)

    def test_coverage_entries_are_validated_before_the_preview_runs(self):
        preview = self.reviewed_preview()
        malformed_ranges = [
            [{"start": END, "end": START,
              "evidence": {"kind": EVIDENCE_KIND,
                           "ref": str(self.evidence.evidence_id)}}],
            [{"start": START, "end": END, "evidence": None}],
            [{"start": START, "end": END,
              "evidence": {"kind": "bank-portal-screenshot",
                           "ref": str(self.evidence.evidence_id)}}],
            [{"start": START, "end": END,
              "evidence": {"kind": EVIDENCE_KIND, "ref": "not-a-uuid"}}],
        ]
        for index, ranges in enumerate(malformed_ranges):
            with self.subTest(range=index):
                with self.assertRaises(ConfirmationInputError):
                    self.confirm(preview, coverage_ranges=ranges)
        self.assertEqual(StatementReconciliation.objects.count(), 0)


class ReviewImmutabilityTests(ConfirmTestBase):
    def test_an_accepted_review_is_immutable_and_undeletable(self):
        review = self.confirm(self.reviewed_preview())

        review.snapshot["statement"]["balance_cents"] = 1
        with self.assertRaises(StatementReviewImmutableError):
            review.save()
        stored = StatementReconciliationReview.objects.get(pk=review.pk)
        self.assertEqual(stored.snapshot["statement"]["balance_cents"], 100000)

        review.reviewer = "someone else"
        with self.assertRaises(StatementReviewImmutableError):
            review.save()

        with self.assertRaises(StatementReviewImmutableError):
            review.delete()
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)

        # The refused bulk delete breaks its own transaction, so it runs last:
        # nothing after it needs the connection.
        with self.assertRaises(StatementReviewImmutableError):
            StatementReconciliationReview.objects.filter(pk=review.pk).delete()

    def test_the_checkpoint_cannot_be_erased_under_its_review(self):
        review = self.confirm(self.reviewed_preview())
        from django.db.models import ProtectedError
        with self.assertRaises(ProtectedError):
            review.reconciliation.delete()
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)

    def test_one_review_per_checkpoint_revision(self):
        review = self.confirm(self.reviewed_preview())
        duplicate = StatementReconciliationReview(
            request_id=uuid.uuid4(), reconciliation=review.reconciliation,
            evidence=review.evidence, reviewer=REVIEWER,
            reviewed_at=review.reviewed_at, revision=review.revision,
            snapshot=review.snapshot, evidence_lineage=review.evidence_lineage,
            preview_digest=review.preview_digest,
            request_fingerprint="f" * 64)
        with transaction.atomic(), self.assertRaises(IntegrityError):
            duplicate.save()
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)


class ReviewReasonTests(ConfirmTestBase):
    """The typed confirmation reason is stored inside the immutable review, not
    only in the mutable checkpoint note and the request fingerprint hash.

    Every case here drives a real confirmation (and, where a second revision is
    needed, a real recheck) through the accepted service.
    """

    def move_to_needs_recheck(self, checkpoint, *, event_key="synthetic-correction",
                              revision=1):
        """Mimic a reviewed ledger correction, as ``RecheckConfirmationTests`` does."""
        checkpoint.prior_review = {
            "reviewer": checkpoint.reviewed_by,
            "reviewed_at": checkpoint.reviewed_at.isoformat(),
            "note": checkpoint.note,
        }
        checkpoint.status = RECONCILIATION_NEEDS_RECHECK
        checkpoint.save(update_fields=["prior_review", "status", "updated_at"])
        PeriodImpact.objects.create(
            event_key=event_key, revision=revision,
            strategy="reversal_and_replacement", actor="synthetic owner",
            reason="synthetic correction overlapping April 2026",
            account_codes=[f"FA-{self.bank.pk}", "5000"],
            date_from=date(2026, 4, 12), date_to=date(2026, 4, 14))
        return checkpoint

    def recheck_preview(self, checkpoint):
        return preview_statement_reconciliation(
            self.bank.pk, recheck_of=checkpoint.pk,
            period_start=START, period_end=END, statement_balance_cents=100000,
            statement_evidence=evidence_svc.evidence_identity(self.evidence),
            coverage_ranges=[self.coverage()])

    def stored_reviews(self, checkpoint):
        return list(StatementReconciliationReview.objects.filter(
            reconciliation=checkpoint).order_by("revision"))

    def test_a_confirmation_stores_the_reason_inside_the_review(self):
        review = self.confirm(self.reviewed_preview())
        review.refresh_from_db()

        self.assertEqual(review.review_reason, REASON)
        # The checkpoint keeps its own mutable note beside the stored reason.
        self.assertEqual(review.reconciliation.note, REASON)
        # The reason is a stored review fact, never a smuggled snapshot fact: the
        # snapshot is exactly what the preview hashed.
        self.assertNotIn("review_reason", review.snapshot)
        self.assertNotIn(REASON, json.dumps(review.snapshot, sort_keys=True))
        self.assertEqual(
            hashlib.sha256(json.dumps(review.snapshot, sort_keys=True,
                                      separators=(",", ":")).encode("utf-8")).hexdigest(),
            review.preview_digest)

    def test_two_revisions_keep_their_own_distinct_confirmation_notes(self):
        first = self.confirm(self.reviewed_preview(), reason=REASON)
        checkpoint = self.move_to_needs_recheck(first.reconciliation)
        preview = self.recheck_preview(checkpoint)
        self.assertTrue(preview.ready, preview.blockers)
        second = self.confirm(preview, recheck_of=checkpoint.pk, reason=REASON_B)

        # Each revision carries the words it was confirmed with.
        self.assertEqual([(row.revision, row.review_reason)
                          for row in self.stored_reviews(checkpoint)],
                         [(1, REASON), (2, REASON_B)])
        # The mutable checkpoint note moved on; neither stored reason moved with it.
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.note, REASON_B)
        self.assertEqual(checkpoint.prior_review["note"], REASON)
        first.refresh_from_db()
        self.assertEqual((first.revision, first.review_reason), (1, REASON))
        self.assertEqual(second.review_reason, REASON_B)
        # The recheck rewrote nothing about the earlier revision.
        stored = self.stored_reviews(checkpoint)
        self.assertEqual(stored[0].snapshot, first.snapshot)
        self.assertEqual(stored[0].preview_digest, first.preview_digest)
        self.assertEqual(stored[0].request_fingerprint, first.request_fingerprint)

    def test_the_stored_reason_is_immutable(self):
        review = self.confirm(self.reviewed_preview())

        review.review_reason = "Rewritten after the confirmation"
        with self.assertRaises(StatementReviewImmutableError):
            review.save()

        # Erasing a recorded reason is refused exactly as rewriting one is.
        review.review_reason = None
        with self.assertRaises(StatementReviewImmutableError):
            review.save()

        stored = StatementReconciliationReview.objects.get(pk=review.pk)
        self.assertEqual(stored.review_reason, REASON)
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)

    def test_a_stored_reason_is_never_blank_and_a_null_review_is_valid(self):
        review = self.confirm(self.reviewed_preview())

        def as_review(**overrides):
            facts = {
                "request_id": uuid.uuid4(), "reconciliation": review.reconciliation,
                "evidence": review.evidence, "reviewer": REVIEWER,
                "reviewed_at": review.reviewed_at, "revision": review.revision + 1,
                "snapshot": review.snapshot,
                "evidence_lineage": review.evidence_lineage,
                "preview_digest": review.preview_digest,
                "request_fingerprint": review.request_fingerprint,
            }
            facts.update(overrides)
            return StatementReconciliationReview(**facts)

        with self.assertRaises(ValidationError) as caught:
            as_review(review_reason="   ").full_clean()
        self.assertIn("review_reason", caught.exception.message_dict)

        # NULL is a valid stored value: it means the words were never recorded.
        legacy = as_review()
        legacy.full_clean()
        self.assertIsNone(legacy.review_reason)

    def test_an_exact_replay_returns_the_recorded_reason_untouched(self):
        request_id = uuid.uuid4()
        preview = self.reviewed_preview()
        first = self.confirm(preview, request_id=request_id)

        again = self.confirm(preview, request_id=request_id)
        self.assertEqual(again.pk, first.pk)
        self.assertEqual(again.review_reason, REASON)
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)

        with self.assertRaises(ConfirmationConflictError):
            self.confirm(preview, request_id=request_id, reason=REASON_B)

        stored = StatementReconciliationReview.objects.get(pk=first.pk)
        self.assertEqual(stored.review_reason, REASON)
        self.assertEqual(stored.request_fingerprint, first.request_fingerprint)
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)

    def test_a_review_recorded_before_the_column_existed_stays_unknown(self):
        request_id = uuid.uuid4()
        preview = self.reviewed_preview()
        review = self.confirm(preview, request_id=request_id)
        recorded = (review.preview_digest, review.request_fingerprint,
                    dict(review.snapshot), review.reviewer, review.revision)

        # Exactly what migration 0058 leaves behind: the column is NULL. The notes
        # that do exist belong to the checkpoint and are never read back into the
        # review as its own reason.
        StatementReconciliationReview.objects.filter(pk=review.pk).update(
            review_reason=None)
        StatementReconciliation.objects.filter(
            pk=review.reconciliation_id).update(note="a later checkpoint note")

        replay = self.confirm(preview, request_id=request_id)
        self.assertEqual(replay.pk, review.pk)
        self.assertIsNone(replay.review_reason)
        self.assertEqual((replay.preview_digest, replay.request_fingerprint,
                          dict(replay.snapshot), replay.reviewer, replay.revision),
                         recorded)
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)
        self.assertEqual(StatementReconciliationReview.objects.filter(
            review_reason__isnull=True).count(), 1)

    def test_a_recheck_after_an_older_review_records_only_its_own_reason(self):
        first = self.confirm(self.reviewed_preview())
        StatementReconciliationReview.objects.filter(pk=first.pk).update(
            review_reason=None)
        checkpoint = self.move_to_needs_recheck(first.reconciliation)
        self.confirm(self.recheck_preview(checkpoint), recheck_of=checkpoint.pk,
                     reason=REASON_B)

        # The new revision records its words; the older one is not filled in.
        self.assertEqual([(row.revision, row.review_reason)
                          for row in self.stored_reviews(checkpoint)],
                         [(1, None), (2, REASON_B)])
        self.assertEqual(StatementReconciliationReview.objects.count(), 2)

    def test_the_snapshot_digest_and_fingerprint_keep_their_recorded_shape(self):
        """The new column enters no hash, and each hash still hashes what it always did.

        The payload below is rebuilt from the review's own stored facts — the
        documented fingerprint fields plus the reason this review stored — and must
        equal the fingerprint the confirmation recorded. Nothing outside that
        documented shape is hashed, and the snapshot re-hashes to its own digest.
        """
        def canonical_sha256(facts):
            return hashlib.sha256(json.dumps(
                facts, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()

        def documented_payload(review, *, recheck_of=None):
            snapshot = review.snapshot
            payload = {
                "account_id": review.reconciliation.account_id,
                "period_start": snapshot["period"]["start"],
                "period_end": snapshot["period"]["end"],
                "statement_balance_cents": snapshot["statement"]["balance_cents"],
                "evidence_ref": snapshot["statement"]["evidence"]["ref"],
                "coverage": [{"start": rng["start"], "end": rng["end"],
                              "kind": (rng.get("evidence") or {}).get("kind"),
                              "ref": (rng.get("evidence") or {}).get("ref"),
                              "label": (rng.get("evidence") or {}).get("label")}
                             for rng in snapshot["coverage_ranges"]],
                "reviewer": review.reviewer,
                "reason": review.review_reason,
                "expected_digest": review.preview_digest,
            }
            if recheck_of is not None:
                payload["recheck_of"] = recheck_of
            return payload

        preview = self.reviewed_preview()
        review = self.confirm(preview)
        forward_fields = {"account_id", "period_start", "period_end",
                          "statement_balance_cents", "evidence_ref", "coverage",
                          "reviewer", "reason", "expected_digest"}

        payload = documented_payload(review)
        self.assertEqual(set(payload), forward_fields)
        self.assertEqual(review.request_fingerprint, canonical_sha256(payload))
        self.assertNotIn("review_reason", payload)
        self.assertNotIn("recheck_of", payload)
        # The snapshot is byte-for-byte what the preview hashed.
        self.assertNotIn("review_reason", review.snapshot)
        self.assertEqual(review.preview_digest, preview.snapshot_digest)
        self.assertEqual(canonical_sha256(review.snapshot), review.preview_digest)

        # A recheck adds its one documented key to that same payload; the reason
        # column adds none, and a different reason still changes the fingerprint.
        checkpoint = self.move_to_needs_recheck(review.reconciliation)
        recheck = self.recheck_preview(checkpoint)
        second = self.confirm(recheck, recheck_of=checkpoint.pk, reason=REASON_B)
        recheck_payload = documented_payload(second, recheck_of=checkpoint.pk)
        self.assertEqual(set(recheck_payload), forward_fields | {"recheck_of"})
        self.assertEqual(second.request_fingerprint, canonical_sha256(recheck_payload))
        self.assertNotEqual(second.request_fingerprint, review.request_fingerprint)
        self.assertEqual(canonical_sha256(second.snapshot), second.preview_digest)
        self.assertEqual(second.preview_digest, recheck.snapshot_digest)


class ReviewReasonMigrationTests(SimpleTestCase):
    """Migration 0058 is one nullable column: no backfill, no inference.

    Written at the M6-005 gate, when nothing was built on 0058 yet. M7-003
    later added its own leaf migration on top of it; the graph guard below
    now checks that the only core migration depending on 0058 is that M7-003
    month-review table, and that nothing downstream edits the review model
    or its rows. M10-003 extended that guard again when 0063 widened the
    work-week audit receipt: the leaf moved, the M6 assertions did not.
    """

    KEY = ("core", "0058_m6_005_review_reason")
    M7_LEAF = "0059_m7_003_month_review"

    def test_migration_0058_adds_only_the_nullable_reason_column(self):
        import importlib

        migration = importlib.import_module(
            "core.migrations.0058_m6_005_review_reason").Migration
        self.assertEqual(migration.dependencies,
                         [("core", "0057_m6_005_reconciliation_review")])
        # One operation, and it is not a data migration: nothing is copied, inferred,
        # defaulted or rewritten onto a row that already exists.
        self.assertEqual([type(op).__name__ for op in migration.operations],
                         ["AddField"])
        operation = migration.operations[0]
        self.assertEqual(operation.model_name, "statementreconciliationreview")
        self.assertEqual(operation.name, "review_reason")
        self.assertTrue(operation.field.null)
        self.assertTrue(operation.field.blank)
        self.assertFalse(operation.field.has_default())
        # AddField knows how to undo itself, so a rollback drops the column with no
        # data operation in either direction.
        self.assertTrue(hasattr(operation, "database_backwards"))

    def test_the_review_migrations_remain_intact_under_local_reminders(self):
        from django.db.migrations.loader import MigrationLoader

        loader = MigrationLoader(None, ignore_no_migrations=True)
        self.assertIn(self.KEY, loader.disk_migrations)
        migration = loader.disk_migrations[self.KEY]
        for dependency in migration.dependencies:
            self.assertIn(dependency, loader.disk_migrations)
        # Preserve the M6 -> M7 edge and constrain both M8 schema additions.
        self.maxDiff = None
        schedule = ("core", "0060_confirmation_schedule")
        reminders = ("core", "0061_local_reminders")
        week_revision = ("core", "0062_week_revision")
        invoice_week_audit = ("core", "0063_m10_003_invoice_week_audit")
        weekend_rate = ("core", "0064_weekend_rate")
        # The M6 evidence this test guards is unchanged: 0058 still has exactly
        # one downstream migration, and nothing after it touches the review
        # model, its table or its rows.
        correction_day = ("core", "0065_correction_service_date")
        segment_kind = ("core", "0066_segment_day_kind")
        followup = ("core", "0067_confirmation_followup")
        correction_price = ("core", "0068_undated_correction_price")
        reviewed = ("core", "0069_reviewed_prices")
        book_setup = ("core", "0070_book_setup")
        pricing = ("core", "0071_mileage_pricing")
        income = ("core", "0072_mileage_income")
        self.assertEqual(loader.graph.leaf_nodes("core"), [income])
        self.assertEqual(loader.disk_migrations[income].dependencies, [pricing])
        self.assertEqual(loader.disk_migrations[pricing].dependencies, [book_setup])
        for op in loader.disk_migrations[pricing].operations:
            self.assertIn(getattr(op, "model_name", op.name).lower(), {"mileagerate", "mileagetripallocation"})
        # M13-001 slice A: the guided-setup progress leaf sits on 0069, adds
        # only its two progress models and touches no M6 or M7 review model,
        # table or row.
        book_setup_migration = loader.disk_migrations[book_setup]
        self.assertEqual(book_setup_migration.dependencies, [reviewed])
        for op in book_setup_migration.operations:
            self.assertEqual(type(op).__name__, "CreateModel")
            self.assertIn(op.name, {"BookSetup", "BookSetupStep"})
        reviewed_migration = loader.disk_migrations[reviewed]
        self.assertEqual(reviewed_migration.dependencies, [correction_price])
        for op in reviewed_migration.operations:
            self.assertEqual(op.model_name, "invoiceworkallocation")
        price_migration = loader.disk_migrations[correction_price]
        self.assertEqual(price_migration.dependencies, [followup])
        for op in price_migration.operations:
            self.assertEqual(op.model_name, "workadjustment")
        reminder_migration = loader.disk_migrations[followup]
        self.assertEqual(reminder_migration.dependencies, [segment_kind])
        for op in reminder_migration.operations:
            self.assertEqual(op.model_name, "business")
        segment_migration = loader.disk_migrations[segment_kind]
        self.assertEqual(segment_migration.dependencies, [correction_day])
        for op in segment_migration.operations:
            self.assertEqual(op.model_name, "invoiceratesegment")
        correction_migration = loader.disk_migrations[correction_day]
        self.assertEqual(correction_migration.dependencies, [weekend_rate])
        for op in correction_migration.operations:
            self.assertEqual(op.model_name, "workadjustment")
        rate_migration = loader.disk_migrations[weekend_rate]
        self.assertEqual(rate_migration.dependencies, [invoice_week_audit])
        for op in rate_migration.operations:
            self.assertEqual(op.model_name, "effectiverate")
        self.assertEqual(
            loader.disk_migrations[invoice_week_audit].dependencies, [week_revision])
        for op in loader.disk_migrations[invoice_week_audit].operations:
            self.assertNotIn(getattr(op, "model_name", ""),
                             {"statementreconciliation", "statementreconciliationreview",
                              "monthreview"})
        self.assertEqual(loader.disk_migrations[week_revision].dependencies, [reminders])
        self.assertEqual(loader.disk_migrations[schedule].dependencies, [("core", self.M7_LEAF)])
        self.assertEqual(loader.disk_migrations[reminders].dependencies, [schedule])
        for key in (schedule, reminders):
            for op in loader.disk_migrations[key].operations:
                if type(op).__name__ == "AddField":
                    self.assertEqual(op.model_name, "business")
                else:
                    self.assertEqual(type(op).__name__, "CreateModel")
                    self.assertIn(op.name, {"ReminderDecision", "ReminderOccurrence", "ReminderRun"})
        self.assertEqual([name for (app, name), other in loader.disk_migrations.items()
                          if app == "core" and self.KEY in other.dependencies],
                         [self.M7_LEAF])
        leaf = loader.disk_migrations[("core", self.M7_LEAF)]
        self.assertEqual([(type(op).__name__, getattr(op, "name", None))
                          for op in leaf.operations],
                         [("CreateModel", "MonthReview")])


class ReviewReasonStoredRowTests(ConfirmTestBase):
    """The stored column matches the model, and a row written without it is unknown."""

    def test_the_review_table_stores_the_reason_as_a_nullable_column(self):
        connection = connections["default"]
        with connection.cursor() as cursor:
            description = connection.introspection.get_table_description(
                cursor, StatementReconciliationReview._meta.db_table)
        columns = {column.name: column for column in description}
        self.assertIn("review_reason", columns)
        self.assertTrue(columns["review_reason"].null_ok)

    def test_a_row_written_without_the_reason_column_reads_back_as_unknown(self):
        """One accepted revision, then a second written the pre-migration way."""
        first = self.confirm(self.reviewed_preview())
        checkpoint = first.reconciliation
        legacy_request_id = uuid.uuid4()
        table = StatementReconciliationReview._meta.db_table
        with connections["default"].cursor() as cursor:
            cursor.execute(
                f"INSERT INTO {table} (review_id, request_id, reconciliation_id,"
                " evidence_id, reviewer, reviewed_at, revision, snapshot,"
                " evidence_lineage, preview_digest, request_fingerprint, created_at)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                # The UUID columns are written in the form this database stores them,
                # and review_reason is simply absent: the pre-migration shape.
                [uuid.uuid4().hex, legacy_request_id.hex, checkpoint.pk,
                 first.evidence_id, REVIEWER, timezone.now(), 2,
                 json.dumps(first.snapshot), json.dumps(first.evidence_lineage),
                 first.preview_digest, first.request_fingerprint, timezone.now()])

        legacy = StatementReconciliationReview.objects.get(
            request_id=legacy_request_id)
        # The column is NULL, not an empty string and not the checkpoint's note.
        self.assertIsNone(legacy.review_reason)
        self.assertEqual(legacy.revision, 2)
        # Its own recorded facts survive the round trip unchanged: the stored
        # snapshot still re-hashes to the digest it names.
        self.assertEqual(
            hashlib.sha256(json.dumps(legacy.snapshot, sort_keys=True,
                                      separators=(",", ":")).encode("utf-8")).hexdigest(),
            legacy.preview_digest)
        self.assertEqual(legacy.evidence_lineage, first.evidence_lineage)
        self.assertEqual(legacy.request_fingerprint, first.request_fingerprint)
        # The revision that did store its reason still stores it.
        first.refresh_from_db()
        self.assertEqual(first.review_reason, REASON)
        self.assertEqual(StatementReconciliationReview.objects.filter(
            review_reason__isnull=True).count(), 1)
        self.assertEqual(StatementReconciliationReview.objects.count(), 2)


class ReconciliationRaceTests(TransactionTestCase):
    """File-backed WAL concurrency at the confirmation seam.

    Two real threads confirm one reviewed preview. Each is held at a barrier
    just after its in-transaction preview read, so both write against the same
    pre-commit snapshot: exactly one review and one reconciled checkpoint may
    stand, and the loser is refused — never a second accepted review. SQLite's
    ineffective ``select_for_update`` is why this is proven with real commits
    (M0_TECHNICAL_PLAN.md), and the barrier wrapper is a test seam around the
    public preview function, not a production hook.

    Real threads commit here, so this is a TransactionTestCase. Its teardown
    captures every posted-history guard trigger from sqlite_master, drops them
    only so the flush can clear the committed rows, and recreates the identical
    trigger SQL afterwards.
    """

    def setUp(self):
        connections["default"].cursor().execute("PRAGMA journal_mode=WAL;")
        self.bank = FinancialAccount.objects.create(
            name="Business checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_BUSINESS)
        ledger.ensure_chart()
        ledger_cutover.record_opening_position(
            account=self.bank, closing_balance_cents=100000,
            economic_date=ANCHOR,
            source_ref={"kind": "statement", "ref": "synthetic-march-anchor"},
            reviewer="synthetic owner")
        self.evidence = evidence_svc.capture_statement_evidence(
            self.bank.pk, SAMPLE_PDF, "April 2026 statement.pdf", "owner")
        self._files_before = _stored_files()

    def tearDown(self):
        for location in _protected_dirs():
            for name in _stored_files() - self._files_before:
                path = os.path.join(location, name)
                if os.path.isfile(path):
                    os.remove(path)

    def _fixture_teardown(self):
        cursor = connections["default"].cursor()
        cursor.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'")
        triggers = [(name, sql) for name, sql in cursor.fetchall() if sql]
        for name, _sql in triggers:
            cursor.execute(f'DROP TRIGGER IF EXISTS "{name}";')
        try:
            super()._fixture_teardown()
        finally:
            restore = connections["default"].cursor()
            for _name, sql in triggers:
                restore.execute(sql)

    def _coverage(self):
        identity = evidence_svc.evidence_identity(self.evidence)
        return {"start": START, "end": END, "evidence": identity}

    def test_competing_root_rechecks_append_only_one_revision(self):
        first_preview = preview_statement_reconciliation(
            self.bank.pk, period_start=START, period_end=END,
            statement_balance_cents=100000,
            statement_evidence=evidence_svc.evidence_identity(self.evidence),
            coverage_ranges=[self._coverage()])
        first = confirm_statement_reconciliation(
            self.bank.pk, period_start=START, period_end=END,
            statement_balance_cents=100000, evidence_ref=self.evidence.evidence_id,
            coverage_ranges=[self._coverage()], reviewer=REVIEWER, reason=REASON,
            expected_digest=first_preview.snapshot_digest)
        ledger_cutover.reanchor(
            account=self.bank, new_anchor_date=ANCHOR,
            new_closing_balance_cents=90000, reviewer=REVIEWER,
            reason="Synthetic correction", source_ref={"kind": "statement", "ref": "race-root"})
        preview = preview_statement_reconciliation(
            self.bank.pk, period_start=START, period_end=END,
            statement_balance_cents=90000,
            statement_evidence=evidence_svc.evidence_identity(self.evidence),
            coverage_ranges=[self._coverage()], recheck_of=first.reconciliation_id)
        self.assertTrue(preview.ready, preview.blockers)
        barrier = threading.Barrier(2)
        outcomes = []

        def synchronized_preview(*args, **kwargs):
            result = preview_statement_reconciliation(*args, **kwargs)
            barrier.wait(timeout=30)
            return result

        def worker():
            try:
                confirm_statement_reconciliation(
                    self.bank.pk, period_start=START, period_end=END,
                    statement_balance_cents=90000, evidence_ref=self.evidence.evidence_id,
                    coverage_ranges=[self._coverage()], reviewer=REVIEWER, reason=REASON,
                    expected_digest=preview.snapshot_digest,
                    recheck_of=first.reconciliation_id, request_id=uuid.uuid4())
                outcomes.append("accepted")
            except (ConfirmationBlockedError, ConfirmationConflictError,
                    ConfirmationStaleError):
                outcomes.append("refused")
            except Exception as exc:
                outcomes.append(f"unexpected: {type(exc).__name__}: {exc}")
            finally:
                connections["default"].close()

        with mock.patch.object(statement_reconciliation_confirmation,
                               "preview_statement_reconciliation", synchronized_preview):
            threads = [threading.Thread(target=worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        connections["default"].close()
        self.assertCountEqual(outcomes, ["accepted", "refused"])
        self.assertEqual(StatementReconciliation.objects.count(), 1)
        self.assertEqual(StatementReconciliationReview.objects.count(), 2)

    def _race(self, request_ids):
        preview = preview_statement_reconciliation(
            self.bank.pk, period_start=START, period_end=END,
            statement_balance_cents=100000,
            statement_evidence=evidence_svc.evidence_identity(self.evidence),
            coverage_ranges=[self._coverage()])
        self.assertTrue(preview.ready, preview.blockers)

        barrier = threading.Barrier(len(request_ids))

        def preview_under_barrier(*args, **kwargs):
            built = preview_statement_reconciliation(*args, **kwargs)
            barrier.wait(timeout=30)  # every writer has read the same snapshot
            return built

        outcomes = {}

        def worker(index, request_id):
            try:
                review = confirm_statement_reconciliation(
                    self.bank.pk, period_start=START, period_end=END,
                    statement_balance_cents=100000,
                    evidence_ref=self.evidence.evidence_id,
                    coverage_ranges=[self._coverage()],
                    reviewer=REVIEWER, reason=REASON,
                    expected_digest=preview.snapshot_digest,
                    request_id=request_id)
                outcomes[index] = ("ok", str(review.review_id))
            except (ConfirmationBlockedError, ConfirmationConflictError,
                    ConfirmationStaleError) as exc:
                outcomes[index] = ("refused", type(exc).__name__)
            except Exception as exc:
                outcomes[index] = ("err", f"{type(exc).__name__}: {exc}")
            finally:
                connections["default"].close()

        with mock.patch.object(
                statement_reconciliation_confirmation,
                "preview_statement_reconciliation", preview_under_barrier):
            threads = [threading.Thread(target=worker, args=(i, request_id))
                       for i, request_id in enumerate(request_ids)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        connections["default"].close()
        return outcomes

    def test_two_competing_confirmations_of_one_preview_stand_as_one_review(self):
        outcomes = self._race([uuid.uuid4(), uuid.uuid4()])

        self.assertEqual(StatementReconciliationReview.objects.count(), 1,
                         outcomes)
        self.assertEqual(StatementReconciliation.objects.count(), 1, outcomes)
        standing = StatementReconciliationReview.objects.get()
        oks = [value for status, value in outcomes.values() if status == "ok"]
        self.assertEqual(len(oks), 1, outcomes)
        self.assertEqual(oks[0], str(standing.review_id))
        # The loser wrote against a source row another commit had already
        # moved: SQLite refused that write, and the refusal surfaces as a
        # conflict to retry — never as success, never as a second review,
        # never as an unexpected error.
        refused = [value for status, value in outcomes.values()
                   if status == "refused"]
        self.assertEqual(refused, ["ConfirmationConflictError"], outcomes)
        self.assertEqual([value for status, value in outcomes.values()
                          if status == "err"], [], outcomes)
        self.assertEqual(
            standing.reconciliation.reconciliation_reviews.count(), 1)

    def test_a_competing_exact_replay_resolves_to_the_same_review(self):
        request_id = uuid.uuid4()
        outcomes = self._race([request_id, request_id])

        self.assertEqual(StatementReconciliationReview.objects.count(), 1,
                         outcomes)
        self.assertEqual(StatementReconciliation.objects.count(), 1, outcomes)
        standing = StatementReconciliationReview.objects.get()
        oks = [value for status, value in outcomes.values() if status == "ok"]
        self.assertTrue(oks, f"no confirmation completed: {outcomes}")
        for review_id in oks:
            self.assertEqual(review_id, str(standing.review_id))
        self.assertEqual([value for status, value in outcomes.values()
                          if status == "err"], [], outcomes)
