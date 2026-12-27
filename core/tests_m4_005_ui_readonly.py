"""M4-005 extended review fixes U5 and U3: read-only GET paths, bound labels.

Controlling documents: M4_005_TICKET.md (read-only journal; opening a page
never posts, confirms or corrects), M0_TECHNICAL_PLAN.md (exact integer cents;
protected data), and the extended M4 review findings:

* U5 — the journal list/detail and the guided opening page are GET paths, but
  the domain reads behind them (``inspect_journal``, ``trial_balance`` and the
  checkpoint reads through ``_ledger_for_fa``) called ``ledger.ensure_chart()``,
  so a GET on a book whose tracked accounts had not been charted yet created
  LedgerAccount rows before any reviewed command ran. Chart setup now belongs
  to the reviewed commands only; the reads report what exists.
* U3 — the guided forms rendered ``label for="{{ field.id }}"``, which a
  BoundField does not provide, so the labels were never bound to their inputs.

These tests keep the synthetic book deliberately fresh: tracked accounts exist,
their ledger (FA-...) rows deliberately do not, and nothing calls
``ledger.ensure_chart()`` before the page reads. Chart, journal, posting,
evidence-link and period-impact counts must be unchanged by every GET and by
the preview POST; the explicit command-side chart setup must still work.
"""

import datetime
import re

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from . import ledger_cutover as cv
from .models import (
    ACCOUNT_TYPE_CHECKING,
    EvidenceLink,
    FinancialAccount,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_PERSONAL,
    PeriodImpact,
    PostingRecord,
)

PASSWORD = "u5-u3-readonly-pass"


class ReadOnlyUiTest(TestCase):
    def setUp(self):
        User.objects.create_user(username="owner", password=PASSWORD)
        self.client.login(username="owner", password=PASSWORD)
        # Unlike the other M4 UI suites, this one deliberately does NOT call
        # ledger.ensure_chart(): the tracked accounts have no ledger account
        # yet, so a GET that secretly charts the book is visible in the counts.
        self.bank = FinancialAccount.objects.create(
            name="Fresh Business Checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_BUSINESS,
        )
        self.personal = FinancialAccount.objects.create(
            name="Fresh Personal Card", account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_PERSONAL,
        )

    def _counts(self):
        return {
            "ledger_accounts": LedgerAccount.objects.count(),
            "linked_ledgers": LedgerAccount.objects.filter(
                source_account__isnull=False
            ).count(),
            "entries": JournalEntry.objects.count(),
            "lines": JournalLine.objects.count(),
            "postings": PostingRecord.objects.count(),
            "evidence_links": EvidenceLink.objects.count(),
            "period_impacts": PeriodImpact.objects.count(),
        }

    # 1. Journal list, filtered journal and entry-detail GETs write nothing ---
    def test_journal_gets_on_unseeded_book_create_no_chart_or_records(self):
        before = self._counts()
        self.assertEqual(before["linked_ledgers"], 0)  # genuinely unseeded

        response = self.client.get(reverse("journal"))
        self.assertEqual(response.status_code, 200)
        response = self.client.get(f"{reverse('journal')}?account={self.bank.pk}")
        self.assertEqual(response.status_code, 200)
        # A detail GET for an entry that does not exist is a 404, not a write.
        self.assertEqual(
            self.client.get(reverse("journal_entry", args=[999999])).status_code, 404
        )

        self.assertEqual(self._counts(), before)
        self.assertEqual(
            LedgerAccount.objects.filter(source_account__in=[self.bank, self.personal]).count(),
            0,
        )
        self.assertFalse(PostingRecord.objects.exists())
        self.assertFalse(EvidenceLink.objects.exists())

    # 2. The guided opening page GET writes nothing either --------------------
    def test_opening_page_get_on_unseeded_book_creates_no_rows(self):
        before = self._counts()
        response = self.client.get(reverse("opening_checkpoint"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._counts(), before)
        self.assertEqual(
            LedgerAccount.objects.filter(source_account=self.bank).count(), 0
        )

    # 3. The preview POST is not a confirm: it too must write nothing ---------
    def test_preview_stage_on_unseeded_book_writes_nothing(self):
        before = self._counts()
        response = self.client.post(
            reverse("opening_checkpoint"),
            {
                "account": self.bank.pk,
                "closing_date": "2026-08-31",
                "closing_balance": "1000.00",
                "source_ref": "stmt-fresh",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn('name="preview_signature"', response.content.decode())
        self.assertEqual(self._counts(), before)
        self.assertEqual(
            LedgerAccount.objects.filter(source_account=self.bank).count(), 0
        )

    # 4. Guided form labels are bound to their rendered inputs (U3) -----------
    def test_guided_form_labels_are_bound_to_their_inputs(self):
        html = self.client.get(reverse("opening_checkpoint")).content.decode()
        self.assertNotIn('for=""', html)
        for field_id in (
            "id_account", "id_closing_date", "id_closing_balance", "id_source_ref",
        ):
            self.assertIn(f'id="{field_id}"', html)
            self.assertIsNotNone(
                re.search(rf'<label for="{field_id}">', html),
                f"the {field_id} input must have a bound <label for=...>",
            )

    # 5. The reviewed command still sets the ledger account up (U5 boundary) --
    def test_reviewed_command_still_charts_the_account_and_posts(self):
        before = self._counts()
        result = cv.record_opening_position(
            account=self.bank, closing_balance_cents=100000,
            economic_date=datetime.date(2026, 8, 31),
            source_ref={"kind": "statement", "ref": "stmt-fresh"}, reviewer="owner",
        )
        self.assertTrue(result.created)
        self.assertEqual(
            LedgerAccount.objects.filter(source_account=self.bank).count(), 1
        )
        self.assertEqual(JournalEntry.objects.count(), before["entries"] + 1)
        # And now the read paths see the account they were shown as missing.
        rows = list(cv.inspect_journal(account=self.bank))
        self.assertEqual(len(rows), 1)
        self.assertEqual(cv.trial_balance()["total_debit"], 100000)
