"""M6-004 remediation: a confirmed historical expense is visible in the backfill history.

An independent review found that a confirmed historical-expense batch left no durable
item row, so the guided backfill history — the page that names what each reviewed batch
actually posted — reported nothing about it. The seam now writes a
``HistoricalExpenseBatchItem``, and this file checks that the read model and the history
page show it: the split the batch originally reviewed, the classification, split and
expense category that currently stand, the event and opening bridge it posted, the
statement rows attached to that posting, the immutable ``HistoricalExpenseCorrection``
ancestry recorded against the item, and the guided correction this page offers over a
supported historical expense.

The receipt history is checked too, because it is the behavior this extension had to
leave alone: the same rows, the same keys, the same order, the same correction link.

Synthetic fixtures only: no real books, no real statement rows, no network.
"""

from __future__ import annotations

import uuid
from datetime import date

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from . import historical_batch as hb
from . import historical_expense_corrections as hxcorr
from .models import (
    ACCOUNT_TYPE_CREDIT_CARD,
    CLIENT_PAYMENT_RECEIVED,
    Client,
    ClientPayment,
    EXPENSE_CLASS_BUSINESS,
    EXPENSE_CLASS_MIXED,
    HistoricalBatchItem,
    HistoricalExpenseBatchItem,
    PeriodImpact,
    PostingRecord,
    StatementReconciliation,
)
from .tests_m6_historical_expense import PRE_ANCHOR, HistoricalExpenseTestBase

RECEIPT_EARLY = date(2026, 8, 10)
RECEIPT_LATE = date(2026, 8, 20)


class BackfillHistoryFixtures:
    """The two confirmed-backfill fixtures both history test classes drive: one reviewed
    guided receipt batch and one reviewed historical-expense confirmation, each against
    the same verified checkpoint. Mixed in, not a test case of its own."""

    def confirm_expense(self, account, *, on=PRE_ANCHOR, gross=79500,
                        classification=EXPENSE_CLASS_BUSINESS, business=None,
                        personal=0, description="Old supplier"):
        """One reviewed pre-anchor register purchase, confirmed once.

        The caller records the account's verified checkpoint first, exactly as the M6-004
        tests do: one confirmation per checkpoint, never a second opening position.
        A card statement shows spending as a rise in the card balance, so the signed
        amount follows the account type.
        """
        signed = gross if account.account_type == ACCOUNT_TYPE_CREDIT_CARD else -gross
        movement = self.movement(account, signed, on=on, description=description)
        req = self.request(classification=classification,
                           business_cents=business if business is not None else gross,
                           personal_cents=personal, expense_ledger=self.category,
                           capture_date=on, vendor=description)
        plan = self.preview(movement, req)
        self.assertTrue(plan.ok, plan.blocked)
        return movement, req, plan, self.confirm(movement, req, plan)

    def receipt(self, amount_cents, on):
        return ClientPayment.objects.create(
            client=Client.objects.create(name=f"Client {on.isoformat()}"),
            request_id=f"req-{on.isoformat()}-{amount_cents}",
            amount_cents=amount_cents, status=CLIENT_PAYMENT_RECEIVED,
            received_on=on, destination_account=self.bank, recorded_by="owner",
            reference=f"bank-deposit-{on.isoformat()}")

    def confirm_receipts(self, *amounts_on):
        """One reviewed guided batch over the given (amount, date) receipts."""
        payments = [self.receipt(amount_cents, on) for amount_cents, on in amounts_on]
        selections = [{"payment_id": payment.pk,
                       "components": {"service_cents": payment.amount_cents,
                                      "reimbursement_cents": 0, "credit_cents": 0,
                                      "advance_cents": 0}} for payment in payments]
        plan = hb.preview_historical_batch(account=self.bank, selections=selections,
                                           reviewer="owner")
        self.assertTrue(plan.ok, plan.blocked)
        hb.confirm_historical_batch(self.bank, selections, "owner",
                                    "these receipts belong in the opening history",
                                    plan.signature)
        return payments

    def history_state(self, account):
        return {
            "counts": self.counts(),
            "expense_items": HistoricalExpenseBatchItem.objects.count(),
            "receipt_items": HistoricalBatchItem.objects.count(),
            "impacts": PeriodImpact.objects.count(),
            "reconciliations": [(row.pk, row.status, row.prior_review)
                                for row in StatementReconciliation.objects.all()],
            "rows": hb.historical_batch_backfill_history(account),
        }

    def correct(self, item, *, classification, business_cents, personal_cents,
                ledger=None, reviewer="synthetic owner"):
        """Preview and confirm one historical-expense correction through the seam.

        The page under test drives the same two service calls its own guided page
        does; the history file checks what the read model reports afterwards."""
        ledger_obj = ledger if ledger is not None else self.category
        request_id = uuid.uuid4()
        plan = hxcorr.prepare_historical_expense_correction(
            item.pk, request_id=request_id, classification=classification,
            business_cents=business_cents, personal_cents=personal_cents,
            expense_ledger_id=ledger_obj.pk,
            reason="I reviewed the statement row again: the split was wrong.")
        recorded = hxcorr.confirm_historical_expense_correction(
            item.pk, request_id=request_id, classification=classification,
            business_cents=business_cents, personal_cents=personal_cents,
            expense_ledger_id=ledger_obj.pk, reviewer=reviewer, reason=plan.reason,
            expected_digest=plan.digest)
        return plan, recorded


class HistoricalExpenseHistoryReadTests(BackfillHistoryFixtures, HistoricalExpenseTestBase):
    """The read model behind the history page, checked against the durable item row."""

    # --- the expense row itself -------------------------------------------------
    def test_a_confirmed_historical_expense_is_one_row_of_the_backfill_history(self):
        self.checkpoint(self.bank)
        movement, _req, _plan, result = self.confirm_expense(self.bank)
        rows = hb.historical_batch_backfill_history(self.bank)
        self.assertEqual(len(rows), 1, "the confirmed batch left nothing to read back")
        row = rows[0]
        self.assertEqual(row["kind"], "expense")
        # It is not a receipt row: it has no ClientPayment, so the payment-keyed
        # correction command can never be offered over it.
        self.assertIsNone(row["payment_id"])
        self.assertEqual(row["client_name"], "")
        self.assertIsNone(row["current_components"])
        self.assertEqual(row["corrections"], [])
        self.assertFalse(row["corrected"])
        # What the batch reviewed and what stands now, read from the durable item.
        self.assertEqual(row["batch_key"], result.batch_key)
        self.assertEqual(row["event_key"], result.event_key)
        self.assertEqual(row["event_key"], f"evt-expense-{result.capture_id}")
        self.assertEqual(row["economic_date"], PRE_ANCHOR)
        self.assertEqual(row["recorded_amount_cents"], 79500)
        self.assertEqual(row["batch_amount_cents"], 79500)
        self.assertEqual(row["current_amount_cents"], 79500)
        # The posting chain this confirmation actually wrote.
        self.assertEqual(row["revision"], result.revision)
        self.assertEqual(row["entry_id"], PostingRecord.objects.get(
            event_key=result.event_key, revision=result.revision).entry_id)
        self.assertEqual(row["bridge_entry_id"], result.bridge_entry_id)
        # The reviewed facts the event was derived from.
        self.assertEqual(row["movement_id"], movement.pk)
        self.assertEqual(row["capture_token"], result.capture_token)
        self.assertEqual(row["classification"], EXPENSE_CLASS_BUSINESS)
        self.assertEqual(row["business_cents"], 79500)
        self.assertEqual(row["personal_cents"], 0)
        self.assertEqual(row["expense_ledger_code"], "5000")
        self.assertEqual(row["reviewed_by"], "synthetic owner")
        # The statement rows attached to the posting, read back from the durable links.
        self.assertEqual(
            row["statement_refs"],
            sorted(ref for kind, ref in self.evidence_refs(result.posting_record_id)
                   if kind == "csv_row"))
        self.assertTrue(row["statement_refs"])

    def test_the_expense_row_reports_the_split_the_batch_reviewed(self):
        self.checkpoint(self.card, balance=0)
        movement, _req, _plan, _result = self.confirm_expense(
            self.card, gross=10000, classification=EXPENSE_CLASS_MIXED,
            business=6000, personal=4000, description="Copier rental")
        row = hb.historical_batch_backfill_history(self.card)[0]
        self.assertEqual(row["kind"], "expense")
        self.assertEqual(row["economic_date"], PRE_ANCHOR)
        self.assertEqual(row["recorded_amount_cents"], 10000)
        self.assertEqual(row["business_cents"], 6000)
        self.assertEqual(row["personal_cents"], 4000)
        self.assertEqual(row["expense_ledger_code"], "5000")
        self.assertEqual(row["movement_id"], movement.pk)
        # The card's own balance-only bridge keeps its verified checkpoint balanced.
        self.assertIsNotNone(row["bridge_entry_id"])

    def test_a_recorded_correction_shows_original_and_current_facts_and_its_ancestry(self):
        self.checkpoint(self.card, balance=0)
        movement, _req, _plan, _result = self.confirm_expense(
            self.card, gross=10000, classification=EXPENSE_CLASS_MIXED,
            business=6000, personal=4000, description="Copier rental")
        item = HistoricalExpenseBatchItem.objects.get(movement=movement)
        before = self.history_state(self.card)
        original_entry_id = item.entry_id
        _plan, recorded = self.correct(item, classification=EXPENSE_CLASS_MIXED,
                                       business_cents=7000, personal_cents=3000)
        row = hb.historical_batch_backfill_history(self.card)[0]
        # Original facts stay named; current facts are the recorded correction's.
        self.assertEqual(row["original_classification"], EXPENSE_CLASS_MIXED)
        self.assertEqual(row["original_business_cents"], 6000)
        self.assertEqual(row["original_personal_cents"], 4000)
        self.assertEqual(row["original_expense_ledger_code"], "5000")
        self.assertEqual(row["classification"], EXPENSE_CLASS_MIXED)
        self.assertEqual(row["business_cents"], 7000)
        self.assertEqual(row["personal_cents"], 3000)
        self.assertTrue(row["corrected"])
        # The posting identity that stands now is the corrected revision.
        self.assertEqual(row["revision"], recorded.revision)
        self.assertEqual(row["entry_id"], recorded.entry_id)
        self.assertEqual(row["bridge_entry_id"], recorded.bridge_entry_id)
        self.assertNotEqual(row["entry_id"], item.entry_id)
        # The immutable ancestry, oldest first, naming what stood before each row.
        corrections = row["corrections"]
        self.assertEqual(len(corrections), 1)
        ancestry = corrections[0]
        self.assertEqual(ancestry.previous_revision,
                         PostingRecord.objects.get(entry_id=item.entry_id).revision)
        self.assertEqual(ancestry.revision, recorded.revision)
        self.assertEqual(ancestry.previous_business_cents, 6000)
        self.assertEqual(ancestry.business_cents, 7000)
        self.assertEqual(ancestry.previous_classification, EXPENSE_CLASS_MIXED)
        self.assertEqual(ancestry.classification, EXPENSE_CLASS_MIXED)
        self.assertEqual(ancestry.previous_expense_ledger_id, self.category.pk)
        self.assertEqual(ancestry.expense_ledger_id, self.category.pk)
        self.assertEqual(ancestry.request_id, recorded.request_id)
        self.assertEqual(ancestry.reviewer, "synthetic owner")
        # The original batch item and its accepted review are untouched.
        item.refresh_from_db()
        self.assertEqual(item.expense_review.business_cents, 6000)
        self.assertEqual(item.expense_review.personal_cents, 4000)
        self.assertEqual(item.entry_id, original_entry_id)
        self.assertEqual(self.history_state(self.card)["expense_items"],
                         before["expense_items"])

    def test_two_corrections_report_their_revision_chain_in_order(self):
        self.checkpoint(self.card, balance=0)
        movement, _req, _plan, _result = self.confirm_expense(
            self.card, gross=10000, classification=EXPENSE_CLASS_MIXED,
            business=6000, personal=4000, description="Copier rental")
        item = HistoricalExpenseBatchItem.objects.get(movement=movement)
        self.correct(item, classification=EXPENSE_CLASS_MIXED,
                     business_cents=7000, personal_cents=3000)
        _second_plan, second = self.correct(item, classification=EXPENSE_CLASS_BUSINESS,
                                            business_cents=10000, personal_cents=0)
        row = hb.historical_batch_backfill_history(self.card)[0]
        chain = [(correction.previous_revision, correction.revision)
                 for correction in row["corrections"]]
        # Each correction consumes its own linked reversal revision, exactly as the
        # accepted seam posts them: original, reversal, replacement.
        self.assertEqual(chain, [(1, 3), (3, 5)])
        self.assertEqual(row["business_cents"], 10000)
        self.assertEqual(row["personal_cents"], 0)
        self.assertEqual(row["classification"], EXPENSE_CLASS_BUSINESS)
        self.assertEqual(row["original_business_cents"], 6000)
        self.assertEqual(row["revision"], second.revision)
        self.assertEqual(row["reviewed_by"], "synthetic owner")

    def test_the_history_read_writes_nothing_and_repeats_itself_exactly(self):
        self.checkpoint(self.bank)
        self.confirm_expense(self.bank)
        before = self.history_state(self.bank)
        first = hb.historical_batch_backfill_history(self.bank)
        second = hb.historical_batch_backfill_history(self.bank)
        self.assertEqual(first, second)
        state = self.history_state(self.bank)
        self.assertEqual(state["counts"], before["counts"])
        self.assertEqual(state["expense_items"], before["expense_items"])
        self.assertEqual(state["impacts"], before["impacts"])
        self.assertEqual(state["reconciliations"], before["reconciliations"])

    def test_a_replayed_confirmation_still_reports_one_expense_row(self):
        self.checkpoint(self.bank)
        movement, req, plan, _first = self.confirm_expense(self.bank)
        again = self.confirm(movement, req, plan)
        self.assertTrue(again.replayed)
        rows = hb.historical_batch_backfill_history(self.bank)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["batch_key"], again.batch_key)

    def test_history_reports_an_expense_item_not_a_receipt_item(self):
        self.checkpoint(self.bank)
        self.confirm_expense(self.bank)
        self.assertEqual(HistoricalExpenseBatchItem.objects.count(), 1)
        self.assertEqual(list(HistoricalBatchItem.objects.filter(
            batch__account=self.bank)), [])

    # --- the receipt history this extension had to leave alone -------------------
    def test_receipt_rows_keep_their_keys_order_and_correction_identity(self):
        self.checkpoint(self.bank)
        payments = self.confirm_receipts((20000, RECEIPT_EARLY), (30000, RECEIPT_LATE))
        rows = hb.historical_batch_backfill_history(self.bank)
        self.assertEqual([row["kind"] for row in rows], ["receipt", "receipt"])
        self.assertEqual([row["payment_id"] for row in rows],
                         [payment.pk for payment in payments])
        self.assertEqual([row["economic_date"] for row in rows],
                         [RECEIPT_EARLY, RECEIPT_LATE])
        for row in rows:
            self.assertIsNotNone(row["current_components"])
            self.assertEqual(row["corrections"], [])
            self.assertIn("recorded_amount_cents", row)
            self.assertIn("current_evidence", row)
        self.assertEqual(HistoricalBatchItem.objects.count(), 2)
        self.assertEqual(HistoricalExpenseBatchItem.objects.count(), 0)

    def test_expense_and_receipt_rows_share_one_history_in_economic_date_order(self):
        # A receipt, then an expense, then a later receipt: one list, ordered by the
        # economic date each source actually posted on.
        self.checkpoint(self.bank)
        payments = self.confirm_receipts((20000, RECEIPT_EARLY), (30000, RECEIPT_LATE))
        self.confirm_expense(self.bank)
        rows = hb.historical_batch_backfill_history(self.bank)
        self.assertEqual([row["kind"] for row in rows], ["receipt", "expense", "receipt"])
        self.assertEqual([row["economic_date"] for row in rows],
                         [RECEIPT_EARLY, PRE_ANCHOR, RECEIPT_LATE])
        self.assertEqual(rows[0]["payment_id"], payments[0].pk)
        self.assertEqual(rows[2]["payment_id"], payments[1].pk)
        self.assertIsNone(rows[1]["payment_id"])
        # Each row names its own reviewed batch, and the guided batch never claimed the
        # register purchase as a receipt.
        self.assertNotEqual(rows[1]["batch_key"], rows[0]["batch_key"])
        self.assertEqual(HistoricalBatchItem.objects.count(), 2)
        self.assertEqual(HistoricalExpenseBatchItem.objects.count(), 1)

    def test_an_account_with_no_confirmed_batch_reports_no_rows(self):
        self.checkpoint(self.bank)
        self.assertEqual(hb.historical_batch_backfill_history(self.bank), [])


class HistoricalExpenseHistoryPageTests(BackfillHistoryFixtures, HistoricalExpenseTestBase):
    """The history page itself: it reports an expense row and offers its guided correction."""

    def setUp(self):
        super().setUp()
        User.objects.create_user(username="owner", password="test-password-12345")
        self.client.login(username="owner", password="test-password-12345")

    def page(self, account):
        return self.client.get(reverse("historical_backfill_history",
                                       args=[account.pk])).content.decode("utf-8")

    def test_the_history_page_requires_login_and_writes_nothing(self):
        self.checkpoint(self.bank)
        self.confirm_expense(self.bank)
        before = self.history_state(self.bank)
        self.client.logout()
        response = self.client.get(reverse("historical_backfill_history",
                                           args=[self.bank.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response.url)
        self.assertEqual(self.history_state(self.bank), before)

    def test_the_page_names_the_reviewed_expense_and_its_chain(self):
        self.checkpoint(self.card, balance=0)
        _movement, _req, _plan, result = self.confirm_expense(
            self.card, gross=10000, classification=EXPENSE_CLASS_MIXED,
            business=6000, personal=4000, description="Copier rental")
        before = self.counts()
        content = self.page(self.card)
        self.assertIn("Reviewed historical expense", content)
        self.assertIn("$100.00", content)
        self.assertIn("Business part — expense category 5000", content)
        self.assertIn("$60.00", content)
        self.assertIn("$40.00", content)
        self.assertIn(result.batch_key, content)
        self.assertIn(result.event_key, content)
        self.assertIn(result.capture_token, content)
        self.assertIn("opening bridge entry", content)
        # Opening the history is not a posting path.
        self.assertEqual(self.counts(), before)

    def test_the_page_offers_the_guided_correction_for_an_expense_row(self):
        self.checkpoint(self.bank)
        movement, _req, _plan, _result = self.confirm_expense(self.bank)
        item = HistoricalExpenseBatchItem.objects.get(movement=movement)
        content = self.page(self.bank)
        self.assertIn("Reviewed historical expense", content)
        # The misleading "not offered yet / OPEN on the roadmap" copy is gone, and the
        # payment-keyed receipt correction is still never offered over an expense row.
        self.assertNotIn("is not offered yet", content)
        self.assertNotIn("OPEN item on the M6 roadmap", content)
        self.assertNotIn("Correct this source against its evidence", content)
        self.assertIn("Correct this historical expense against the statement", content)
        self.assertIn(reverse("historical_expense_correction",
                             args=[self.bank.pk, item.pk]), content)
        self.assertNotIn(reverse("historical_backfill_correction",
                                 args=[self.bank.pk, 0]), content)

    def test_the_page_shows_original_and_current_facts_and_the_correction_ancestry(self):
        self.checkpoint(self.card, balance=0)
        movement, _req, _plan, _result = self.confirm_expense(
            self.card, gross=10000, classification=EXPENSE_CLASS_MIXED,
            business=6000, personal=4000, description="Copier rental")
        item = HistoricalExpenseBatchItem.objects.get(movement=movement)
        _plan, recorded = self.correct(item, classification=EXPENSE_CLASS_MIXED,
                                       business_cents=7000, personal_cents=3000)
        before = self.history_state(self.card)
        content = self.page(self.card)
        # Original and current split named side by side, and the recorded ancestry.
        self.assertIn("$60.00 (5000)", content)
        # The rendered ancestry names what stood before and what the correction put in
        # place, on its own revision badge.
        self.assertIn("$60.00 / $40.00", content)
        self.assertIn("$70.00 / $30.00", content)
        self.assertIn("revision 1 → 3", content)
        self.assertIn(str(recorded.request_id), content)
        self.assertIn("Reviewed corrections of this source", content)
        self.assertIn("now standing as", content)
        # Reading the page is not a correction path.
        self.assertEqual(self.history_state(self.card), before)

    def test_the_page_still_offers_the_correction_for_a_receipt_source(self):
        self.checkpoint(self.bank)
        payments = self.confirm_receipts((20000, RECEIPT_EARLY))
        self.confirm_expense(self.bank)
        content = self.page(self.bank)
        self.assertIn("Reviewed historical expense", content)
        # Exactly one correction link: the receipt source the batch recorded.
        self.assertEqual(content.count("Correct this source against its evidence"), 1)
        self.assertIn(reverse("historical_backfill_correction",
                             args=[self.bank.pk, payments[0].pk]), content)
        self.assertEqual(HistoricalExpenseBatchItem.objects.count(), 1)

    def test_opening_the_page_records_nothing(self):
        self.checkpoint(self.bank)
        self.confirm_expense(self.bank)
        self.confirm_receipts((20000, RECEIPT_EARLY))
        before = self.history_state(self.bank)
        for _ in range(2):
            self.page(self.bank)
        self.assertEqual(self.history_state(self.bank), before)
