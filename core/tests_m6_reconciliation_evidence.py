"""M6-005 (checkpoint 2a): tests for protected statement-evidence capture.

Covers: a capture stores the exact PDF bytes and the immutable identity row;
distinct accounts keep their own evidence for the same file while one account
can never preserve the same file twice; an exact retry replays and a changed
retry under the same request id is refused; invalid accounts, uploads,
filenames and actors are refused before anything is written; a file write
failure leaves no evidence row visible and no partial file behind; the
preserved bytes open byte-for-byte through the stored safe key and a tampered
key or missing file is refused; evidence is immutable; and nothing here
touches the ledger, a reconciliation, an import or a movement.

Everything runs on the isolated test database and the isolated
``DJANGO_DATA_DIR`` document storage inherited from the environment.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from unittest import mock

from django.conf import settings
from django.db import OperationalError
from django.test import TestCase

from core import statement_reconciliation, statement_reconciliation_evidence
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    ACCOUNT_TYPE_OTHER,
    CURRENCY_USD,
    FinancialAccount,
    JournalEntry,
    JournalLine,
    PostingRecord,
    StatementEvidenceImmutableError,
    StatementImport,
    StatementMovement,
    StatementReconciliation,
    StatementReconciliationEvidence,
)

SAMPLE_PDF = b"%PDF-1.7 synthetic M6-005 statement evidence\n%%EOF\n"
SAMPLE_PDF_CARD = b"%PDF-1.7 synthetic M6-005 card statement\n%%EOF\n"


def _storage_location() -> str:
    return os.path.join(
        str(settings.DATA_DIR),
        statement_reconciliation_evidence.STORAGE_DIR_NAME)


def _stored_files() -> set:
    location = _storage_location()
    if not os.path.isdir(location):
        return set()
    found = set()
    for _, _, names in os.walk(location):
        for name in names:
            found.add(name)
    return found


def _read_stored(evidence) -> bytes:
    handle = statement_reconciliation_evidence.open_original(evidence)
    try:
        return handle.read()
    finally:
        handle.close()


class EvidenceCaptureTests(TestCase):
    def setUp(self):
        self.account = FinancialAccount.objects.create(
            name="Business checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership="business", currency=CURRENCY_USD, is_active=True)
        self.card = FinancialAccount.objects.create(
            name="Business card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership="business", currency=CURRENCY_USD, is_active=True)
        self.inactive = FinancialAccount.objects.create(
            name="Closed account", account_type=ACCOUNT_TYPE_CHECKING,
            ownership="business", currency=CURRENCY_USD, is_active=False)
        self.other = FinancialAccount.objects.create(
            name="Brokerage", account_type=ACCOUNT_TYPE_OTHER,
            ownership="business", currency=CURRENCY_USD, is_active=True)
        self._files_before = _stored_files()

    def tearDown(self):
        # Only remove files this test created; anything already in the
        # isolated document store is left alone.
        location = _storage_location()
        for name in _stored_files() - self._files_before:
            path = os.path.join(location, name)
            if os.path.isfile(path):
                os.remove(path)

    # --- capture ------------------------------------------------------------

    def test_capture_stores_exact_bytes_and_immutable_identity(self):
        evidence = statement_reconciliation_evidence.capture_statement_evidence(
            self.account.pk, SAMPLE_PDF, r"C:\statements\Nov 2026.pdf", "alex")

        self.assertIsInstance(evidence, StatementReconciliationEvidence)
        uuid.UUID(str(evidence.evidence_id))  # stable UUID identity
        self.assertEqual(evidence.account_id, self.account.pk)
        self.assertEqual(evidence.file_sha256,
                         hashlib.sha256(SAMPLE_PDF).hexdigest())
        self.assertEqual(evidence.byte_length, len(SAMPLE_PDF))
        self.assertEqual(evidence.original_filename, "Nov 2026.pdf")  # sanitized
        self.assertEqual(evidence.actor, "alex")
        key = evidence.storage_key
        self.assertTrue(key.endswith(".pdf"))
        self.assertNotIn("Nov", key)  # the key is never derived from the name
        self.assertNotIn("/", key)
        self.assertNotIn("\\", key)

        # The stored file is byte-for-byte the captured original.
        self.assertEqual(_read_stored(evidence), SAMPLE_PDF)
        path = os.path.join(_storage_location(), key)
        self.assertEqual(os.path.getsize(path), len(SAMPLE_PDF))
        self.assertEqual(StatementReconciliationEvidence.objects.count(), 1)

    def test_distinct_accounts_keep_their_own_evidence(self):
        checking = statement_reconciliation_evidence.capture_statement_evidence(
            self.account.pk, SAMPLE_PDF, "statement.pdf", "alex")
        card = statement_reconciliation_evidence.capture_statement_evidence(
            self.card.pk, SAMPLE_PDF, "statement.pdf", "alex")

        # Same bytes, two accounts: two separate account-scoped rows and two
        # separate files. This is how a shared statement covers each account.
        self.assertNotEqual(checking.pk, card.pk)
        self.assertNotEqual(checking.evidence_id, card.evidence_id)
        self.assertNotEqual(checking.storage_key, card.storage_key)
        self.assertEqual(checking.file_sha256, card.file_sha256)
        self.assertEqual(_read_stored(checking), SAMPLE_PDF)
        self.assertEqual(_read_stored(card), SAMPLE_PDF)
        self.assertEqual(_stored_files(), self._files_before | {
            checking.storage_key, card.storage_key})

    def test_same_account_same_bytes_fresh_request_refused_as_duplicate(self):
        first = statement_reconciliation_evidence.capture_statement_evidence(
            self.account.pk, SAMPLE_PDF, "statement.pdf", "alex")
        files_before = _stored_files()

        with self.assertRaises(
                statement_reconciliation_evidence.StatementEvidenceConflict):
            statement_reconciliation_evidence.capture_statement_evidence(
                self.account.pk, SAMPLE_PDF, "renamed.pdf", "alex")

        self.assertEqual(StatementReconciliationEvidence.objects.count(), 1)
        self.assertEqual(_stored_files(), files_before)
        self.assertEqual(_read_stored(first), SAMPLE_PDF)

    def test_retry_replays_and_changed_retry_refused(self):
        request_id = uuid.uuid4()
        first = statement_reconciliation_evidence.capture_statement_evidence(
            self.account.pk, SAMPLE_PDF, "statement.pdf", "alex",
            request_id=request_id)
        files_before = _stored_files()

        replay = statement_reconciliation_evidence.capture_statement_evidence(
            self.account.pk, SAMPLE_PDF, "statement.pdf", "alex",
            request_id=request_id)
        self.assertEqual(replay.pk, first.pk)
        self.assertEqual(replay.evidence_id, first.evidence_id)
        self.assertEqual(StatementReconciliationEvidence.objects.count(), 1)
        self.assertEqual(_stored_files(), files_before)

        # The same request id with different facts is a refusal, not an
        # overwrite and not a second file.
        with self.assertRaises(
                statement_reconciliation_evidence.StatementEvidenceConflict):
            statement_reconciliation_evidence.capture_statement_evidence(
                self.account.pk, SAMPLE_PDF_CARD, "other.pdf", "alex",
                request_id=request_id)
        self.assertEqual(StatementReconciliationEvidence.objects.count(), 1)
        self.assertEqual(_stored_files(), files_before)
        self.assertEqual(_read_stored(first), SAMPLE_PDF)

    def test_invalid_inputs_refused_before_anything_is_written(self):
        bad_cases = [
            ("empty bytes", self.account.pk, b"", "statement.pdf", "alex"),
            ("text not bytes", self.account.pk, "%PDF-1.7 text", "statement.pdf",
             "alex"),
            ("not a PDF", self.account.pk, b"date,description,amount\n",
             "statement.csv", "alex"),
            ("oversized", self.account.pk,
             b"%PDF-" + b"x" * statement_reconciliation_evidence.MAX_EVIDENCE_BYTES,
             "huge.pdf", "alex"),
            ("no .pdf name", self.account.pk, SAMPLE_PDF, "statement", "alex"),
            ("parent-relative name", self.account.pk, SAMPLE_PDF, "..secret.pdf",
             "alex"),
            ("empty name", self.account.pk, SAMPLE_PDF, "   ", "alex"),
            ("control characters", self.account.pk, SAMPLE_PDF, "bad\x01name.pdf",
             "alex"),
            ("blank actor", self.account.pk, SAMPLE_PDF, "statement.pdf", "  "),
            ("missing account", 999_999, SAMPLE_PDF, "statement.pdf", "alex"),
            ("inactive account", self.inactive.pk, SAMPLE_PDF, "statement.pdf",
             "alex"),
            ("unsupported account type", self.other.pk, SAMPLE_PDF,
             "statement.pdf", "alex"),
        ]
        for label, account_id, content, name, actor in bad_cases:
            with self.subTest(label):
                with self.assertRaises(
                        statement_reconciliation_evidence.StatementEvidenceError):
                    statement_reconciliation_evidence.capture_statement_evidence(
                        account_id, content, name, actor)
                self.assertEqual(
                    StatementReconciliationEvidence.objects.count(), 0)
                self.assertEqual(_stored_files(), self._files_before)

        # A malformed request id is refused too.
        with self.assertRaises(
                statement_reconciliation_evidence.StatementEvidenceUploadError):
            statement_reconciliation_evidence.capture_statement_evidence(
                self.account.pk, SAMPLE_PDF, "statement.pdf", "alex",
                request_id="not-a-uuid")
        self.assertEqual(StatementReconciliationEvidence.objects.count(), 0)
        self.assertEqual(_stored_files(), self._files_before)

    # --- failure behaviour ---------------------------------------------------

    def test_partial_file_write_failure_leaves_no_row_and_no_file(self):
        with mock.patch.object(
                statement_reconciliation_evidence.os, "fsync",
                side_effect=OSError("injected write failure")):
            with self.assertRaises(
                    statement_reconciliation_evidence
                    .StatementEvidenceStorageError) as ctx:
                statement_reconciliation_evidence.capture_statement_evidence(
                    self.account.pk, SAMPLE_PDF, "partial.pdf", "alex")
        self.assertIn("write failed", str(ctx.exception))
        # No evidence row is visible and no partial file survives.
        self.assertEqual(StatementReconciliationEvidence.objects.count(), 0)
        self.assertEqual(_stored_files(), self._files_before)

    def test_write_failure_after_row_keeps_nothing_behind(self):
        def injected_failure(*args, **kwargs):
            raise RuntimeError("injected evidence file write failure")

        with mock.patch.object(
                statement_reconciliation_evidence, "_write_evidence_bytes",
                side_effect=injected_failure):
            with self.assertRaises(RuntimeError):
                statement_reconciliation_evidence.capture_statement_evidence(
                    self.account.pk, SAMPLE_PDF, "attempt.pdf", "alex")

        # The row created before the failed write rolled back with it.
        self.assertEqual(StatementReconciliationEvidence.objects.count(), 0)
        self.assertEqual(_stored_files(), self._files_before)

    def test_busy_database_is_reported_as_retryable_conflict(self):
        with mock.patch.object(
                StatementReconciliationEvidence.objects, "create",
                side_effect=OperationalError("database is locked")):
            with self.assertRaises(
                    statement_reconciliation_evidence.StatementEvidenceConflict):
                statement_reconciliation_evidence.capture_statement_evidence(
                    self.account.pk, SAMPLE_PDF, "busy.pdf", "alex")
        self.assertEqual(StatementReconciliationEvidence.objects.count(), 0)
        self.assertEqual(_stored_files(), self._files_before)

        # An unrelated database error is not relabelled as busy.
        with mock.patch.object(
                StatementReconciliationEvidence.objects, "create",
                side_effect=OperationalError("no such table: unexpected")):
            with self.assertRaises(OperationalError):
                statement_reconciliation_evidence.capture_statement_evidence(
                    self.account.pk, SAMPLE_PDF, "busy.pdf", "alex")
        self.assertEqual(StatementReconciliationEvidence.objects.count(), 0)
        self.assertEqual(_stored_files(), self._files_before)

    # --- opening the preserved original ---------------------------------------

    def test_open_original_refuses_tampered_keys_and_missing_files(self):
        evidence = statement_reconciliation_evidence.capture_statement_evidence(
            self.account.pk, SAMPLE_PDF, "statement.pdf", "alex")
        self.assertEqual(_read_stored(evidence), SAMPLE_PDF)

        for bad_key in ("..\\evil.pdf", "../evil.pdf", "/etc/passwd",
                        "C:\\Windows\\evil.pdf", "sub/dir/statement.pdf", ""):
            with self.subTest(bad_key):
                tampered = StatementReconciliationEvidence.objects.get(
                    pk=evidence.pk)
                tampered.storage_key = bad_key  # in-memory probe only
                with self.assertRaises(
                        statement_reconciliation_evidence
                        .StatementEvidenceStorageError):
                    statement_reconciliation_evidence.open_original(tampered)

        # A missing file is a storage error, not a silent empty read. The row
        # stays; the storage failure is what the coverage checks report.
        path = os.path.join(_storage_location(), evidence.storage_key)
        os.remove(path)
        with self.assertRaises(
                statement_reconciliation_evidence.StatementEvidenceStorageError):
            statement_reconciliation_evidence.open_original(evidence)

    def test_evidence_is_immutable(self):
        evidence = statement_reconciliation_evidence.capture_statement_evidence(
            self.account.pk, SAMPLE_PDF, "statement.pdf", "alex")

        evidence.original_filename = "rewritten.pdf"
        with self.assertRaises(StatementEvidenceImmutableError):
            evidence.save()
        stored = StatementReconciliationEvidence.objects.get(pk=evidence.pk)
        self.assertEqual(stored.original_filename, "statement.pdf")
        self.assertEqual(StatementReconciliationEvidence.objects.count(), 1)
        with self.assertRaises(StatementEvidenceImmutableError):
            evidence.delete()
        self.assertEqual(StatementReconciliationEvidence.objects.count(), 1)
        # The refused bulk delete rolls back its own savepoint, so it runs
        # last: nothing after it needs the transaction.
        with self.assertRaises(StatementEvidenceImmutableError):
            StatementReconciliationEvidence.objects.filter(
                pk=evidence.pk).delete()

    # --- what the later preview/confirmation will cite -------------------------

    def test_evidence_identity_matches_the_preview_evidence_contract(self):
        evidence = statement_reconciliation_evidence.capture_statement_evidence(
            self.card.pk, SAMPLE_PDF_CARD, "Card Nov 2026.pdf", "alex")

        identity = statement_reconciliation_evidence.evidence_identity(evidence)
        self.assertEqual(identity["kind"],
                         statement_reconciliation_evidence.EVIDENCE_KIND)
        self.assertEqual(identity["ref"], str(evidence.evidence_id))
        self.assertEqual(identity["label"], "Card Nov 2026.pdf")

        # The preview's evidence validator accepts exactly this identity, so
        # the checkpoint-2 confirmation can bind to it — including for a valid
        # zero-activity month, where the statement file is the only coverage.
        cleaned = statement_reconciliation._normalize_statement_evidence(
            identity)
        self.assertEqual(cleaned, identity)

    def test_capture_touches_no_ledger_or_operational_record(self):
        counts_before = {
            "journal_entries": JournalEntry.objects.count(),
            "journal_lines": JournalLine.objects.count(),
            "postings": PostingRecord.objects.count(),
            "reconciliations": StatementReconciliation.objects.count(),
            "imports": StatementImport.objects.count(),
            "movements": StatementMovement.objects.count(),
        }
        statement_reconciliation_evidence.capture_statement_evidence(
            self.account.pk, SAMPLE_PDF, "statement.pdf", "alex")
        statement_reconciliation_evidence.capture_statement_evidence(
            self.card.pk, SAMPLE_PDF_CARD, "card.pdf", "alex")

        counts_after = {
            "journal_entries": JournalEntry.objects.count(),
            "journal_lines": JournalLine.objects.count(),
            "postings": PostingRecord.objects.count(),
            "reconciliations": StatementReconciliation.objects.count(),
            "imports": StatementImport.objects.count(),
            "movements": StatementMovement.objects.count(),
        }
        self.assertEqual(counts_after, counts_before)

        # Protected storage lives under DATA_DIR only. The project defines no
        # media storage at all, so evidence can never be served as public
        # media: the evidence prefix sits under the private data root and
        # nothing else.
        evidence_location = _storage_location()
        self.assertTrue(os.path.isdir(evidence_location))
        self.assertTrue(os.path.realpath(evidence_location).startswith(
            os.path.realpath(str(settings.DATA_DIR))))
        self.assertFalse(str(getattr(settings, "MEDIA_ROOT", "")).strip())
