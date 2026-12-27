"""M6-001: authenticated statement-import route tests.

Covers: GET and the preview POST write nothing; the explicit confirm POST
records exactly one import (an exact replay stays one) and the download
returns the preserved original byte-for-byte; anonymous requests are
refused on every statement route; altered or stale confirm payloads are
refused; state errors (an account that went inactive, a saved mapping
belonging to another account) are refused without writes; CSRF-less POSTs
are refused; and no journal entry, journal line, posting record, or
expense capture is created anywhere in the flow.

Everything runs on the isolated test database and the isolated
``DJANGO_DATA_DIR`` document storage inherited from the environment.
"""

from __future__ import annotations

import os
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from core import statement_imports
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    CURRENCY_USD,
    ExpenseCapture,
    FinancialAccount,
    JournalEntry,
    JournalLine,
    PostingRecord,
    StatementImport,
    StatementImportProfile,
    StatementImportRow,
)

GOOD_CSV = (
    b"date,description,amount\n"
    b"2026-11-02,Consulting,150.00\n"
    b"2026-11-03,Card payment,-40.00\n"
)
TAB_CSV = (
    b"date\tdescription\tamount\n"
    b"2026-11-02\tConsulting\t150.00\n"
    b"2026-11-03\tCard payment\t-40.00\n"
)
MAPPING = {
    "date": "date",
    "description": "description",
    "amount": "amount",
    "date_format": "%Y-%m-%d",
    "delimiter": ",",
    "polarity": "positive_is_increase",
}


def _form_data(account, profile="", delimiter="comma"):
    return {
        "account": str(account.pk),
        "profile": str(profile),
        "date_column": "date",
        "description_column": "description",
        "date_format": "%Y-%m-%d",
        "delimiter": delimiter,
        "amount_mode": "signed",
        "amount_column": "amount",
        "debit_column": "",
        "credit_column": "",
        "polarity": "positive_is_increase",
        "external_id_column": "",
        "currency_column": "",
    }


def _upload(name="statement.csv", content=GOOD_CSV):
    return SimpleUploadedFile(name, content, content_type="text/csv")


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


class StatementRouteTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="alex", password="pw-12345")
        self.account = FinancialAccount.objects.create(
            name="Business checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership="business", currency=CURRENCY_USD, is_active=True)
        self.card = FinancialAccount.objects.create(
            name="Business card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership="business", currency=CURRENCY_USD, is_active=True)
        self.client.force_login(self.user)
        self._files_before = _stored_files()

    def tearDown(self):
        location = _storage_location()
        for name in _stored_files() - self._files_before:
            path = os.path.join(location, name)
            if os.path.isfile(path):
                os.remove(path)

    # --- helpers -----------------------------------------------------------

    def _preview(self, account=None, content=GOOD_CSV, name="statement.csv",
                 delimiter="comma"):
        account = account or self.account
        response = self.client.post(
            reverse("statement_import_stage"),
            dict(_form_data(account, delimiter=delimiter), action="preview",
                 file=_upload(name, content)))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Preview — nothing was written yet")
        return response.context["preview_token"], response

    def _confirm(self, account=None, token="", content=GOOD_CSV,
                 name="statement.csv", delimiter="comma", follow=False):
        account = account or self.account
        return self.client.post(
            reverse("statement_import_stage"),
            dict(_form_data(account, delimiter=delimiter), action="confirm",
                 token=token, file=_upload(name, content)),
            follow=follow)

    def _assert_no_bookkeeping_rows(self):
        self.assertEqual(JournalEntry.objects.count(), 0)
        self.assertEqual(JournalLine.objects.count(), 0)
        self.assertEqual(PostingRecord.objects.count(), 0)
        self.assertEqual(ExpenseCapture.objects.count(), 0)

    # --- GET and preview are read-only -------------------------------------

    def test_get_stage_page_writes_nothing(self):
        response = self.client.get(reverse("statement_import_stage"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Stage a statement CSV")
        self.assertEqual(StatementImport.objects.count(), 0)
        self.assertEqual(StatementImportProfile.objects.count(), 0)
        self.assertEqual(StatementImportRow.objects.count(), 0)
        self.assertEqual(_stored_files(), self._files_before)

    def test_preview_post_writes_nothing(self):
        token, response = self._preview()
        self.assertIsInstance(token, str)
        self.assertTrue(token)
        self.assertContains(response, "150.00")
        self.assertContains(response, "-40.00")
        self.assertEqual(StatementImport.objects.count(), 0)
        self.assertEqual(StatementImportProfile.objects.count(), 0)
        self.assertEqual(StatementImportRow.objects.count(), 0)
        self.assertEqual(_stored_files(), self._files_before)
        self._assert_no_bookkeeping_rows()

    # --- confirm and exact download -----------------------------------------

    def test_confirm_records_once_replays_and_download_is_exact(self):
        token, _ = self._preview()
        response = self._confirm(token=token, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, "Nothing was registered, reconciled, or posted")
        self.assertEqual(StatementImport.objects.count(), 1)
        imported = StatementImport.objects.get()
        self.assertEqual(imported.actor, "alex")
        self.assertEqual(imported.original_filename, "statement.csv")
        self.assertEqual(imported.byte_length, len(GOOD_CSV))
        self.assertEqual(imported.rows.count(), 2)
        self.assertEqual(StatementImportProfile.objects.count(), 1)
        self.assertEqual(_stored_files() - self._files_before,
                         {imported.storage_key})

        # The exact same confirm payload replays: still one import.
        replayed = self._confirm(token=token, follow=True)
        self.assertEqual(replayed.status_code, 200)
        self.assertEqual(StatementImport.objects.count(), 1)
        self.assertEqual(StatementImportRow.objects.count(), 2)

        download = self.client.get(
            reverse("statement_import_download", args=[imported.pk]))
        self.assertEqual(download.status_code, 200)
        self.assertTrue(
            download["Content-Disposition"].startswith("attachment"))
        self.assertEqual(b"".join(download.streaming_content), GOOD_CSV)
        self.assertEqual(StatementImport.objects.count(), 1)
        self._assert_no_bookkeeping_rows()

    # --- tab delimiter round trip and saved-profile reload -------------------

    def test_tab_delimiter_round_trips_and_saved_profile_reloads(self):
        # A tab is a valid delimiter: the select carries the stable token
        # "tab", the view translates it back to the parser's tab character,
        # and the whole preview -> confirm -> reload round trip works.
        token, response = self._preview(
            content=TAB_CSV, name="statement.tsv", delimiter="tab")
        self.assertContains(response, "150.00")
        self.assertContains(response, "-40.00")
        self.assertEqual(StatementImport.objects.count(), 0)
        self.assertEqual(StatementImportProfile.objects.count(), 0)

        confirm = self._confirm(
            token=token, content=TAB_CSV, name="statement.tsv",
            delimiter="tab", follow=True)
        self.assertEqual(confirm.status_code, 200)
        self.assertEqual(StatementImport.objects.count(), 1)
        imported = StatementImport.objects.get()
        self.assertEqual(imported.profile.mapping["delimiter"], "\t")
        self.assertEqual(StatementImportProfile.objects.count(), 1)

        # Reload the saved tab profile: a new preview against it works, the
        # mapping still reads as a tab, and nothing new is written.
        reloaded = self.client.post(
            reverse("statement_import_stage"),
            dict(_form_data(self.account, profile=imported.profile.pk,
                            delimiter="tab"),
                 action="preview", file=_upload("statement.tsv", TAB_CSV)))
        self.assertEqual(reloaded.status_code, 200)
        self.assertContains(reloaded, "Preview — nothing was written yet")
        self.assertContains(reloaded, "<td>tab</td>")
        self.assertContains(reloaded, "150.00")
        self.assertEqual(StatementImport.objects.count(), 1)
        self.assertEqual(StatementImportProfile.objects.count(), 1)
        self.assertEqual(StatementImportRow.objects.count(), 2)
        self._assert_no_bookkeeping_rows()

    # --- busy database preserves the token for an exact retry ---------------

    def test_confirm_conflict_preserves_token_and_retry_stages_once(self):
        token, _ = self._preview()
        real_confirm = statement_imports.confirm_import
        state = {"calls": 0}

        def flaky_confirm(*args, **kwargs):
            state["calls"] += 1
            if state["calls"] == 1:
                raise statement_imports.StatementImportConflict(
                    "the database was busy while confirming this statement "
                    "import; confirm again with the same preview")
            return real_confirm(*args, **kwargs)

        with mock.patch.object(statement_imports, "confirm_import",
                               flaky_confirm):
            first = self._confirm(token=token, follow=False)
            # The safe retry response keeps the original signed token and the
            # Confirm button, tells the owner to reselect the file, and
            # writes nothing.
            self.assertEqual(first.status_code, 200)
            self.assertIn(token, first.content.decode())
            self.assertContains(first, "Confirm this preview")
            self.assertContains(first, "Reselect the same file")
            self.assertEqual(StatementImport.objects.count(), 0)
            self.assertEqual(_stored_files(), self._files_before)

            # The owner reselects the same file and confirms the exact same
            # token; the retry replays the original request id.
            second = self._confirm(token=token, follow=True)

        self.assertEqual(state["calls"], 2)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(StatementImport.objects.count(), 1)
        self.assertEqual(StatementImportRow.objects.count(), 2)
        imported = StatementImport.objects.get()
        self.assertEqual(imported.actor, "alex")
        self.assertEqual(imported.original_filename, "statement.csv")
        self._assert_no_bookkeeping_rows()

    # --- anonymous refusal ---------------------------------------------------

    def test_anonymous_refused_on_every_statement_route(self):
        token, _ = self._preview()
        self._confirm(token=token)  # via redirect; the import exists
        self.assertEqual(StatementImport.objects.count(), 1)
        imported = StatementImport.objects.get()
        self.client.logout()
        for method, url in (
                ("get", reverse("statement_import_list")),
                ("get", reverse("statement_import_stage")),
                ("get", reverse("statement_import_detail", args=[imported.pk])),
                ("get", reverse("statement_import_download", args=[imported.pk])),
                ("post", reverse("statement_import_stage"))):
            with self.subTest(method=method, url=url):
                response = getattr(self.client, method)(url)
                self.assertEqual(response.status_code, 302)
                self.assertTrue(
                    response["Location"].startswith("/accounts/login/"))
        self.assertEqual(_stored_files() - self._files_before,
                         {imported.storage_key})

    # --- altered payload ------------------------------------------------------

    def test_altered_confirm_payload_is_refused(self):
        token, _ = self._preview()
        cases = [
            ("tampered token", dict(token="x" + token)),
            ("missing token", dict(token="")),
            ("different file under the same token",
             dict(content=GOOD_CSV + b"2026-11-04,Added,1.00\n")),
            ("no file reselected", dict(skip_upload=True)),
        ]
        for label, override in cases:
            with self.subTest(case=label):
                data = dict(_form_data(self.account), action="confirm",
                            token=override.get("token", token))
                if not override.get("skip_upload"):
                    data["file"] = _upload(
                        content=override.get("content", GOOD_CSV))
                response = self.client.post(
                    reverse("statement_import_stage"), data)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(StatementImport.objects.count(), 0)
                self.assertEqual(StatementImportRow.objects.count(), 0)
                self.assertEqual(_stored_files(), self._files_before)
        self._assert_no_bookkeeping_rows()

    # --- state errors -----------------------------------------------------------

    def test_account_deactivated_after_preview_is_refused(self):
        token, _ = self._preview()
        self.account.is_active = False
        self.account.save()
        response = self._confirm(token=token)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "errorlist")
        self.assertEqual(StatementImport.objects.count(), 0)
        self.assertEqual(_stored_files(), self._files_before)

    def test_saved_mapping_of_another_account_is_refused(self):
        profile = StatementImportProfile.objects.create(
            account=self.card, mapping=MAPPING,
            mapping_hash=statement_imports.mapping_fingerprint(MAPPING))
        response = self.client.post(
            reverse("statement_import_stage"),
            dict(_form_data(self.account, profile=profile.pk), action="preview",
                 file=_upload()))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "belongs to a different account")
        self.assertEqual(StatementImport.objects.count(), 0)
        self.assertEqual(_stored_files(), self._files_before)

    def test_oversized_upload_is_refused_before_any_write(self):
        cap = statement_imports.MAX_UPLOAD_BYTES
        oversized = b"date,description,amount\n" + b"1" * (cap + 1)
        response = self.client.post(
            reverse("statement_import_stage"),
            dict(_form_data(self.account), action="preview",
                 file=_upload(content=oversized)))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "too large")
        self.assertEqual(StatementImport.objects.count(), 0)
        self.assertEqual(_stored_files(), self._files_before)

    # --- CSRF --------------------------------------------------------------------

    def test_post_without_csrf_is_refused(self):
        strict = self.client_class(enforce_csrf_checks=True)
        stage_url = reverse("statement_import_stage")
        response = strict.post(
            stage_url, dict(_form_data(self.account), action="preview",
                            file=_upload()))
        self.assertEqual(response.status_code, 403)
        response = strict.post(
            stage_url, dict(_form_data(self.account), action="confirm",
                            token="anything", file=_upload()))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(StatementImport.objects.count(), 0)
        self.assertEqual(_stored_files(), self._files_before)

    # --- list and detail are read-only --------------------------------------------

    def test_list_and_detail_pages_are_read_only_and_bounded(self):
        token, _ = self._preview()
        self._confirm(token=token)
        imported = StatementImport.objects.get()

        listing = self.client.get(reverse("statement_import_list"))
        self.assertEqual(listing.status_code, 200)
        self.assertContains(listing, "statement.csv")

        detail = self.client.get(
            reverse("statement_import_detail", args=[imported.pk]))
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, "Consulting")
        self.assertContains(detail, "150.00")

        self.assertEqual(StatementImport.objects.count(), 1)
        self.assertEqual(StatementImportRow.objects.count(), 2)
        self._assert_no_bookkeeping_rows()
