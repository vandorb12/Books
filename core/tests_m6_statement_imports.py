"""M6-001 (second half): tests for the statement-import staging service.

Covers: preview writes nothing; confirm stores the exact bytes and the
preview facts; downloads return the original bytes byte-for-byte; exact
replay versus a new preview of the same file; altered or expired
confirmation; account and upload validation; preserved parse errors; and a
serialized failure (injected row-write failure, a busy database, a duplicate
request race) that leaves no import visible and deletes only the file that
attempt created.

Everything runs on the isolated test database and the isolated
``DJANGO_DATA_DIR`` document storage inherited from the environment.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from unittest import mock

from django.core import signing
from django.conf import settings
from django.db import OperationalError
from django.test import TestCase

from core import statement_csv, statement_imports
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    ACCOUNT_TYPE_OTHER,
    CURRENCY_USD,
    FinancialAccount,
    StatementImport,
    StatementImportProfile,
    StatementImportRow,
)

GOOD_CSV = (
    b"date,description,amount\n"
    b"2026-11-02,Consulting,150.00\n"
    b"2026-11-03,Card payment,-40.00\n"
)
MAPPING = {
    "date": "date",
    "description": "description",
    "amount": "amount",
    "date_format": "%Y-%m-%d",
    "delimiter": ",",
    "polarity": "positive_is_increase",
}
SPLIT_MAPPING = {
    "date": "date",
    "description": "description",
    "debit": "debit",
    "credit": "credit",
    "date_format": "%m/%d/%Y",
    "delimiter": ";",
    "polarity": "debit_is_increase",
}


def _storage_location() -> str:
    return os.path.join(
        str(settings.DATA_DIR), statement_imports.STORAGE_DIR_NAME)


def _stored_files() -> set:
    location = _storage_location()
    if not os.path.isdir(location):
        return set()
    found = set()
    for _, _, names in os.walk(location):
        for name in names:
            found.add(name)
    return found


class StagingServiceTests(TestCase):
    def setUp(self):
        self.account = FinancialAccount.objects.create(
            name="Business checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership="business", currency=CURRENCY_USD, is_active=True)
        self.card = FinancialAccount.objects.create(
            name="Business card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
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

    # --- preview -----------------------------------------------------------

    def test_preview_is_read_only_including_filesystem(self):
        before_files = _stored_files()
        preview, token = statement_imports.preview_import(
            self.account.pk, MAPPING, GOOD_CSV, "statement.csv", "alex")

        self.assertIsInstance(preview, statement_csv.StatementParsePreview)
        self.assertTrue(preview.ok)
        self.assertEqual(preview.valid_row_count, 2)
        self.assertEqual(preview.error_row_count, 0)
        self.assertEqual(preview.total_delta_cents, 11000)
        self.assertEqual(preview.total_increase_cents, 15000)
        self.assertEqual(preview.total_decrease_cents, 4000)
        self.assertEqual(preview.is_card, False)
        self.assertIsInstance(token, str)

        self.assertEqual(_stored_files(), before_files)
        self.assertEqual(StatementImport.objects.count(), 0)
        self.assertEqual(StatementImportRow.objects.count(), 0)
        self.assertEqual(StatementImportProfile.objects.count(), 0)

    def test_token_binds_request_file_mapping_account_filename_actor(self):
        preview, token = statement_imports.preview_import(
            self.account.pk, MAPPING, GOOD_CSV, "statement.csv", "alex")
        payload = signing.loads(
            token, salt=statement_imports.TOKEN_SALT,
            max_age=statement_imports.TOKEN_MAX_AGE_SECONDS)
        uuid.UUID(payload["rid"])
        self.assertEqual(payload["sha"], hashlib.sha256(GOOD_CSV).hexdigest())
        self.assertEqual(payload["size"], len(GOOD_CSV))
        self.assertEqual(payload["acct"], self.account.pk)
        self.assertEqual(payload["type"], ACCOUNT_TYPE_CHECKING)
        self.assertEqual(payload["cur"], CURRENCY_USD)
        self.assertEqual(payload["own"], "business")
        self.assertEqual(payload["map"], statement_imports.mapping_fingerprint(MAPPING))
        self.assertEqual(payload["name"], "statement.csv")
        self.assertEqual(payload["actor"], "alex")

    def test_preview_neutralizes_paths_and_refuses_unsafe_filenames(self):
        for supplied, expected in (
                (r"C:\Users\Example\Downloads\statement.csv", "statement.csv"),
                ("C:/bank/statement.csv", "statement.csv"),
                ("../evil.csv", "evil.csv"),
                ("sub/dir/../statement.csv", "statement.csv")):
            with self.subTest(supplied=supplied):
                _, token = statement_imports.preview_import(
                    self.account.pk, MAPPING, GOOD_CSV, supplied, "alex")
                payload = signing.loads(
                    token, salt=statement_imports.TOKEN_SALT,
                    max_age=statement_imports.TOKEN_MAX_AGE_SECONDS)
                self.assertEqual(payload["name"], expected)

        for unsafe in ("", "   ", ".", "..", "a..b.csv", "x\ny.csv"):
            with self.subTest(unsafe=unsafe):
                with self.assertRaises(statement_imports.StatementUploadError):
                    statement_imports.preview_import(
                        self.account.pk, MAPPING, GOOD_CSV, unsafe, "alex")
        self.assertEqual(StatementImport.objects.count(), 0)

    def test_account_must_be_active_usd_with_supported_balance_type(self):
        inactive = FinancialAccount.objects.create(
            name="Closed", account_type=ACCOUNT_TYPE_CHECKING,
            ownership="business", currency=CURRENCY_USD, is_active=False)
        eur = FinancialAccount.objects.create(
            name="EUR", account_type=ACCOUNT_TYPE_CHECKING,
            ownership="business", currency="EUR", is_active=True)
        other = FinancialAccount.objects.create(
            name="Odd", account_type=ACCOUNT_TYPE_OTHER,
            ownership="business", currency=CURRENCY_USD, is_active=True)

        for target, label in ((inactive, "inactive"), (eur, "non-USD"),
                              (other, "unsupported balance type")):
            with self.subTest(target=label):
                with self.assertRaises(statement_imports.StatementAccountError):
                    statement_imports.preview_import(
                        target.pk, MAPPING, GOOD_CSV, "statement.csv", "alex")
        with self.assertRaises(statement_imports.StatementAccountError):
            statement_imports.preview_import(
                999999, MAPPING, GOOD_CSV, "statement.csv", "alex")
        self.assertEqual(StatementImportProfile.objects.count(), 0)

    def test_upload_bounds_are_exposed_and_enforced(self):
        cap = statement_imports.MAX_UPLOAD_BYTES
        self.assertGreater(cap, 0)
        self.assertLessEqual(cap, statement_csv.MAX_FILE_BYTES)

        with self.assertRaises(statement_imports.StatementUploadError) as ctx:
            statement_imports.preview_import(
                self.account.pk, MAPPING, b"", "statement.csv", "alex")
        self.assertIn("at least one byte", str(ctx.exception))

        oversized = b"date,description,amount\n" + b"1" * (cap + 1)
        with self.assertRaises(statement_imports.StatementUploadError) as ctx:
            statement_imports.preview_import(
                self.account.pk, MAPPING, oversized, "statement.csv", "alex")
        self.assertIn("too large", str(ctx.exception))
        self.assertEqual(StatementImport.objects.count(), 0)
        self.assertEqual(_stored_files(), self._files_before)

    def test_bad_mapping_is_a_configuration_error(self):
        broken = dict(MAPPING, polarity="debit_is_increase")
        with self.assertRaises(statement_csv.StatementMappingError):
            statement_imports.preview_import(
                self.account.pk, broken, GOOD_CSV, "statement.csv", "alex")
        _, token = statement_imports.preview_import(
            self.account.pk, MAPPING, GOOD_CSV, "statement.csv", "alex")
        with self.assertRaises(statement_csv.StatementMappingError):
            statement_imports.confirm_import(
                self.account.pk, broken, GOOD_CSV, "statement.csv", "alex", token)
        self.assertEqual(StatementImport.objects.count(), 0)

    # --- confirm and download ---------------------------------------------

    def test_confirm_stores_exact_bytes_facts_and_download(self):
        content = (
            "\ufeffdate;description;debit;credit\r\n"
            "11/02/2026;Consulting;150.00;\r\n"
            "11/03/2026;\"Note\nspanning lines\";;40.00\r\n"
        ).encode("utf-8")
        preview, token = statement_imports.preview_import(
            self.card.pk, SPLIT_MAPPING, content, r"C:\bank\statement.csv", "alex")
        self.assertTrue(preview.ok)

        imported = statement_imports.confirm_import(
            self.card.pk, SPLIT_MAPPING, content, "statement.csv", "alex", token)

        self.assertEqual(imported.byte_length, len(content))
        self.assertEqual(imported.file_sha256, hashlib.sha256(content).hexdigest())
        self.assertEqual(imported.original_filename, "statement.csv")
        self.assertEqual(imported.actor, "alex")
        self.assertEqual(imported.header, list(preview.header))
        self.assertEqual(imported.file_errors, [])
        self.assertFalse(imported.storage_key.startswith("statement"))
        self.assertTrue(imported.storage_key.endswith(".csv"))
        self.assertNotIn("/", imported.storage_key)
        self.assertNotIn("\\", imported.storage_key)

        profile = imported.profile
        self.assertEqual(profile.account_id, self.card.pk)
        self.assertEqual(profile.mapping_hash,
                         statement_imports.mapping_fingerprint(SPLIT_MAPPING))

        rows = list(imported.rows.order_by("ordinal"))
        self.assertEqual(len(rows), 2)
        self.assertEqual([row.amount_cents for row in rows], [15000, -4000])
        self.assertEqual(rows[1].line_end - rows[1].line_start, 1)
        self.assertEqual(rows[1].errors, [])

        handle = statement_imports.open_original(imported)
        try:
            self.assertEqual(handle.read(), content)
        finally:
            handle.close()
        path = os.path.join(_storage_location(), imported.storage_key)
        with open(path, "rb") as handle:
            self.assertEqual(handle.read(), content)

    def test_profile_is_reused_per_account_and_mapping_version(self):
        first = self._confirm(MAPPING, GOOD_CSV, "one.csv")
        second = self._confirm(MAPPING, GOOD_CSV, "two.csv")
        self.assertEqual(first.profile_id, second.profile_id)
        self.assertEqual(StatementImportProfile.objects.count(), 1)

        changed = dict(MAPPING, polarity="positive_is_decrease")
        third = self._confirm(changed, GOOD_CSV, "three.csv")
        self.assertNotEqual(third.profile_id, first.profile_id)
        first.refresh_from_db()
        self.assertEqual(first.profile.mapping_hash,
                         statement_imports.mapping_fingerprint(MAPPING))
        self.assertEqual(StatementImportProfile.objects.count(), 2)

        other_account = FinancialAccount.objects.create(
            name="Other checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership="business", currency=CURRENCY_USD, is_active=True)
        preview, token = statement_imports.preview_import(
            other_account.pk, MAPPING, GOOD_CSV, "four.csv", "alex")
        fourth = statement_imports.confirm_import(
            other_account.pk, MAPPING, GOOD_CSV, "four.csv", "alex", token)
        self.assertNotEqual(fourth.profile_id, first.profile_id)
        self.assertEqual(StatementImportProfile.objects.count(), 3)

    def test_tab_delimiter_survives_the_profile_round_trip(self):
        tab_mapping = dict(MAPPING, delimiter="\t")
        tab_content = (
            b"date\tdescription\tamount\n"
            b"2026-11-02\tConsulting\t150.00\n"
            b"2026-11-03\tCard payment\t-40.00\n"
        )
        # A tab-delimited mapping must not share a fingerprint with one
        # whose delimiter is missing entirely.
        self.assertNotEqual(
            statement_imports.mapping_fingerprint(tab_mapping),
            statement_imports.mapping_fingerprint(
                {k: v for k, v in MAPPING.items() if k != "delimiter"}))

        imported = self._confirm(tab_mapping, tab_content, "tab.csv")
        profile = imported.profile
        self.assertEqual(profile.mapping["delimiter"], "\t")
        self.assertEqual(profile.mapping_hash,
                         statement_imports.mapping_fingerprint(profile.mapping))

        # The stored profile mapping is the same validated effective
        # mapping the parse used: re-parsing the downloaded original with
        # it reproduces the same facts.
        handle = statement_imports.open_original(imported)
        try:
            content = handle.read()
        finally:
            handle.close()
        replay = statement_csv.parse_statement_csv(
            content, profile.mapping, is_card=False)
        self.assertTrue(replay.ok)
        self.assertEqual(replay.delimiter, "\t")
        self.assertEqual([r.amount_delta_cents for r in replay.rows],
                         [15000, -4000])

    def test_confirm_parses_with_the_canonical_mapping_it_fingerprinted(self):
        padded = dict(MAPPING, date="  date  ", description="description ")
        imported = self._confirm(padded, GOOD_CSV, "padded.csv")
        self.assertEqual(imported.profile.mapping, MAPPING)
        self.assertEqual(imported.profile.mapping_hash,
                         statement_imports.mapping_fingerprint(MAPPING))
        self.assertEqual(StatementImportProfile.objects.count(), 1)
        self.assertEqual(imported.rows.count(), 2)
        self.assertEqual([row.amount_cents for row in imported.rows.order_by("ordinal")],
                         [15000, -4000])

    # --- replay versus re-upload ------------------------------------------

    def test_exact_replay_returns_the_original_import(self):
        preview, token = statement_imports.preview_import(
            self.account.pk, MAPPING, GOOD_CSV, "statement.csv", "alex")
        original = statement_imports.confirm_import(
            self.account.pk, MAPPING, GOOD_CSV, "statement.csv", "alex", token)

        # Unrelated imports in the repository must not change the answer.
        self._confirm(MAPPING, b"date,description,amount\n2026-11-05,Other,5.00\n",
                      "other.csv")
        self._confirm(SPLIT_MAPPING,
                      b"date;description;debit;credit\n11/05/2026;Other;5.00;\n",
                      "other-card.csv")

        replayed = statement_imports.confirm_import(
            self.account.pk, MAPPING, GOOD_CSV, "statement.csv", "alex", token)
        self.assertEqual(replayed.pk, original.pk)
        self.assertEqual(StatementImport.objects.filter(
            request_id=original.request_id).count(), 1)

    def test_new_preview_of_the_same_file_stages_a_new_upload(self):
        first = self._confirm(MAPPING, GOOD_CSV, "statement.csv")
        files_after_first = _stored_files()
        self.assertEqual(len(files_after_first), 1)

        second = self._confirm(MAPPING, GOOD_CSV, "statement.csv")
        self.assertNotEqual(second.pk, first.pk)
        self.assertNotEqual(second.request_id, first.request_id)
        self.assertNotEqual(second.storage_key, first.storage_key)
        self.assertEqual(StatementImport.objects.count(), 2)
        self.assertEqual(_stored_files() - files_after_first, {second.storage_key})
        self.assertEqual(StatementImportProfile.objects.count(), 1)

        for imported in (first, second):
            handle = statement_imports.open_original(imported)
            try:
                self.assertEqual(handle.read(), GOOD_CSV)
            finally:
                handle.close()

    def test_reused_request_id_for_different_facts_is_refused(self):
        _, other_token = statement_imports.preview_import(
            self.account.pk, MAPPING,
            b"date,description,amount\n2026-11-05,Different,9.00\n",
            "statement.csv", "alex")
        taken = self._confirm(MAPPING, GOOD_CSV, "statement.csv")
        files_after_taken = _stored_files()
        with mock.patch.object(
                statement_imports, "_existing_import",
                side_effect=[taken]) as patched:
            with self.assertRaises(statement_imports.StatementImportConflict):
                statement_imports.confirm_import(
                    self.account.pk, MAPPING,
                    b"date,description,amount\n2026-11-05,Different,9.00\n",
                    "statement.csv", "alex", other_token)
            self.assertEqual(patched.call_count, 1)
        self.assertEqual(StatementImport.objects.count(), 1)
        self.assertEqual(_stored_files(), files_after_taken)

    # --- altered or stale confirmation ------------------------------------

    def test_altered_confirmation_is_rejected(self):
        preview, token = statement_imports.preview_import(
            self.account.pk, MAPPING, GOOD_CSV, "statement.csv", "alex")
        altered_content = GOOD_CSV + b"2026-11-04,Added,1.00\n"
        cases = [
            ("altered content", dict(content=altered_content)),
            ("altered mapping", dict(mapping=dict(MAPPING, polarity="positive_is_decrease"))),
            ("altered filename", dict(filename="renamed.csv")),
            ("altered actor", dict(actor="someone-else")),
            ("other account", dict(account_id=self.card.pk)),
        ]
        for label, override in cases:
            with self.subTest(case=label):
                arguments = dict(
                    account_id=self.account.pk, mapping=MAPPING,
                    content=GOOD_CSV, filename="statement.csv", actor="alex")
                arguments.update(override)
                with self.assertRaises(statement_imports.StatementTokenError):
                    statement_imports.confirm_import(*arguments.values(), token)

        with self.subTest(case="tampered token"):
            with self.assertRaises(statement_imports.StatementTokenError):
                statement_imports.confirm_import(
                    self.account.pk, MAPPING, GOOD_CSV, "statement.csv", "alex",
                    "x" + token)
        with self.subTest(case="missing token"):
            with self.assertRaises(statement_imports.StatementTokenError):
                statement_imports.confirm_import(
                    self.account.pk, MAPPING, GOOD_CSV, "statement.csv", "alex",
                    "")

        self.assertEqual(StatementImport.objects.count(), 0)
        self.assertEqual(_stored_files(), self._files_before)

    def test_expired_preview_is_rejected(self):
        _, token = statement_imports.preview_import(
            self.account.pk, MAPPING, GOOD_CSV, "statement.csv", "alex")
        with mock.patch.object(statement_imports, "TOKEN_MAX_AGE_SECONDS", -1):
            with self.assertRaises(statement_imports.StatementTokenError) as ctx:
                statement_imports.confirm_import(
                    self.account.pk, MAPPING, GOOD_CSV, "statement.csv", "alex",
                    token)
        self.assertIn("expired", str(ctx.exception))
        self.assertEqual(StatementImport.objects.count(), 0)

    def test_account_changed_after_preview_is_stale(self):
        _, token = statement_imports.preview_import(
            self.account.pk, MAPPING, GOOD_CSV, "statement.csv", "alex")
        self.account.is_active = False
        self.account.save()
        with self.assertRaises(statement_imports.StatementAccountError):
            statement_imports.confirm_import(
                self.account.pk, MAPPING, GOOD_CSV, "statement.csv", "alex", token)
        self.assertEqual(StatementImport.objects.count(), 0)

    def test_account_ownership_changed_after_preview_is_stale(self):
        _, token = statement_imports.preview_import(
            self.account.pk, MAPPING, GOOD_CSV, "statement.csv", "alex")
        self.account.ownership = "personal"
        self.account.save()
        with self.assertRaises(statement_imports.StatementTokenError) as ctx:
            statement_imports.confirm_import(
                self.account.pk, MAPPING, GOOD_CSV, "statement.csv", "alex", token)
        self.assertIn("ownership", str(ctx.exception))
        self.assertEqual(StatementImport.objects.count(), 0)
        self.assertEqual(_stored_files(), self._files_before)

    # --- preserved parse evidence -----------------------------------------

    def test_parse_errors_are_recorded_not_hidden(self):
        content = (
            b"date,description,amount\n"
            b"2026-11-02,Consulting,150.00\n"
            b"11/02/2026,Bad date,20.00\n"
            b",,\n"
        )
        preview, token = statement_imports.preview_import(
            self.account.pk, MAPPING, content, "statement.csv", "alex")
        self.assertFalse(preview.ok)
        self.assertEqual(preview.valid_row_count, 1)
        self.assertEqual(preview.error_row_count, 2)

        imported = statement_imports.confirm_import(
            self.account.pk, MAPPING, content, "statement.csv", "alex", token)
        self.assertEqual(imported.byte_length, len(content))
        self.assertEqual(imported.file_errors, [])
        rows = list(imported.rows.order_by("ordinal"))
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0].errors, [])
        self.assertTrue(any("invalid date" in error for error in rows[1].errors))
        self.assertTrue(any("no values" in error for error in rows[2].errors))
        self.assertIsNone(rows[1].statement_date)
        self.assertIsNone(rows[2].amount_cents)
        self.assertEqual(rows[1].raw_fields,
                         ["11/02/2026", "Bad date", "20.00"])
        handle = statement_imports.open_original(imported)
        try:
            self.assertEqual(handle.read(), content)
        finally:
            handle.close()

    def test_header_only_file_is_recorded_as_not_coverage(self):
        content = b"date,description,amount\n"
        preview, token = statement_imports.preview_import(
            self.account.pk, MAPPING, content, "empty.csv", "alex")
        self.assertFalse(preview.ok)
        self.assertTrue(preview.file_errors)

        imported = statement_imports.confirm_import(
            self.account.pk, MAPPING, content, "empty.csv", "alex", token)
        self.assertEqual(imported.file_errors, list(preview.file_errors))
        self.assertIn("no data rows", " ".join(imported.file_errors))
        self.assertEqual(imported.rows.count(), 0)
        self.assertEqual(imported.byte_length, len(content))

    # --- failure behaviour -------------------------------------------------

    def test_row_write_failure_rolls_back_and_removes_only_its_file(self):
        kept = self._confirm(MAPPING, GOOD_CSV, "kept.csv")
        files_before = _stored_files()
        self.assertIn(kept.storage_key, files_before)

        def injected_failure(*args, **kwargs):
            raise RuntimeError("injected row write failure")

        preview, token = statement_imports.preview_import(
            self.account.pk, MAPPING, GOOD_CSV, "attempt.csv", "alex")
        with mock.patch.object(statement_imports, "_store_rows",
                               side_effect=injected_failure):
            with self.assertRaises(RuntimeError):
                statement_imports.confirm_import(
                    self.account.pk, MAPPING, GOOD_CSV, "attempt.csv", "alex",
                    token)

        self.assertEqual(StatementImport.objects.count(), 1)
        self.assertEqual(StatementImportRow.objects.count(), kept.rows.count())
        self.assertEqual(_stored_files(), files_before)
        handle = statement_imports.open_original(kept)
        try:
            self.assertEqual(handle.read(), GOOD_CSV)
        finally:
            handle.close()

    def test_partial_file_write_failure_leaves_nothing_behind(self):
        files_before = _stored_files()
        _, token = statement_imports.preview_import(
            self.account.pk, MAPPING, GOOD_CSV, "partial.csv", "alex")
        with mock.patch.object(statement_imports.os, "fsync",
                               side_effect=OSError("injected write failure")):
            with self.assertRaises(statement_imports.StatementStorageError) as ctx:
                statement_imports.confirm_import(
                    self.account.pk, MAPPING, GOOD_CSV, "partial.csv", "alex",
                    token)
        self.assertIn("write failed", str(ctx.exception))
        self.assertEqual(StatementImport.objects.count(), 0)
        self.assertEqual(StatementImportRow.objects.count(), 0)
        # No partial file survives the failed write.
        self.assertEqual(_stored_files(), files_before)

    def test_busy_database_is_reported_as_retryable_conflict(self):
        files_before = _stored_files()
        preview, token = statement_imports.preview_import(
            self.account.pk, MAPPING, GOOD_CSV, "busy.csv", "alex")
        with mock.patch.object(
                statement_imports, "_store_rows",
                side_effect=OperationalError("database is locked")):
            with self.assertRaises(statement_imports.StatementImportConflict):
                statement_imports.confirm_import(
                    self.account.pk, MAPPING, GOOD_CSV, "busy.csv", "alex", token)
        self.assertEqual(StatementImport.objects.count(), 0)
        self.assertEqual(StatementImportProfile.objects.count(), 0)
        self.assertEqual(_stored_files(), files_before)

        # An unrelated database error is not relabelled as busy.
        with mock.patch.object(
                statement_imports, "_store_rows",
                side_effect=OperationalError("no such table: unexpected")):
            with self.assertRaises(OperationalError):
                statement_imports.confirm_import(
                    self.account.pk, MAPPING, GOOD_CSV, "busy.csv", "alex", token)
        self.assertEqual(StatementImport.objects.count(), 0)
        self.assertEqual(_stored_files(), files_before)

    def test_duplicate_request_race_replays_the_winning_import(self):
        _, token = statement_imports.preview_import(
            self.account.pk, MAPPING, GOOD_CSV, "race.csv", "alex")
        won = statement_imports.confirm_import(
            self.account.pk, MAPPING, GOOD_CSV, "race.csv", "alex", token)
        files_before = _stored_files()
        self.assertIn(won.storage_key, files_before)

        # The winning confirmation lands between the pre-check and the
        # INSERT: the pre-check sees nothing, the unique request id raises
        # IntegrityError, and the retry reads back the winner.
        real_lookup = statement_imports._existing_import
        seen = []

        def racing_lookup(request_id):
            seen.append(request_id)
            if len(seen) == 1:
                return None
            return real_lookup(request_id)

        with mock.patch.object(statement_imports, "_existing_import",
                               side_effect=racing_lookup):
            replayed = statement_imports.confirm_import(
                self.account.pk, MAPPING, GOOD_CSV, "race.csv", "alex", token)
        self.assertEqual(len(seen), 2)
        self.assertEqual(replayed.pk, won.pk)
        self.assertEqual(StatementImport.objects.count(), 1)
        self.assertEqual(StatementImportRow.objects.count(), won.rows.count())
        self.assertEqual(_stored_files(), files_before)

    # --- download safety ---------------------------------------------------

    def test_open_original_refuses_unsafe_or_missing_recorded_paths(self):
        profile = StatementImportProfile.objects.create(
            account=self.account, mapping=MAPPING,
            mapping_hash=statement_imports.mapping_fingerprint(MAPPING))
        for bad_key in ("../escape.csv", "..\\escape.csv", "/etc/passwd",
                        "C:/Windows/win.ini", "sub\\..\\x.csv", "", "x" * 300):
            with self.subTest(key=bad_key):
                imported = StatementImport.objects.create(
                    request_id=uuid.uuid4(), profile=profile,
                    storage_key=bad_key, original_filename="statement.csv",
                    file_sha256=hashlib.sha256(GOOD_CSV).hexdigest(),
                    byte_length=len(GOOD_CSV), header=[], file_errors=[],
                    actor="alex")
                with self.assertRaises(statement_imports.StatementStorageError):
                    statement_imports.open_original(imported)

        missing = StatementImport.objects.create(
            request_id=uuid.uuid4(), profile=profile,
            storage_key="0" * 32 + "-" + "1" * 32 + ".csv",
            original_filename="statement.csv",
            file_sha256=hashlib.sha256(GOOD_CSV).hexdigest(),
            byte_length=len(GOOD_CSV), header=[], file_errors=[], actor="alex")
        with self.assertRaises(statement_imports.StatementStorageError) as ctx:
            statement_imports.open_original(missing)
        self.assertIn("missing", str(ctx.exception))

    # --- helpers -----------------------------------------------------------

    def _confirm(self, mapping, content, filename, account=None, actor="alex"):
        account = account or self.account
        _, token = statement_imports.preview_import(
            account.pk, mapping, content, filename, actor)
        return statement_imports.confirm_import(
            account.pk, mapping, content, filename, actor, token)
