"""M4-005 UI slice tests: authenticated GET-only readable journal, entry
detail, trial-balance diagnostic, Needs Review queue, exact displayed amounts,
partial-coverage status and safe source-link resolution.

Controlling document: M4_005_TICKET.md (readable journal, control totals,
unposted/Partial visibility) and the ticket's no-write GET boundary
(OPEN M4-UI-001: no journal editing; automatic allocation unapproved,
M4-PAY-001). Synthetic data only.

Tests 11-14 are the review-finding regressions: a current opening anchor must
survive a reviewed reanchor, a corrected opening/bridge and its reversal must
keep balance-only identity everywhere the journal shows it, and evidence
appended to the posting lineage must be visible in the entry detail without the
entry or its original references ever being edited. Test 15 is the zero-balance
cutover regression: a verified zero business balance stays visible coverage from
its preserved checkpoint metadata, without a link to a journal entry that does
not exist.
"""
import copy
import datetime

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from core import ledger, ledger_cutover as cv, ledger_mapping as lm, posting
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    CLIENT_PAYMENT_RECEIVED,
    CURRENCY_USD,
    Client,
    ClientFundClassification,
    ClientPayment,
    FinancialAccount,
    FUND_PURPOSE_ACCIDENTAL_CREDIT,
    JournalEntry,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    PostingRecord,
)

REVENUE = "4000"


def _make_owner():
    return User.objects.create_user(username="owner", password="test-password-12345")


class JournalUiTest(TestCase):
    def setUp(self):
        _make_owner()
        self.client.login(username="owner", password="test-password-12345")
        self.bank = FinancialAccount.objects.create(
            name="Business Checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_BUSINESS,
        )
        ledger.ensure_chart()
        self.bank_code = LedgerAccount.objects.get(source_account=self.bank).code
        self.acme = Client.objects.create(name="Acme")
        self.source = {"kind": "statement", "ref": "stmt-aug-2026"}

    # helpers (same synthetic fixtures as core.tests_m4_005) -----------------
    def _open_bank(self, balance=100000, on=datetime.date(2026, 8, 31)):
        return cv.record_opening_position(
            account=self.bank, closing_balance_cents=balance, economic_date=on,
            source_ref=self.source, reviewer="owner",
        )

    def _backfill_200(self, on=datetime.date(2026, 2, 15)):
        return cv.record_backfill_batch(
            account=self.bank, anchor_date=datetime.date(2026, 8, 31), batch_key="bf-2026",
            items=[{
                "event_key": "recv-200",
                "economic_date": on,
                "reason": "reviewed earlier receipt",
                "source_ref": {"kind": "invoice", "ref": "inv-200"},
                "lines": [
                    {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk, "direction": "debit", "amount_cents": 20000},
                    {"account_id": LedgerAccount.objects.get(code=REVENUE).pk, "direction": "credit", "amount_cents": 20000},
                ],
            }],
            reviewer="owner",
        )

    def _counts(self):
        return JournalEntry.objects.count(), PostingRecord.objects.count()

    def _receipt(self, amount_cents, request_id):
        return ClientPayment.objects.create(
            client=self.acme, request_id=request_id, amount_cents=amount_cents,
            status=CLIENT_PAYMENT_RECEIVED, received_on=datetime.date(2026, 3, 1),
            destination_account=self.bank, recorded_by="owner",
        )

    # 1. Login gate -----------------------------------------------------------
    def test_journal_and_entry_detail_require_login(self):
        opening = self._open_bank()
        self.client.logout()
        response = self.client.get(reverse("journal"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response.url)
        response = self.client.get(reverse("journal_entry", args=[opening.entry_id]))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response.url)
        self.assertEqual(self._counts(), (1, 1))  # anonymous GETs wrote nothing

    # 2. GET never posts; POST is refused ------------------------------------
    def test_journal_get_posts_nothing_and_post_is_refused(self):
        self._open_bank()
        self._backfill_200()
        before = self._counts()
        response = self.client.get(reverse("journal"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._counts(), before)
        response = self.client.post(reverse("journal"))
        self.assertEqual(response.status_code, 405)
        response = self.client.post(reverse("journal_entry", args=[1]))
        self.assertEqual(response.status_code, 405)
        self.assertEqual(self._counts(), before)

    # 3. Exact displayed amounts and balance-only labels ---------------------
    def test_journal_lists_exact_amounts_and_balance_only_labels(self):
        self._open_bank()
        self._backfill_200()
        content = self.client.get(reverse("journal")).content.decode()
        self.assertIn("$1000.00", content)   # $1,000 opening, exact
        self.assertIn("$200.00", content)    # $200 backfilled receipt, exact
        self.assertIn("Opening position", content)
        self.assertIn("Opening bridge", content)
        self.assertIn("balance-only", content)
        self.assertIn("reviewed earlier receipt", content)

    # 4. Trial-balance control diagnostic -------------------------------------
    def test_trial_balance_diagnostic_is_visible_and_balanced(self):
        self._open_bank()
        self._backfill_200()
        content = self.client.get(reverse("journal")).content.decode()
        # Opening 100000 + bridge equity 20000 + receipt bank 20000 per side.
        self.assertIn("Balanced", content)
        self.assertIn("$1400.00", content)
        self.assertIn("Opening Equity", content)
        self.assertIn("Control totals", content)

    # 5. Needs Review queue visible, posted on GET never guessed -------------
    def test_pending_queue_visible_without_posting(self):
        ClientPayment.objects.create(
            client=self.acme, request_id="req-pending", amount_cents=9900,
            status=CLIENT_PAYMENT_RECEIVED, received_on=datetime.date(2026, 3, 1),
            destination_account=None, recorded_by="owner",
        )  # no destination, no classification, no reviewed components
        before = self._counts()
        content = self.client.get(reverse("journal")).content.decode()
        self.assertIn("Needs Review", content)
        self.assertIn("$99.00", content)
        self.assertIn("destination account", content)  # shown missing fact
        self.assertIn("reviewed component amounts", content)
        self.assertEqual(self._counts(), before)  # queue display posts nothing
        self.assertEqual(JournalEntry.objects.count(), 0)

    # 6. Posted vs pending distinction ----------------------------------------
    def test_posted_receipt_shown_in_ledger_not_in_pending_queue(self):
        payment = self._receipt(250000, "req-posted")
        ClientFundClassification.objects.create(
            payment=payment, purpose=FUND_PURPOSE_ACCIDENTAL_CREDIT
        )
        lm.post_receipt(payment=payment, service_cents=250000,
                        actor="owner", reason="customer payment")
        content = self.client.get(reverse("journal")).content.decode()
        self.assertIn("already in the ledger", content)
        self.assertIn(reverse("payment_detail", args=[payment.pk]), content)
        self.assertIn("Nothing confirmed is waiting for review.", content)
        # The posted receipt appears as a journal entry with its exact amount.
        self.assertIn("$2500.00", content)

    # 7. Source links resolve only for recognized, existing kinds ------------
    def test_source_links_only_resolve_recognized_kinds(self):
        self._open_bank()
        batch = self._backfill_200()
        backfilled_entry_id = batch.events[0].entry_id
        content = self.client.get(
            reverse("journal_entry", args=[backfilled_entry_id])
        ).content.decode()
        # "invoice" is a recognized evidence kind but has no in-app page:
        # it renders as reference text, never an invented link.
        self.assertIn("invoice reference: inv-200", content)
        self.assertIn("reference only", content)

        payment = self._receipt(250000, "req-linked")
        ClientFundClassification.objects.create(
            payment=payment, purpose=FUND_PURPOSE_ACCIDENTAL_CREDIT
        )
        posted = lm.post_receipt(payment=payment, service_cents=250000,
                                 actor="owner", reason="customer payment")
        content = self.client.get(
            reverse("journal_entry", args=[posted.entry_id])
        ).content.decode()
        self.assertIn(reverse("payment_detail", args=[payment.pk]), content)
        self.assertIn(f"Client payment #{payment.pk}", content)

        bank_ledger = LedgerAccount.objects.get(code=self.bank_code)
        odd = posting.post_event(
            event_key="evt-odd-source", revision=1, currency=CURRENCY_USD,
            economic_date=datetime.date(2026, 4, 1), actor="owner", reason="unknown evidence kind",
            lines=[
                posting.PostingLine(account_id=bank_ledger.pk, direction="debit", amount_cents=5000, currency=CURRENCY_USD, memo="x"),
                posting.PostingLine(account_id=LedgerAccount.objects.get(code=REVENUE).pk, direction="credit", amount_cents=5000, currency=CURRENCY_USD, memo="y"),
            ],
            source_refs=[{"kind": "totally_unknown", "ref": "zz-9"}],
        )
        content = self.client.get(
            reverse("journal_entry", args=[odd.entry_id])
        ).content.decode()
        # An unrecognized kind renders as text only; no URL is invented for it.
        self.assertIn("totally_unknown reference: zz-9", content)
        self.assertNotIn('href="zz-9', content)
        self.assertNotIn('/journal/zz-9', content)

    # 8. Reversal/replacement lineage and retained history --------------------
    def test_entry_detail_shows_lineage_and_retained_history(self):
        self._open_bank()
        batch = self._backfill_200()
        original_entry_id = batch.events[0].entry_id
        cv.correct_backfill_event(
            account=self.bank, item_event_key="recv-200", target_revision=1,
            replacement_lines=[
                {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk, "direction": "debit", "amount_cents": 15000},
                {"account_id": LedgerAccount.objects.get(code=REVENUE).pk, "direction": "credit", "amount_cents": 15000},
            ],
            reviewer="owner", reason="receipt was $150 not $200",
            anchor_date=datetime.date(2026, 8, 31),
        )
        original = JournalEntry.objects.get(pk=original_entry_id)
        replacement = original.replaced_by.first()
        self.assertIsNotNone(replacement)
        reversal = next(e for e in original.reversed_by.all() if e.entry_type == "reversal")

        before = self._counts()
        content = self.client.get(reverse("journal_entry", args=[original.pk])).content.decode()
        self.assertIn("reversed by", content)
        self.assertIn("replaced by", content)
        self.assertIn(reverse("journal_entry", args=[replacement.pk]), content)
        self.assertIn("$200.00", content)  # the original exact amount is retained
        content = self.client.get(reverse("journal_entry", args=[reversal.pk])).content.decode()
        self.assertIn("reverses", content)
        self.assertIn(reverse("journal_entry", args=[original.pk]), content)
        content = self.client.get(reverse("journal_entry", args=[replacement.pk])).content.decode()
        self.assertIn("replaces", content)
        self.assertIn("$150.00", content)
        self.assertIn(reverse("journal_entry", args=[original.pk]), content)
        self.assertEqual(self._counts(), before)  # inspection posted nothing

    # 9. Invalid filters are reported, never guessed, never written ----------
    def test_invalid_filters_reported_without_writes(self):
        self._open_bank()
        before = self._counts()
        response = self.client.get(reverse("journal"), {"date_from": "not-a-date"})
        content = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertIn("YYYY-MM-DD", content)
        response = self.client.get(reverse("journal"), {"account": "999999"})
        self.assertIn("Unknown account filter", response.content.decode())
        self.assertEqual(self._counts(), before)

    # 10. Plain top-down navigation entry point -------------------------------
    def test_journal_link_in_main_navigation(self):
        content = self.client.get(reverse("home")).content.decode()
        self.assertIn(reverse("journal"), content)
        self.assertIn(">Journal</a>", content)

    # --- Review-finding regressions -----------------------------------------

    def _reanchor_to_january(self):
        """Reviewed reanchor of the synthetic fixture: opening reversed and
        replaced, and the now-inside-window bridge explicitly removed."""
        cv.reanchor(
            account=self.bank, new_anchor_date=datetime.date(2026, 1, 1),
            new_closing_balance_cents=80000, reviewer="owner",
            reason="reanchor to verified January 1",
            source_ref={"kind": "statement", "ref": "stmt-jan-2026"},
        )

    # 11. The current anchor survives a reviewed reanchor ---------------------
    def test_current_anchor_survives_reanchor(self):
        old_opening = self._open_bank()
        self._backfill_200()
        self._reanchor_to_january()

        anchors = cv.current_opening_anchors()
        # Exactly one current anchor, for the account that has an opening.
        self.assertEqual([a["account"].pk for a in anchors], [self.bank.pk])
        current = JournalEntry.objects.get(pk=anchors[0]["entry_id"])
        # It is the current revision of the stable opening event lineage: the
        # linked correction posted by the reanchor, dated at the new anchor.
        self.assertEqual(current.entry_type, "correction")
        self.assertEqual(current.economic_date, datetime.date(2026, 1, 1))
        self.assertEqual(anchors[0]["entry_type"], "correction")
        self.assertGreater(anchors[0]["revision"], 1)
        superseded = JournalEntry.objects.get(pk=old_opening.entry_id)
        self.assertEqual(current.pk, superseded.replaced_by.first().pk)
        # A superseded checkpoint and a removal reversal are never "current".
        self.assertNotIn(old_opening.entry_id, [a["entry_id"] for a in anchors])
        for entry in JournalEntry.objects.filter(entry_type="reversal"):
            self.assertNotIn(entry.pk, [a["entry_id"] for a in anchors])

        before = self._counts()
        content = self.client.get(reverse("journal")).content.decode()
        # Coverage status does not silently disappear after the reanchor.
        self.assertIn("Coverage is partial.", content)
        self.assertIn(
            f'href="{reverse("journal_entry", args=[current.pk])}">Business Checking</a> at Jan. 1, 2026',
            content,
        )
        self.assertIn("current revision of a reviewed reanchor", content)
        self.assertEqual(self._counts(), before)  # reading coverage posts nothing

    # 12. Balance-only identity follows the whole correction chain ------------
    def test_corrected_opening_and_bridge_keep_balance_only_identity(self):
        old_opening = self._open_bank()
        self._backfill_200()
        self._reanchor_to_january()

        superseded = JournalEntry.objects.get(pk=old_opening.entry_id)
        corrected = superseded.replaced_by.first()
        opening_reversal = next(
            e for e in superseded.reversed_by.all() if e.entry_type == "reversal"
        )
        bridge = JournalEntry.objects.get(entry_type="bridge")
        bridge_removal = next(e for e in bridge.reversed_by.all() if e.entry_type == "reversal")
        self.assertIsNotNone(corrected)

        rows = {row["entry_id"]: row for row in cv.inspect_journal()}
        for entry, root_type in (
            (superseded, "opening"),
            (corrected, "opening"),
            (opening_reversal, "opening"),
            (bridge, "bridge"),
            (bridge_removal, "bridge"),
        ):
            row = rows[entry.pk]
            self.assertTrue(row["balance_only"], f"entry {entry.pk} lost balance-only identity")
            self.assertEqual(row["balance_only_root_type"], root_type)
            self.assertEqual(row["balance_only_root_entry_id"], bridge.pk if root_type == "bridge" else superseded.pk)
            # The single-entry form agrees with the batch form.
            identity = cv.balance_only_identity(entry)
            self.assertIsNotNone(identity)
            self.assertEqual(identity["root_type"], root_type)
        # The ordinary backfilled event is not balance-only.
        backfilled = next(r for r in rows.values() if r["entry_type"] == "normal")
        self.assertFalse(backfilled["balance_only"])
        self.assertIsNone(backfilled["balance_only_root_type"])

        before = self._counts()
        content = self.client.get(reverse("journal")).content.decode()
        # Labels keep the checkpoint identity instead of looking like a posting.
        self.assertIn("Corrected opening position", content)
        self.assertIn("Reversal of the opening position", content)
        self.assertIn("Reversal of the opening bridge", content)
        # Control totals still exclude the whole balance-only chain: the only
        # operating income in this ledger is the single $200 backfilled receipt.
        self.assertIn("including their linked corrections and reversals", content)
        diagnostic = cv.trial_balance()
        self.assertTrue(diagnostic["balanced"])
        self.assertEqual(diagnostic["income_net_cents"], 20000)
        self.assertEqual(diagnostic["expense_net_cents"], 0)
        self.assertGreaterEqual(diagnostic["balance_only_entry_count"], 5)
        self.assertEqual(self._counts(), before)

        # The entry detail of a non-root chain member explains where the
        # identity comes from and links back to the checkpoint.
        content = self.client.get(reverse("journal_entry", args=[corrected.pk])).content.decode()
        self.assertIn("balance-only", content)
        self.assertIn("Corrected opening position", content)
        self.assertIn("roots at the opening checkpoint", content)
        self.assertIn(reverse("journal_entry", args=[superseded.pk]), content)
        content = self.client.get(reverse("journal_entry", args=[bridge_removal.pk])).content.decode()
        self.assertIn("Reversal of the opening bridge", content)
        self.assertIn(reverse("journal_entry", args=[bridge.pk]), content)

    # 13. Appended evidence is shown without editing the entry ----------------
    def test_appended_evidence_is_visible_and_originals_retained(self):
        self._open_bank()
        self._backfill_200()  # gives a real event_key to reference
        payment = self._receipt(250000, "req-append")
        ClientFundClassification.objects.create(
            payment=payment, purpose=FUND_PURPOSE_ACCIDENTAL_CREDIT
        )
        posted = lm.post_receipt(payment=payment, service_cents=250000,
                                 actor="owner", reason="customer payment")
        entry = JournalEntry.objects.get(pk=posted.entry_id)
        original_refs = copy.deepcopy(entry.source_refs)
        record = PostingRecord.objects.filter(entry=entry).first()
        self.assertIsNotNone(record)

        # Appending evidence touches only the posting lineage.
        record.attach_evidence({"kind": "statement", "ref": "stmt-aug-2026-line-14"})
        record.attach_evidence({"kind": "bridge_of", "ref": "recv-200"})
        entry.refresh_from_db()
        self.assertEqual(entry.source_refs, original_refs)  # the entry was never edited

        before = self._counts()
        content = self.client.get(reverse("journal_entry", args=[entry.pk])).content.decode()
        # Original evidence is still there, in its own section.
        self.assertIn("Recorded when this entry was posted", content)
        self.assertIn(f"Client payment #{payment.pk}", content)
        # Appended evidence is distinguishable from the originals.
        self.assertIn("Appended to the posting lineage afterwards", content)
        self.assertIn("never edited", content)
        self.assertIn("stmt-aug-2026-line-14", content)
        self.assertIn("appended later", content)
        self.assertEqual(content.count("appended later"), 2)
        # A recognized appended kind naming an existing record gets a real link;
        # an unrecognized one stays plain reference text.
        backfilled_entry_id = next(
            r["entry_id"] for r in cv.inspect_journal() if r["description"] == "reviewed earlier receipt"
        )
        self.assertIn(reverse("journal_entry", args=[backfilled_entry_id]), content)
        self.assertIn("Bridge of journal entry #", content)
        self.assertIn("reference only", content)
        self.assertNotIn('href="stmt-aug-2026-line-14', content)

        # A duplicate append of an original source is not shown twice.
        record.refresh_from_db()
        record.attach_evidence({"kind": "m3_receipt", "ref": str(payment.pk)})
        content = self.client.get(reverse("journal_entry", args=[entry.pk])).content.decode()
        self.assertEqual(content.count(f"Client payment #{payment.pk}"), 1)
        self.assertEqual(content.count("appended later"), 2)
        entry.refresh_from_db()
        self.assertEqual(entry.source_refs, original_refs)
        self.assertEqual(self._counts(), before)  # viewing evidence posted nothing

    # 14. Entries with no posting lineage render honestly ---------------------
    def test_entry_detail_without_evidence_is_explicit(self):
        entry_id = self._open_bank().entry_id
        content = self.client.get(reverse("journal_entry", args=[entry_id])).content.decode()
        self.assertIn("Recorded when this entry was posted", content)
        self.assertIn("opening_checkpoint reference: stmt-aug-2026", content)
        self.assertNotIn("Appended to the posting lineage afterwards", content)

    # 15. A verified zero balance stays visible coverage, without a fake link --
    def test_zero_balance_checkpoint_stays_visible_in_coverage(self):
        result = cv.record_opening_position(
            account=self.bank, closing_balance_cents=0,
            economic_date=datetime.date(2026, 8, 31),
            source_ref=self.source, reviewer="owner",
        )
        self.assertIsNone(result.entry_id)
        self._backfill_200()

        before = self._counts()
        content = self.client.get(reverse("journal")).content.decode()
        self.assertIn("Coverage is partial.", content)
        # The zero checkpoint is reported from preserved metadata, and it is not
        # rendered as a link to a journal entry that does not exist.
        self.assertIn(
            "Business Checking (reviewed zero balance, no journal line) at Aug. 31, 2026",
            content,
        )
        self.assertEqual(self._counts(), before)  # reading coverage posts nothing

        # A reviewed reanchor to a zero balance keeps the coverage claim visible.
        cv.reanchor(
            account=self.bank, new_anchor_date=datetime.date(2026, 1, 1),
            new_closing_balance_cents=0, reviewer="owner",
            reason="reanchor to a verified zero balance",
            source_ref={"kind": "statement", "ref": "stmt-jan-2026"},
        )
        before = self._counts()
        content = self.client.get(reverse("journal")).content.decode()
        self.assertIn(
            "Business Checking (reviewed zero balance, no journal line) at Jan. 1, 2026",
            content,
        )
        self.assertIn("current revision of a reviewed reanchor", content)
        self.assertEqual(self._counts(), before)
