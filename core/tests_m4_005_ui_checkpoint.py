"""M4-005 guided opening-checkpoint UI tests.

Controlling documents: M4_005_TICKET.md (guided reviewed opening position,
business-card opening uses the liability direction, personal opening creates no
business liability, verified zero balance is legitimate) and its no-guessing
boundary; M0_CUTOVER_CONTRACT.md (Registers/checkpoints: closing date, balance,
reviewer and source recorded for each tracked account); M0_POSTING_RULES.md (an
economic event posts once; transfers and balances are not income);
M0_TECHNICAL_PLAN.md (exact integer cents); OPEN M4-UI-001 (no manual journal
editor) and OPEN M4-PAY-001 (no automatic allocation).

What these tests prove is the accounting invariant behind the screen, not merely
the UI path: the preview and GET write nothing; only an explicit confirmation
reaches the ledger; a confirmation is bound to the exact previewed facts plus the
checkpoint that existed when the preview was produced; an identical replay posts
nothing a second time; a reanchor preserves the superseded checkpoint, its lines
and its source reference; and a refused command leaves no partial state. The
preserved ``opening_checkpoint`` evidence identity (account id, closing balance,
closing date, reviewer) is asserted because M6 must reuse it. Synthetic data only.
"""

import datetime
import re

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from core import ledger, ledger_cutover as cv
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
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

# The Opening Equity ledger code lives in the cutover service (core.ledger_cutover
# OPENING_EQUITY_CODE, charted by core.ledger as code "3000"). core.models exposes
# the role constant, not the code.
OPENING_EQUITY = cv.OPENING_EQUITY_CODE  # "3000"
PASSWORD = "test-password-12345"


class OpeningCheckpointUiTest(TestCase):
    def setUp(self):
        User.objects.create_user(username="owner", password=PASSWORD)
        self.client.login(username="owner", password=PASSWORD)
        self.bank = FinancialAccount.objects.create(
            name="Business Checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_BUSINESS,
        )
        self.card = FinancialAccount.objects.create(
            name="Business Card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership=OWNERSHIP_BUSINESS,
        )
        self.personal = FinancialAccount.objects.create(
            name="Personal Card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership=OWNERSHIP_PERSONAL,
        )
        ledger.ensure_chart()
        self.bank_code = LedgerAccount.objects.get(source_account=self.bank).code
        self.card_code = LedgerAccount.objects.get(source_account=self.card).code

    # helpers -----------------------------------------------------------------
    def _counts(self):
        return (
            JournalEntry.objects.count(),
            PostingRecord.objects.count(),
            JournalLine.objects.count(),
        )

    def _data(self, account, on, balance, ref, reason=""):
        data = {
            "account": account.pk,
            "closing_date": on,
            "closing_balance": balance,
            "source_ref": ref,
        }
        if reason:
            data["reason"] = reason
        return data

    def _preview(self, data):
        """Run the preview stage and return (page html, its preview identity)."""
        response = self.client.post(reverse("opening_checkpoint"), data)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        match = re.search(r'name="preview_signature" value="([^"]+)"', html)
        self.assertIsNotNone(match, "the preview page must embed its preview identity")
        return html, match.group(1)

    def _confirm(self, data, signature, **extra):
        payload = dict(data, preview_signature=signature, **extra)
        return self.client.post(
            reverse("opening_checkpoint_confirm"), payload, follow=True
        )

    def _lines(self, entry):
        return sorted(
            (line.account.code, line.direction, line.amount_cents)
            for line in entry.lines.all()
        )

    # 1. Both stages are auth-gated and anonymous traffic writes nothing ------
    def test_checkpoint_pages_require_login_and_write_nothing(self):
        data = self._data(self.bank, "2026-08-31", "1000.00", "stmt-aug-2026")
        before = self._counts()
        self.client.logout()
        for name in ("opening_checkpoint", "opening_checkpoint_confirm"):
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, 302)
            self.assertIn(reverse("login"), response.url)
            response = self.client.post(reverse(name), data)
            self.assertEqual(response.status_code, 302)
            self.assertIn(reverse("login"), response.url)
        self.assertEqual(self._counts(), before)
        self.assertEqual(LedgerAccount.objects.filter(code=OPENING_EQUITY).count(), 1)

    # 2. GET shows the current checkpoints and writes nothing -----------------
    def test_get_form_lists_current_checkpoints_and_writes_nothing(self):
        cv.record_opening_position(
            account=self.bank, closing_balance_cents=100000,
            economic_date=datetime.date(2026, 8, 31),
            source_ref={"kind": "statement", "ref": "stmt-aug-2026"}, reviewer="owner",
        )
        before = self._counts()
        content = self.client.get(reverse("opening_checkpoint")).content.decode()
        self.assertIn("$1000.00", content)          # exact preserved balance
        self.assertIn("stmt-aug-2026", content)     # evidence reference
        self.assertIn("2026-08-31", content)
        self.assertIn("Business Checking", content)
        self.assertIn("not income", content)  # the page explains balance vs income
        self.assertEqual(self._counts(), before)

    # 3. The preview promises the exact effect and writes nothing -------------
    def test_preview_promises_the_exact_effect_and_writes_nothing(self):
        before = self._counts()
        html, signature = self._preview(
            self._data(self.bank, "2026-08-31", "1000.00", "stmt-aug-2026")
        )
        self.assertIn("One <strong>balance-only opening</strong> entry", html)
        self.assertIn("Business Checking balance", html)
        self.assertIn(OPENING_EQUITY, html)
        self.assertIn("$1000.00", html)
        self.assertIn("debit", html)
        self.assertIn("It is not income", html)
        self.assertIn("owner (signed in", html)  # actor comes from the session
        self.assertEqual(self._counts(), before)
        self.assertEqual(JournalEntry.objects.count(), 0)

    # 4. Previewing never creates the account's ledger (reference) account ----
    def test_preview_creates_no_ledger_account_and_confirmation_does(self):
        late = FinancialAccount.objects.create(
            name="Late Business Bank", account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_BUSINESS,
        )
        self.assertIsNone(LedgerAccount.objects.filter(source_account=late).first())
        ledger_before = LedgerAccount.objects.count()
        before = self._counts()
        data = self._data(late, "2026-08-31", "500.00", "stmt-late")
        html, signature = self._preview(data)
        self.assertIn("Late Business Bank balance", html)
        self.assertEqual(LedgerAccount.objects.count(), ledger_before)  # nothing linked
        self.assertEqual(self._counts(), before)  # nothing posted

        response = self._confirm(data, signature)
        self.assertEqual(response.status_code, 200)
        linked = LedgerAccount.objects.filter(source_account=late).first()
        self.assertIsNotNone(linked)
        self.assertEqual(JournalEntry.objects.count(), before[0] + 1)
        entry = JournalEntry.objects.get(entry_type="opening")
        self.assertEqual(
            self._lines(entry),
            sorted([(linked.code, "debit", 50000), (OPENING_EQUITY, "credit", 50000)]),
        )

    # 5. A business bank opening posts a balance-only asset position ----------
    def test_confirming_a_business_bank_checkpoint_posts_the_balance_only_opening(self):
        data = self._data(self.bank, "2026-08-31", "1000.00", "stmt-aug-2026")
        html, signature = self._preview(data)
        response = self._confirm(data, signature)
        content = response.content.decode()
        self.assertIn("It is not income", content)

        entry = JournalEntry.objects.get()
        self.assertEqual(entry.entry_type, "opening")
        self.assertEqual(entry.actor, "owner")
        self.assertEqual(entry.economic_date, datetime.date(2026, 8, 31))
        self.assertEqual(
            self._lines(entry),
            sorted([(self.bank_code, "debit", 100000), (OPENING_EQUITY, "credit", 100000)]),
        )
        # The checkpoint identity M6 must reuse is preserved on the entry.
        checkpoint = entry.source_refs[0]
        self.assertEqual(checkpoint["kind"], "opening_checkpoint")
        self.assertEqual(checkpoint["ref"], "stmt-aug-2026")
        self.assertEqual(checkpoint["account_id"], self.bank.pk)
        self.assertEqual(checkpoint["closing_balance_cents"], 100000)
        self.assertEqual(checkpoint["closing_date"], "2026-08-31")
        self.assertEqual(checkpoint["reviewer"], "owner")

        record = PostingRecord.objects.get(event_key=f"opening::{self.bank.pk}")
        self.assertEqual((record.revision, record.entry_id), (1, entry.pk))
        self.assertEqual(len(self._counts()), 3)
        self.assertEqual(self._counts()[0], 1)

    # 6. A business card opening uses the liability direction -----------------
    def test_confirming_a_business_card_checkpoint_credits_the_card_liability(self):
        data = self._data(self.card, "2026-08-31", "250.00", "stmt-card")
        html, signature = self._preview(data)
        self.assertIn("the balance you owe on this card", html)
        response = self._confirm(data, signature)
        self.assertEqual(response.status_code, 200)

        entry = JournalEntry.objects.get()
        self.assertEqual(
            self._lines(entry),
            sorted([(self.card_code, "credit", 25000), (OPENING_EQUITY, "debit", 25000)]),
        )
        self.assertEqual(
            LedgerAccount.objects.get(code=self.card_code).role, "liability_card"
        )
        # A card balance is not income: the trial-balance diagnostic keeps it out.
        diagnostic = cv.trial_balance()
        self.assertTrue(diagnostic["balanced"])
        self.assertEqual(diagnostic["income_net_cents"], 0)
        self.assertEqual(diagnostic["expense_net_cents"], 0)
        self.assertEqual(diagnostic["balance_only_entry_count"], 1)

    # 7. A personal checkpoint never becomes a business balance --------------
    def test_a_personal_checkpoint_creates_no_business_balance_or_coverage(self):
        data = self._data(self.personal, "2026-08-31", "700.00", "stmt-personal")
        html, signature = self._preview(data)
        self.assertIn("no business asset or liability is created", html)
        self.assertIn("never shown as business coverage", html)
        response = self._confirm(data, signature)
        content = response.content.decode()
        self.assertIn("as an explicit no-post decision", content)
        self.assertIn("It creates no business balance and no journal line", content)

        self.assertEqual(JournalEntry.objects.count(), 0)
        self.assertEqual(JournalLine.objects.count(), 0)
        record = PostingRecord.objects.get(event_key=f"opening::{self.personal.pk}")
        self.assertIsNone(record.entry_id)
        self.assertEqual(record.status, "no_post")
        self.assertEqual(record.evidence_refs[0]["closing_balance_cents"], 70000)
        # Personal activity is never business coverage.
        self.assertEqual(cv.current_opening_anchors(), [])
        journal = self.client.get(reverse("journal")).content.decode()
        self.assertIn("No current reviewed opening checkpoint exists", journal)

    # 8. A verified zero balance is a checkpoint with no journal line ---------
    def test_a_verified_zero_balance_is_a_checkpoint_without_a_journal_line(self):
        data = self._data(self.bank, "2026-08-31", "0.00", "stmt-empty")
        html, signature = self._preview(data)
        self.assertIn("<strong>No journal entry.</strong>", html)
        self.assertIn("no amount is invented", html)
        response = self._confirm(data, signature)
        content = response.content.decode()
        self.assertIn("$0.00", content)

        self.assertEqual(JournalEntry.objects.count(), 0)
        anchors = cv.current_opening_anchors()
        self.assertEqual(len(anchors), 1)
        self.assertIsNone(anchors[0]["entry_id"])
        self.assertFalse(anchors[0]["has_journal"])
        self.assertEqual(anchors[0]["closing_balance_cents"], 0)
        self.assertEqual(anchors[0]["revision"], 1)
        journal = self.client.get(reverse("journal")).content.decode()
        self.assertIn("reviewed zero balance, no journal line", journal)

    # 9. Confirmation requires a genuine preview ------------------------------
    def test_confirmation_without_a_preview_is_refused(self):
        data = self._data(self.bank, "2026-08-31", "1000.00", "stmt-aug-2026")
        before = self._counts()
        response = self.client.post(reverse("opening_checkpoint_confirm"), data, follow=True)
        content = response.content.decode()
        self.assertIn("no longer current", content)
        self.assertEqual(self._counts(), before)
        self.assertEqual(JournalEntry.objects.count(), 0)

    # 10. A stale preview conflicts instead of posting against new state ------
    def test_a_stale_preview_is_refused_after_the_checkpoint_moves_on(self):
        data = self._data(self.bank, "2026-08-31", "1000.00", "stmt-aug-2026")
        html, signature = self._preview(data)
        # Someone records a different verified checkpoint out of band.
        cv.record_opening_position(
            account=self.bank, closing_balance_cents=90000,
            economic_date=datetime.date(2026, 8, 31),
            source_ref={"kind": "statement", "ref": "stmt-other"}, reviewer="owner",
        )
        before = self._counts()
        response = self._confirm(dict(data, reason="statement re-read"), signature)
        content = response.content.decode()
        self.assertIn("no longer current", content)
        self.assertEqual(self._counts(), before)  # no reversal, no replacement, no link
        self.assertEqual(PostingRecord.objects.filter(event_key=f"opening::{self.bank.pk}").count(), 1)

    # 11. Changed facts under the same preview identity conflict --------------
    def test_changed_facts_under_the_same_preview_identity_are_refused(self):
        data = self._data(self.bank, "2026-08-31", "1000.00", "stmt-aug-2026")
        html, signature = self._preview(data)
        before = self._counts()
        response = self._confirm(dict(data, closing_balance="1000.01"), signature)
        content = response.content.decode()
        self.assertIn("no longer current", content)
        self.assertEqual(self._counts(), before)
        self.assertEqual(JournalEntry.objects.count(), 0)

    # 12. An identical replay posts nothing a second time ---------------------
    def test_replaying_the_same_confirmation_records_nothing_the_second_time(self):
        data = self._data(self.bank, "2026-08-31", "1000.00", "stmt-aug-2026")
        html, signature = self._preview(data)
        self._confirm(data, signature)
        after_first = self._counts()
        self.assertEqual(after_first[0], 1)

        response = self._confirm(data, signature)
        content = response.content.decode()
        self.assertIn("already has exactly this verified checkpoint", content)
        self.assertEqual(self._counts(), after_first)  # posted once (M0_POSTING_RULES)

        # Re-previewing the same facts promises no change at all.
        html2, signature2 = self._preview(data)
        self.assertIn("Nothing would change", html2)
        self._confirm(data, signature2)
        self.assertEqual(self._counts(), after_first)

    # 13. Reanchoring reverses and replaces, and keeps the old history --------
    def test_reanchor_reverses_the_old_checkpoint_and_keeps_its_history(self):
        first = self._data(self.bank, "2026-08-31", "1000.00", "stmt-aug-2026")
        html, signature = self._preview(first)
        self._confirm(first, signature)
        original = JournalEntry.objects.get(entry_type="opening")
        original_lines = self._lines(original)
        before = self._counts()

        second = self._data(
            self.bank, "2026-09-30", "1200.00", "stmt-sep-2026",
            reason="statement re-read after a late fee",
        )
        html2, signature2 = self._preview(second)
        self.assertIn("is explicitly reversed and replaced", html2)
        self.assertIn("stmt-aug-2026", html2)      # the checkpoint being replaced is shown
        self.assertIn("$1000.00", html2)
        self.assertIn("Nothing is recalculated silently", html2)

        response = self._confirm(second, signature2)
        content = response.content.decode()
        self.assertIn("opening checkpoint for Business Checking", content)

        original.refresh_from_db()
        self.assertEqual(original.entry_type, "opening")       # history intact
        self.assertEqual(self._lines(original), original_lines)
        self.assertEqual(original.source_refs[0]["ref"], "stmt-aug-2026")
        self.assertEqual(original.source_refs[0]["closing_balance_cents"], 100000)

        reversal = original.reversed_by.first()
        replacement = original.replaced_by.first()
        self.assertIsNotNone(reversal)
        self.assertIsNotNone(replacement)
        self.assertEqual(reversal.entry_type, "reversal")
        self.assertEqual(replacement.entry_type, "correction")
        self.assertEqual(replacement.reason, "statement re-read after a late fee")
        # The reversal mirrors the superseded entry exactly.
        self.assertEqual(
            self._lines(reversal),
            sorted([(self.bank_code, "credit", 100000), (OPENING_EQUITY, "debit", 100000)]),
        )
        self.assertEqual(
            self._lines(replacement),
            sorted([(self.bank_code, "debit", 120000), (OPENING_EQUITY, "credit", 120000)]),
        )
        # The new checkpoint identity is preserved for M6.
        checkpoint = replacement.source_refs[0]
        self.assertEqual(checkpoint["ref"], "stmt-sep-2026")
        self.assertEqual(checkpoint["closing_balance_cents"], 120000)
        self.assertEqual(checkpoint["closing_date"], "2026-09-30")
        self.assertEqual(checkpoint["reviewer"], "owner")

        anchors = cv.current_opening_anchors()
        self.assertEqual(len(anchors), 1)
        self.assertEqual(anchors[0]["entry_id"], replacement.pk)
        self.assertEqual(anchors[0]["revision"], 3)
        self.assertEqual(anchors[0]["closing_balance_cents"], 120000)

        # The superseded entry is still readable in the journal, as history: the
        # detail page names both linked entries it was reversed and replaced by.
        detail = self.client.get(reverse("journal_entry", args=[original.pk])).content.decode()
        self.assertIn("$1000.00", detail)
        self.assertIn("reversed by", detail)
        self.assertIn("replaced by", detail)
        self.assertEqual(self._counts()[0], before[0] + 2)  # reversal + replacement only

    # 14. Replacing a verified checkpoint requires a recorded reason ----------
    def test_reanchor_without_a_reason_is_refused_and_changes_nothing(self):
        first = self._data(self.bank, "2026-08-31", "1000.00", "stmt-aug-2026")
        html, signature = self._preview(first)
        self._confirm(first, signature)
        before = self._counts()

        second = self._data(self.bank, "2026-09-30", "1200.00", "stmt-sep-2026")
        response = self.client.post(reverse("opening_checkpoint"), second)
        content = response.content.decode()
        self.assertIn("A reason is required", content)
        self.assertNotIn('name="preview_signature"', content)  # no preview was offered
        self.assertEqual(self._counts(), before)

        # The confirm stage refuses it too, even with a signature in hand.
        signed = self._data(
            self.bank, "2026-09-30", "1200.00", "stmt-sep-2026", reason="corrected"
        )
        html2, signature2 = self._preview(signed)
        stripped = {k: v for k, v in signed.items() if k != "reason"}
        response = self._confirm(stripped, signature2)
        content = response.content.decode()
        self.assertIn("A reason is required", content)
        # Nothing at all moved: the checkpoint posted by the first confirmation is
        # still the only entry, with no reversal and no replacement.
        self.assertEqual(self._counts(), before)
        self.assertEqual(
            JournalEntry.objects.filter(entry_type__in=("reversal", "correction")).count(), 0
        )

    # 15. A locked statement period refuses the command with no partial state -
    def test_a_locked_statement_period_blocks_the_reanchor_and_leaves_nothing_partial(self):
        first = self._data(self.bank, "2026-08-31", "1000.00", "stmt-aug-2026")
        html, signature = self._preview(first)
        self._confirm(first, signature)
        StatementReconciliation.objects.create(
            account=self.bank, period_start=datetime.date(2026, 8, 1),
            period_end=datetime.date(2026, 9, 30), status=RECONCILIATION_LOCKED,
            reviewed_by="owner",
        )
        before = self._counts()

        second = self._data(
            self.bank, "2026-09-30", "1200.00", "stmt-sep-2026", reason="statement re-read"
        )
        html2, signature2 = self._preview(second)  # the preview itself writes nothing
        self.assertEqual(self._counts(), before)
        response = self._confirm(second, signature2)
        content = response.content.decode()
        self.assertIn("Nothing was recorded", content)
        self.assertIn("formally locked", content)
        self.assertEqual(self._counts(), before)  # no reversal, no replacement
        self.assertEqual(JournalEntry.objects.filter(entry_type="reversal").count(), 0)
        anchors = cv.current_opening_anchors()
        self.assertEqual(anchors[0]["closing_balance_cents"], 100000)  # old anchor stands

    # 16. A personal checkpoint is never silently replaced --------------------
    def test_a_second_personal_checkpoint_is_reported_instead_of_replaced(self):
        data = self._data(self.personal, "2026-08-31", "700.00", "stmt-personal")
        html, signature = self._preview(data)
        self._confirm(data, signature)
        before = self._counts()

        changed = self._data(self.personal, "2026-09-30", "900.00", "stmt-personal-2")
        response = self.client.post(reverse("opening_checkpoint"), changed)
        self.assertEqual(response.status_code, 200)
        html2 = response.content.decode()
        self.assertIn("already has a verified checkpoint", html2)
        # A refusal page offers nothing to confirm: no preview identity, no button.
        self.assertIn("No confirmation is offered on this page", html2)
        self.assertNotIn('name="preview_signature"', html2)
        self.assertNotIn("Confirm and record this checkpoint", html2)
        self.assertEqual(self._counts(), before)

        # Posting straight at the confirm stage is refused too, and writes nothing.
        content = self.client.post(
            reverse("opening_checkpoint_confirm"), changed, follow=True
        ).content.decode()
        self.assertIn("already has a different verified checkpoint", content)
        self.assertIn("unchanged", content)
        self.assertEqual(self._counts(), before)  # the personal register is untouched
        self.assertEqual(PostingRecord.objects.filter(event_key=f"opening::{self.personal.pk}").count(), 1)

    # 17. The form cannot be handed an event key, revision or entry type ------
    def test_injected_event_key_revision_and_entry_type_are_ignored(self):
        data = dict(
            self._data(self.bank, "2026-08-31", "1000.00", "stmt-aug-2026"),
            event_key="my-own-event", revision=99, entry_type="normal",
            reviewer="someone-else", actor="someone-else", reason="ignored",
        )
        html, signature = self._preview(data)
        response = self._confirm(data, signature)
        self.assertEqual(response.status_code, 200)

        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertFalse(PostingRecord.objects.filter(event_key="my-own-event").exists())
        record = PostingRecord.objects.get(event_key=f"opening::{self.bank.pk}")
        self.assertEqual(record.revision, 1)
        entry = JournalEntry.objects.get()
        self.assertEqual(entry.entry_type, "opening")
        # The actor is the signed-in owner, never a typed field.
        self.assertEqual(entry.actor, "owner")
        self.assertEqual(entry.source_refs[0]["reviewer"], "owner")

    # 18. A preview belongs to the owner who produced it ----------------------
    def test_a_preview_cannot_be_confirmed_by_a_different_signed_in_user(self):
        data = self._data(self.bank, "2026-08-31", "1000.00", "stmt-aug-2026")
        html, signature = self._preview(data)
        User.objects.create_user(username="other-staff", password=PASSWORD)
        self.client.login(username="other-staff", password=PASSWORD)
        before = self._counts()
        response = self._confirm(data, signature)
        content = response.content.decode()
        self.assertIn("no longer current", content)
        self.assertEqual(self._counts(), before)
        self.assertEqual(JournalEntry.objects.count(), 0)

    # 19. Bad money and a missing source are refused with form feedback -------
    def test_imprecise_negative_or_unsourced_input_is_refused_without_writing(self):
        before = self._counts()
        cases = {
            "12.345": "Money is limited to cents",
            "-100.00": "must be a positive number",
            "abc": "plain amount",
            "1,000.00": "plain amount",
            "1e3": "plain amount",
        }
        for value, expected in cases.items():
            response = self.client.post(
                reverse("opening_checkpoint"),
                self._data(self.bank, "2026-08-31", value, "stmt-x"),
            )
            self.assertEqual(response.status_code, 200)
            content = response.content.decode()
            self.assertIn(expected, content)
            self.assertNotIn('name="preview_signature"', content)
        # An evidence reference is mandatory: an unsourced checkpoint is not reviewable.
        response = self.client.post(
            reverse("opening_checkpoint"),
            dict(self._data(self.bank, "2026-08-31", "1000.00", "stmt-x"), source_ref="   "),
        )
        content = response.content.decode()
        self.assertIn("not reviewable", content)
        self.assertEqual(self._counts(), before)

        # A missing closing date is refused the same way.
        response = self.client.post(
            reverse("opening_checkpoint"),
            dict(self._data(self.bank, "2026-08-31", "1000.00", "stmt-x"), closing_date=""),
        )
        self.assertIn("This field is required", response.content.decode())
        self.assertEqual(self._counts(), before)

    # 20. The guided page is reachable from the journal coverage status -------
    def test_journal_coverage_banner_links_to_the_guided_checkpoint(self):
        content = self.client.get(reverse("journal")).content.decode()
        self.assertIn(reverse("opening_checkpoint"), content)
        self.assertIn("Record or reanchor a reviewed opening checkpoint", content)

        data = self._data(self.bank, "2026-08-31", "1000.00", "stmt-aug-2026")
        html, signature = self._preview(data)
        response = self._confirm(data, signature)
        # The confirmation lands on the new entry, and the coverage line now names it.
        self.assertIn("Journal entry", response.content.decode())
        entry = JournalEntry.objects.get()
        content = self.client.get(reverse("journal")).content.decode()
        self.assertIn(reverse("journal_entry", args=[entry.pk]), content)
        self.assertIn("anchored by reviewed opening checkpoints", content)
        # The coverage line names the anchor date in the journal page's existing
        # format (the same rendering the accepted journal UI tests check).
        self.assertIn("Aug. 31, 2026", content)

    # 21. A first checkpoint cannot post straight through a locked period ------
    def test_a_first_opening_on_a_formally_locked_period_is_refused(self):
        """M4-005 D3 through the only write path the screen has.

        The account is genuinely new to the ledger: no reference (ledger) account
        exists for it yet. A formally locked statement range covering the closing
        date must refuse the fresh opening before the service charted the account,
        so the refusal leaves no chart row, no posting, no journal and no period
        impact behind, and the owner sees guided feedback instead of an error page.
        """
        guarded = FinancialAccount.objects.create(
            name="Guarded Checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_BUSINESS,
        )
        StatementReconciliation.objects.create(
            account=guarded, period_start=datetime.date(2026, 7, 1),
            period_end=datetime.date(2026, 8, 31), status=RECONCILIATION_LOCKED,
            reviewed_by="owner",
        )
        self.assertIsNone(LedgerAccount.objects.filter(source_account=guarded).first())
        ledger_before = LedgerAccount.objects.count()
        before = self._counts()

        data = self._data(guarded, "2026-08-31", "900.00", "stmt-guarded")
        html, signature = self._preview(data)
        self.assertEqual(self._counts(), before)
        self.assertEqual(LedgerAccount.objects.count(), ledger_before)  # preview charts nothing

        response = self._confirm(data, signature)
        content = response.content.decode()
        self.assertEqual(response.status_code, 200)  # guided feedback, not an error page
        self.assertIn("Nothing was recorded", content)
        self.assertIn("formally locked", content)
        self.assertIn("opening checkpoint", content)
        self.assertEqual(self._counts(), before)
        self.assertEqual(LedgerAccount.objects.count(), ledger_before)
        self.assertFalse(PostingRecord.objects.filter(event_key=f"opening::{guarded.pk}").exists())
        self.assertEqual(PeriodImpact.objects.count(), 0)
        self.assertFalse(
            StatementReconciliation.objects.filter(account=guarded, status="needs_recheck").exists()
        )
