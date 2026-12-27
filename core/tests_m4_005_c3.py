"""M4-005 C3: guided source-backed historical batches and bridges.

Controlling documents: M4_EXECUTION_PLAN.md C3, M4_005_TICKET.md Contract +
Synthetic acceptance, M0_CUTOVER_CONTRACT.md (Registers/checkpoints/backfill,
Coverage), M0_ACCOUNTING_CONTRACT.md, V1_PORTABILITY.md (stable IDs, source
links, correction history).

These tests drive the *real* guided seam: a confirmed M3 receipt carrying
accepted C1a reviewed component facts, selected against a verified opening
checkpoint, previewed read-only, then confirmed through one signed atomic
command. The browser never supplies an event key, revision, journal line or
anchor: every posting fact is derived from the accepted source review and the
canonical checkpoint. Money is integer cents.
"""
from datetime import date
from unittest import mock

import threading

from django.db import connections
from django.db.models import Sum
from django.test import TestCase, TransactionTestCase

from core import historical_batch as hb
from core import funds as funds_service
from core import ledger, ledger_cutover as cv
from core import payments as payment_service
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    APPLICATION_APPLIED,
    CLIENT_PAYMENT_RECEIVED,
    Client,
    ClientPayment,
    FinancialAccount,
    HistoricalBackfillBatch,
    HistoricalBatchCorrection,
    HistoricalBatchItem,
    Invoice,
    INVOICE_STATUS_FINALIZED,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_PERSONAL,
    PaymentApplication,
    PostingRecord,
    ReceiptComponentReview,
    RefundIntent,
    StatementReconciliation,
)

REVENUE = "4000"
OPENING_EQUITY = "3000"
ANCHOR = date(2026, 8, 31)
RECEIPT_DATE = date(2026, 2, 15)


def _fa(name, account_type=ACCOUNT_TYPE_CHECKING, ownership=OWNERSHIP_BUSINESS):
    return FinancialAccount.objects.create(
        name=name, account_type=account_type, ownership=ownership
    )


class GuidedSourceBatchTests(TestCase):
    """Synthetic acceptance 1: a $1,000 August 31 business-bank checkpoint plus
    one earlier reviewed $200 receipt posts once, with a linked balance-only
    bridge that keeps the verified August 31 balance at $1,000."""

    def setUp(self):
        self.client = Client.objects.create(name="Acme")
        self.bank = _fa("Business Checking")
        ledger.ensure_chart()
        self.bank_code = LedgerAccount.objects.get(source_account=self.bank).code
        cv.record_opening_position(
            account=self.bank,
            closing_balance_cents=100000,
            economic_date=ANCHOR,
            source_ref={"kind": "statement", "ref": "stmt-aug-2026"},
            reviewer="owner",
        )

    # --- fixture: a confirmed receipt carrying accepted review facts ---------
    def _receipt(self, amount_cents=20000, on=RECEIPT_DATE, **overrides):
        fields = {
            "client": self.client,
            "request_id": f"req-{amount_cents}-{on}",
            "amount_cents": amount_cents,
            "status": CLIENT_PAYMENT_RECEIVED,
            "received_on": on,
            "destination_account": self.bank,
            "recorded_by": "owner",
            "reference": "bank-deposit-2026-02-15",
        }
        fields.update(overrides)
        return ClientPayment.objects.create(**fields)

    def _selection(self, payment, service=20000, reimbursement=0, credit=0, advance=0):
        return {
            "payment_id": payment.pk,
            "components": {
                "service_cents": service,
                "reimbursement_cents": reimbursement,
                "credit_cents": credit,
                "advance_cents": advance,
            },
        }

    def _net(self, code):
        debit = sum(
            l.amount_cents
            for l in JournalLine.objects.filter(account__code=code, direction="debit")
        )
        credit = sum(
            l.amount_cents
            for l in JournalLine.objects.filter(account__code=code, direction="credit")
        )
        return debit - credit

    def _lines(self, entry_id):
        return sorted(
            (l.account.code, l.direction, l.amount_cents)
            for l in JournalLine.objects.filter(entry_id=entry_id)
        )

    # --- the guided preview --------------------------------------------------
    def test_preview_is_read_only_and_names_the_exact_event_and_bridge(self):
        receipt = self._receipt()
        before = JournalEntry.objects.count()

        plan = hb.preview_historical_batch(
            account=self.bank,
            selections=[self._selection(receipt)],
            reviewer="owner",
        )

        self.assertTrue(plan.ok, plan.missing_facts or plan.blocked)
        # Nothing in this flow is browser-controlled: the event identity and the
        # anchor come from the source receipt and the verified checkpoint.
        self.assertEqual(len(plan.items), 1)
        item = plan.items[0]
        self.assertEqual(item["payment_id"], receipt.pk)
        self.assertEqual(item["event_key"], f"evt-receipt-{receipt.pk}")
        self.assertEqual(item["economic_date"], RECEIPT_DATE)
        self.assertEqual(item["amount_cents"], 20000)
        self.assertEqual(
            item["lines"],
            [
                {"code": self.bank_code, "direction": "debit", "amount_cents": 20000},
                {"code": REVENUE, "direction": "credit", "amount_cents": 20000},
            ],
        )
        # The linked bridge is shown at the anchor date, balance-only.
        self.assertEqual(item["bridge"]["economic_date"], ANCHOR)
        self.assertEqual(
            item["bridge"]["lines"],
            [
                {"code": self.bank_code, "direction": "credit", "amount_cents": 20000},
                {"code": OPENING_EQUITY, "direction": "debit", "amount_cents": 20000},
            ],
        )
        # The current opening revision and evidence are part of the preview.
        self.assertEqual(plan.checkpoint["anchor_date"], ANCHOR)
        self.assertEqual(plan.checkpoint["closing_balance_cents"], 100000)
        self.assertEqual(plan.checkpoint["revision"], 1)
        self.assertEqual(plan.checkpoint["source_ref"], "stmt-aug-2026")
        # Read-only: a preview posts nothing and records no batch.
        self.assertEqual(JournalEntry.objects.count(), before)
        self.assertEqual(HistoricalBackfillBatch.objects.count(), 0)

    # --- synthetic acceptance 1 ---------------------------------------------
    def test_earlier_reviewed_receipt_posts_once_with_linked_bridge(self):
        receipt = self._receipt()
        plan = hb.preview_historical_batch(
            account=self.bank,
            selections=[self._selection(receipt)],
            reviewer="owner",
        )
        outcome = hb.confirm_historical_batch(
            account=self.bank,
            selections=[self._selection(receipt)],
            reviewer="owner",
            reason="reviewed 2026 backfill batch",
            expected_signature=plan.signature,
        )

        self.assertTrue(outcome.created)
        # One event, one bridge, one opening: three entries total.
        self.assertEqual(JournalEntry.objects.count(), 3)
        # August 31 verified balance stays $1,000; historical revenue is $200.
        self.assertEqual(self._net(self.bank_code), 100000)
        self.assertEqual(self._net(REVENUE), -20000)

        event = JournalEntry.objects.get(event_key=f"evt-receipt-{receipt.pk}")
        self.assertEqual(event.entry_type, "normal")
        self.assertEqual(event.economic_date, RECEIPT_DATE)
        self.assertEqual(
            self._lines(event.pk),
            sorted(
                [
                    (self.bank_code, "debit", 20000),
                    (REVENUE, "credit", 20000),
                ]
            ),
        )
        bridge = JournalEntry.objects.get(entry_type="bridge")
        self.assertEqual(bridge.economic_date, ANCHOR)
        self.assertEqual(
            self._lines(bridge.pk),
            sorted(
                [
                    (self.bank_code, "credit", 20000),
                    (OPENING_EQUITY, "debit", 20000),
                ]
            ),
        )

        # Durable reviewed batch with source links, and the accepted review row.
        batch = HistoricalBackfillBatch.objects.get()
        self.assertEqual(batch.account_id, self.bank.pk)
        self.assertEqual(batch.anchor_date, ANCHOR)
        self.assertEqual(batch.anchor_balance_cents, 100000)
        self.assertEqual(batch.anchor_revision, 1)
        self.assertEqual(batch.reason, "reviewed 2026 backfill batch")
        item = HistoricalBatchItem.objects.get(batch=batch, payment_id=receipt.pk)
        self.assertEqual(item.entry_id, event.pk)
        self.assertEqual(item.bridge_entry_id, bridge.pk)
        # The event names its real source receipt; the bridge names the event
        # and the batch it belongs to (V1_PORTABILITY source links).
        self.assertIn(
            {"kind": "m3_receipt", "ref": receipt.pk},
            [dict(r) for r in event.source_refs],
        )
        self.assertEqual(
            [dict(r) for r in bridge.source_refs],
            [
                {
                    "kind": "bridge_of",
                    "ref": f"evt-receipt-{receipt.pk}",
                    "anchor_date": ANCHOR.isoformat(),
                    "batch_key": batch.batch_key,
                }
            ],
        )
        review = ReceiptComponentReview.objects.get(payment_id=receipt.pk)
        self.assertEqual(review.service_cents, 20000)
        self.assertEqual(review.event_key, f"evt-receipt-{receipt.pk}")
        self.assertEqual(review.entry_id, event.pk)

    # --- replay, staleness and refusal gates ---------------------------------
    def test_repeat_confirmation_replays_the_batch_without_duplicates(self):
        receipt = self._receipt()
        plan = hb.preview_historical_batch(
            account=self.bank, selections=[self._selection(receipt)], reviewer="owner"
        )
        first = hb.confirm_historical_batch(
            account=self.bank,
            selections=[self._selection(receipt)],
            reviewer="owner",
            reason="reviewed 2026 backfill batch",
            expected_signature=plan.signature,
        )
        before = JournalEntry.objects.count()
        second = hb.confirm_historical_batch(
            account=self.bank,
            selections=[self._selection(receipt)],
            reviewer="owner",
            reason="reviewed 2026 backfill batch",
            expected_signature=plan.signature,
        )
        self.assertTrue(first.created)
        self.assertFalse(second.created)
        self.assertEqual(second.batch_id, first.batch_id)
        self.assertEqual(JournalEntry.objects.count(), before)
        self.assertEqual(HistoricalBackfillBatch.objects.count(), 1)
        self.assertEqual(HistoricalBatchItem.objects.count(), 1)
        self.assertEqual(ReceiptComponentReview.objects.count(), 1)

    def test_stale_preview_is_refused_and_posts_nothing(self):
        receipt = self._receipt()
        plan = hb.preview_historical_batch(
            account=self.bank, selections=[self._selection(receipt)], reviewer="owner"
        )
        before = JournalEntry.objects.count()
        # The source changed after the preview: the confirmation must refuse.
        receipt.amount_cents = 25000
        receipt.save()
        with self.assertRaises(hb.HistoricalBatchConflict):
            hb.confirm_historical_batch(
                account=self.bank,
                selections=[self._selection(receipt, service=25000)],
                reviewer="owner",
                reason="stale batch",
                expected_signature=plan.signature,
            )
        self.assertEqual(JournalEntry.objects.count(), before)
        self.assertEqual(HistoricalBackfillBatch.objects.count(), 0)

    def test_missing_components_stay_needs_review(self):
        receipt = self._receipt()
        plan = hb.preview_historical_batch(
            account=self.bank,
            selections=[{"payment_id": receipt.pk}],
            reviewer="owner",
        )
        self.assertFalse(plan.ok)
        self.assertTrue(any("MISSING_COMPONENTS" in fact for fact in plan.missing_facts))
        before = JournalEntry.objects.count()
        with self.assertRaises(hb.HistoricalBatchUnresolved):
            hb.confirm_historical_batch(
                account=self.bank,
                selections=[{"payment_id": receipt.pk}],
                reviewer="owner",
                reason="unreviewed batch",
                expected_signature=plan.signature,
            )
        self.assertEqual(JournalEntry.objects.count(), before)
        self.assertEqual(ReceiptComponentReview.objects.count(), 0)
        self.assertEqual(HistoricalBackfillBatch.objects.count(), 0)

    def test_already_posted_source_is_blocked_from_a_second_batch(self):
        receipt = self._receipt()
        plan = hb.preview_historical_batch(
            account=self.bank, selections=[self._selection(receipt)], reviewer="owner"
        )
        hb.confirm_historical_batch(
            account=self.bank,
            selections=[self._selection(receipt)],
            reviewer="owner",
            reason="first batch",
            expected_signature=plan.signature,
        )
        again = hb.preview_historical_batch(
            account=self.bank, selections=[self._selection(receipt)], reviewer="other"
        )
        self.assertFalse(again.ok)
        self.assertTrue(any("ALREADY_POSTED" in fact for fact in again.blocked))
        with self.assertRaises(hb.HistoricalBatchBlocked):
            hb.confirm_historical_batch(
                account=self.bank,
                selections=[self._selection(receipt)],
                reviewer="other",
                reason="second batch",
                expected_signature=again.signature,
            )
        self.assertEqual(HistoricalBackfillBatch.objects.count(), 1)
        self.assertEqual(JournalEntry.objects.count(), 3)

    def test_on_or_after_anchor_source_is_blocked(self):
        receipt = self._receipt(on=ANCHOR, request_id="req-on-anchor")
        plan = hb.preview_historical_batch(
            account=self.bank, selections=[self._selection(receipt)], reviewer="owner"
        )
        self.assertFalse(plan.ok)
        self.assertTrue(any("NOT_PRE_ANCHOR" in fact for fact in plan.blocked))
        with self.assertRaises(hb.HistoricalBatchBlocked):
            hb.confirm_historical_batch(
                account=self.bank,
                selections=[self._selection(receipt)],
                reviewer="owner",
                reason="wrong window",
                expected_signature=plan.signature,
            )
        self.assertEqual(JournalEntry.objects.count(), 1)

    def test_duplicate_selection_is_blocked(self):
        receipt = self._receipt()
        plan = hb.preview_historical_batch(
            account=self.bank,
            selections=[self._selection(receipt), self._selection(receipt)],
            reviewer="owner",
        )
        self.assertFalse(plan.ok)
        self.assertTrue(any("DUPLICATE_SELECTION" in fact for fact in plan.blocked))

    def test_personal_account_never_gets_a_business_bridge(self):
        personal = _fa("Personal Checking", ownership=OWNERSHIP_PERSONAL)
        cv.record_opening_position(
            account=personal,
            closing_balance_cents=100000,
            economic_date=ANCHOR,
            source_ref={"kind": "statement", "ref": "stmt-personal"},
            reviewer="owner",
        )
        receipt = self._receipt(request_id="req-personal-200")
        ClientPayment.objects.filter(pk=receipt.pk).update(destination_account=personal)
        personal_receipt = ClientPayment.objects.get(pk=receipt.pk)
        selection = {
            "payment_id": personal_receipt.pk,
            "components": {
                "service_cents": 20000,
                "reimbursement_cents": 0,
                "credit_cents": 0,
                "advance_cents": 0,
            },
        }
        plan = hb.preview_historical_batch(
            account=personal, selections=[selection], reviewer="owner"
        )
        self.assertFalse(plan.ok)
        self.assertTrue(any("PERSONAL_ACCOUNT" in fact for fact in plan.blocked))
        with self.assertRaises(hb.HistoricalBatchBlocked):
            hb.confirm_historical_batch(
                account=personal,
                selections=[selection],
                reviewer="owner",
                reason="personal batch",
                expected_signature=plan.signature,
            )
        # A personal checkpoint stays a no-post register decision: no business
        # asset/liability journal was created for it and none was bridged.
        self.assertFalse(JournalEntry.objects.filter(entry_type="bridge").exists())
        self.assertEqual(HistoricalBackfillBatch.objects.count(), 0)

    def test_card_liability_backfill_keeps_the_verified_balance(self):
        card = _fa("Business Card", ACCOUNT_TYPE_CREDIT_CARD)
        cv.record_opening_position(
            account=card,
            closing_balance_cents=50000,
            economic_date=ANCHOR,
            source_ref={"kind": "statement", "ref": "stmt-card"},
            reviewer="owner",
        )
        card_code = LedgerAccount.objects.get(source_account=card).code
        receipt = self._receipt(request_id="req-card-200")
        ClientPayment.objects.filter(pk=receipt.pk).update(destination_account=card)
        card_receipt = ClientPayment.objects.get(pk=receipt.pk)
        selection = {
            "payment_id": card_receipt.pk,
            "components": {
                "service_cents": 20000,
                "reimbursement_cents": 0,
                "credit_cents": 0,
                "advance_cents": 0,
            },
        }
        plan = hb.preview_historical_batch(
            account=card, selections=[selection], reviewer="owner"
        )
        self.assertTrue(plan.ok, plan.missing_facts or plan.blocked)
        # The bridge offsets the event at the anchor exactly as it does for an
        # asset: the receipt debits the card (reducing the verified liability),
        # so the balance-only bridge credits it back and debits Opening Equity,
        # leaving the verified $500 liability untouched.
        self.assertEqual(
            plan.items[0]["bridge"]["lines"],
            [
                {"code": card_code, "direction": "credit", "amount_cents": 20000},
                {"code": OPENING_EQUITY, "direction": "debit", "amount_cents": 20000},
            ],
        )
        hb.confirm_historical_batch(
            account=card,
            selections=[selection],
            reviewer="owner",
            reason="card backfill",
            expected_signature=plan.signature,
        )
        # Verified card balance (-$500 liability) unchanged; revenue posted once.
        self.assertEqual(self._net(card_code), -50000)
        self.assertEqual(self._net(REVENUE), -20000)

    def test_failed_batch_leaves_no_partial_event_bridge_or_review(self):
        first = self._receipt(request_id="req-fail-1")
        second = self._receipt(request_id="req-fail-2")
        plan = hb.preview_historical_batch(
            account=self.bank,
            selections=[self._selection(first), self._selection(second)],
            reviewer="owner",
        )
        self.assertTrue(plan.ok)
        before = JournalEntry.objects.count()

        _real_post_event = cv.posting.post_event

        def fail_second_bridge(*args, **kwargs):
            if kwargs.get("event_key") == f"evt-receipt-{second.pk}::bridge":
                raise RuntimeError("simulated late write failure")
            return _real_post_event(*args, **kwargs)

        with mock.patch.object(cv.posting, "post_event", side_effect=fail_second_bridge):
            with self.assertRaises(RuntimeError):
                hb.confirm_historical_batch(
                    account=self.bank,
                    selections=[self._selection(first), self._selection(second)],
                    reviewer="owner",
                    reason="batch that fails late",
                    expected_signature=plan.signature,
                )
        # Nothing partial survived: not the first item's event, not a bridge,
        # not the batch row, not a review.
        self.assertEqual(JournalEntry.objects.count(), before)
        self.assertEqual(HistoricalBackfillBatch.objects.count(), 0)
        self.assertEqual(HistoricalBatchItem.objects.count(), 0)
        self.assertEqual(ReceiptComponentReview.objects.count(), 0)
        self.assertFalse(
            PostingRecord.objects.filter(event_key__startswith="evt-receipt-").exists()
        )

    def test_late_anchor_backfill_keeps_coverage_partial(self):
        receipt = self._receipt()
        plan = hb.preview_historical_batch(
            account=self.bank, selections=[self._selection(receipt)], reviewer="owner"
        )
        hb.confirm_historical_batch(
            account=self.bank,
            selections=[self._selection(receipt)],
            reviewer="owner",
            reason="reviewed 2026 backfill batch",
            expected_signature=plan.signature,
        )
        # A late-year anchor plus backfill is not a full-year completeness claim:
        # no reconciliation row is invented and the ledger stays balanced with
        # its balance-only bridge visible (M0_CUTOVER_CONTRACT coverage rules).
        self.assertEqual(StatementReconciliation.objects.count(), 0)
        diagnostic = cv.trial_balance()
        self.assertTrue(diagnostic["balanced"])
        self.assertGreaterEqual(diagnostic["balance_only_entry_count"], 1)

    # --- what the preview signature actually binds (independent review F1/F2) --
    def test_changed_source_evidence_after_preview_refuses_and_posts_nothing(self):
        receipt = self._receipt()
        plan = hb.preview_historical_batch(
            account=self.bank, selections=[self._selection(receipt)], reviewer="owner"
        )
        # The bank evidence the owner previewed moves afterwards, through the
        # audited M3 correction seam. The previewed batch is no longer what stands.
        payment_service.correct_payment_fact(
            receipt,
            "reference",
            "different-bank-evidence",
            "the bank reissued the deposit reference",
            actor="owner",
        )
        with self.assertRaises(hb.HistoricalBatchConflict):
            hb.confirm_historical_batch(
                account=self.bank,
                selections=[self._selection(receipt)],
                reviewer="owner",
                reason="reviewed 2026 backfill batch",
                expected_signature=plan.signature,
            )
        self.assertEqual(HistoricalBackfillBatch.objects.count(), 0)
        self.assertEqual(HistoricalBatchItem.objects.count(), 0)
        self.assertEqual(ReceiptComponentReview.objects.count(), 0)
        self.assertEqual(
            PostingRecord.objects.filter(event_key=f"evt-receipt-{receipt.pk}").count(), 0
        )
        self.assertEqual(self._net(self.bank_code), 100000)
        self.assertEqual(self._net(REVENUE), 0)

    def test_changed_source_request_and_note_after_preview_refuse(self):
        first = self._receipt(request_id="req-20000-2026-02-15")
        second = self._receipt(amount_cents=15000, request_id="req-15000-2026-02-15")
        plans = [
            hb.preview_historical_batch(
                account=self.bank, selections=[self._selection(first)], reviewer="owner"
            ),
            hb.preview_historical_batch(
                account=self.bank,
                selections=[self._selection(second, service=15000)],
                reviewer="owner",
            ),
        ]
        payment_service.correct_payment_fact(
            first, "evidence_note", "teller slip found later", "late evidence", actor="owner"
        )
        # The source request row moved (the row the previewed batch named).
        second.request_id = "req-15000-2026-02-15-r"
        second.save(update_fields=["request_id"])
        for receipt, plan in ((first, plans[0]), (second, plans[1])):
            with self.assertRaises(hb.HistoricalBatchConflict):
                hb.confirm_historical_batch(
                    account=self.bank,
                    selections=[self._selection(receipt, service=receipt.amount_cents)],
                    reviewer="owner",
                    reason="reviewed 2026 backfill batch",
                    expected_signature=plan.signature,
                )
        self.assertEqual(HistoricalBackfillBatch.objects.count(), 0)
        self.assertEqual(ReceiptComponentReview.objects.count(), 0)

    def test_unchanged_source_evidence_still_confirms_after_a_fresh_read(self):
        receipt = self._receipt()
        plan = hb.preview_historical_batch(
            account=self.bank, selections=[self._selection(receipt)], reviewer="owner"
        )
        # Nothing about the reviewed facts moved: the same preview confirms once.
        outcome = hb.confirm_historical_batch(
            account=self.bank,
            selections=[self._selection(receipt)],
            reviewer="owner",
            reason="reviewed 2026 backfill batch",
            expected_signature=plan.signature,
        )
        self.assertTrue(outcome.created)
        self.assertEqual(
            HistoricalBackfillBatch.objects.get().review_signature, plan.signature
        )

    def test_replay_with_a_different_review_reason_is_a_conflict(self):
        receipt = self._receipt()
        plan = hb.preview_historical_batch(
            account=self.bank, selections=[self._selection(receipt)], reviewer="owner"
        )
        hb.confirm_historical_batch(
            account=self.bank,
            selections=[self._selection(receipt)],
            reviewer="owner",
            reason="original review",
            expected_signature=plan.signature,
        )
        with self.assertRaises(hb.HistoricalBatchConflict):
            hb.confirm_historical_batch(
                account=self.bank,
                selections=[self._selection(receipt)],
                reviewer="owner",
                reason="a different review reason",
                expected_signature=plan.signature,
            )
        # The recorded batch and its posting are untouched.
        self.assertEqual(HistoricalBackfillBatch.objects.count(), 1)
        self.assertEqual(HistoricalBackfillBatch.objects.get().reason, "original review")
        self.assertEqual(
            PostingRecord.objects.filter(event_key=f"evt-receipt-{receipt.pk}").count(), 1
        )
        self.assertEqual(self._net(REVENUE), -20000)
        self.assertEqual(self._net(self.bank_code), 100000)

    def test_replay_with_a_different_selection_is_a_conflict(self):
        receipt = self._receipt()
        other = self._receipt(
            amount_cents=30000, on=date(2026, 3, 1), request_id="req-30000-2026-03-01"
        )
        plan = hb.preview_historical_batch(
            account=self.bank, selections=[self._selection(receipt)], reviewer="owner"
        )
        hb.confirm_historical_batch(
            account=self.bank,
            selections=[self._selection(receipt)],
            reviewer="owner",
            reason="original review",
            expected_signature=plan.signature,
        )
        # The old signature cannot authorize a different selection of sources.
        with self.assertRaises(hb.HistoricalBatchConflict):
            hb.confirm_historical_batch(
                account=self.bank,
                selections=[self._selection(other, service=30000)],
                reviewer="owner",
                reason="original review",
                expected_signature=plan.signature,
            )
        self.assertEqual(HistoricalBackfillBatch.objects.count(), 1)
        self.assertEqual(
            PostingRecord.objects.filter(event_key=f"evt-receipt-{other.pk}").count(), 0
        )
        self.assertEqual(ReceiptComponentReview.objects.filter(payment=other).count(), 0)

    def test_replay_after_the_source_receipt_moved_is_a_conflict(self):
        receipt = self._receipt()
        plan = hb.preview_historical_batch(
            account=self.bank, selections=[self._selection(receipt)], reviewer="owner"
        )
        outcome = hb.confirm_historical_batch(
            account=self.bank,
            selections=[self._selection(receipt)],
            reviewer="owner",
            reason="original review",
            expected_signature=plan.signature,
        )
        payment_service.correct_payment_fact(
            receipt, "received_on", date(2026, 2, 20), "the deposit cleared later", actor="owner"
        )
        with self.assertRaises(hb.HistoricalBatchConflict):
            hb.confirm_historical_batch(
                account=self.bank,
                selections=[self._selection(receipt)],
                reviewer="owner",
                reason="original review",
                expected_signature=plan.signature,
            )
        self.assertEqual(HistoricalBatchItem.objects.count(), 1)
        item = HistoricalBatchItem.objects.get()
        self.assertEqual(item.economic_date, RECEIPT_DATE)
        self.assertEqual(item.entry_id, outcome.events[0]["entry_id"])

    # --- correction and reanchor over the guided batch ------------------------
    def test_correction_updates_event_and_bridge_with_immutable_history(self):
        receipt = self._receipt()
        plan = hb.preview_historical_batch(
            account=self.bank, selections=[self._selection(receipt)], reviewer="owner"
        )
        hb.confirm_historical_batch(
            account=self.bank,
            selections=[self._selection(receipt)],
            reviewer="owner",
            reason="reviewed 2026 backfill batch",
            expected_signature=plan.signature,
        )
        original_event = JournalEntry.objects.get(event_key=f"evt-receipt-{receipt.pk}")
        cv.correct_backfill_event(
            account=self.bank,
            item_event_key=f"evt-receipt-{receipt.pk}",
            target_revision=1,
            replacement_lines=[
                {
                    "account_id": LedgerAccount.objects.get(code=self.bank_code).pk,
                    "direction": "debit",
                    "amount_cents": 15000,
                },
                {
                    "account_id": LedgerAccount.objects.get(code=REVENUE).pk,
                    "direction": "credit",
                    "amount_cents": 15000,
                },
            ],
            reviewer="owner",
            reason="receipt was $150 not $200",
            anchor_date=ANCHOR,
        )
        # Anchor still $1,000; net historical revenue is now $150, corrected once.
        self.assertEqual(self._net(self.bank_code), 100000)
        self.assertEqual(self._net(REVENUE), -15000)
        # The original reviewed history is untouched: both amounts stand as
        # separate revisions, and the batch item keeps its original link.
        self.assertTrue(
            JournalLine.objects.filter(
                account__code=REVENUE, direction="credit", amount_cents=20000
            ).exists()
        )
        item = HistoricalBatchItem.objects.get()
        self.assertEqual(item.entry_id, original_event.pk)
        # The bridge was corrected to the $150 offset through a linked replacement.
        original_bridge = JournalEntry.objects.get(entry_type="bridge")
        replacement_bridge = original_bridge.replaced_by.first()
        self.assertIsNotNone(replacement_bridge)
        self.assertTrue(
            JournalLine.objects.filter(
                entry=replacement_bridge,
                account__code=self.bank_code,
                direction="credit",
                amount_cents=15000,
            ).exists()
        )

    # --- the guided source-backed correction (independent review F3) -----------

    def _correction(self, payment, amount_cents=15000, service=15000, reimbursement=0,
                    credit=0, advance=0, **overrides):
        """Only what the owner states: the corrected source amount, its exact
        component split, the evidence line and (at confirm) the reason. No event
        key, revision, journal line or anchor is ever named here."""
        fields = {
            "payment_id": payment.pk,
            "amount_cents": amount_cents,
            "components": {
                "service_cents": service,
                "reimbursement_cents": reimbursement,
                "credit_cents": credit,
                "advance_cents": advance,
            },
            "evidence": {
                "reference": payment.reference,
                "evidence_note": "teller slip shows $150 for this deposit",
            },
        }
        fields.update(overrides)
        return fields

    def _backfill_one(self, receipt=None):
        """Confirm one reviewed $200 backfill batch and return (receipt, batch_plan)."""
        receipt = receipt or self._receipt()
        plan = hb.preview_historical_batch(
            account=self.bank, selections=[self._selection(receipt)], reviewer="owner"
        )
        hb.confirm_historical_batch(
            account=self.bank,
            selections=[self._selection(receipt)],
            reviewer="owner",
            reason="reviewed 2026 backfill batch",
            expected_signature=plan.signature,
        )
        return receipt, plan

    def test_guided_correction_preview_is_read_only_and_derives_every_journal_fact(self):
        receipt, _ = self._backfill_one()
        before = JournalEntry.objects.count()
        plan = hb.preview_historical_batch_correction(
            account=self.bank, correction=self._correction(receipt), reviewer="owner"
        )
        self.assertTrue(plan.ok)
        # The server, not the browser, names the revision being corrected and the
        # bridge it must keep balanced against the verified checkpoint.
        self.assertEqual(plan.item["current_revision"], 1)
        self.assertEqual(plan.item["current_entry_id"], JournalEntry.objects.get(
            event_key=f"evt-receipt-{receipt.pk}"
        ).pk)
        self.assertEqual(plan.item["recorded_amount_cents"], 20000)
        self.assertEqual(plan.item["current_amount_cents"], 20000)
        self.assertEqual(
            plan.item["bridge_event_key"], f"evt-receipt-{receipt.pk}::bridge"
        )
        self.assertEqual(plan.corrected["amount_cents"], 15000)
        self.assertEqual(
            sorted((line["code"], line["direction"], line["amount_cents"])
                   for line in plan.corrected["lines"]),
            sorted([(self.bank_code, "debit", 15000), (REVENUE, "credit", 15000)]),
        )
        self.assertEqual(
            sorted((line["code"], line["direction"], line["amount_cents"])
                   for line in plan.corrected["bridge"]["lines"]),
            sorted([(self.bank_code, "credit", 15000), (OPENING_EQUITY, "debit", 15000)]),
        )
        self.assertEqual(plan.checkpoint["closing_balance_cents"], 100000)
        self.assertEqual(plan.checkpoint["anchor_date"], ANCHOR)
        # A preview writes nothing at all.
        self.assertEqual(JournalEntry.objects.count(), before)
        self.assertEqual(HistoricalBatchCorrection.objects.count(), 0)
        self.assertEqual(
            PostingRecord.objects.filter(event_key=f"evt-receipt-{receipt.pk}").count(), 1
        )

    def test_guided_correction_of_a_backfilled_source_posts_once_and_keeps_the_anchor(self):
        receipt, batch_plan = self._backfill_one()
        original_event = JournalEntry.objects.get(event_key=f"evt-receipt-{receipt.pk}")
        original_bridge = JournalEntry.objects.get(entry_type="bridge")
        plan = hb.preview_historical_batch_correction(
            account=self.bank, correction=self._correction(receipt), reviewer="owner"
        )
        outcome = hb.confirm_historical_batch_correction(
            account=self.bank,
            correction=self._correction(receipt),
            reviewer="owner",
            reason="the deposit was $150, not $200",
            expected_signature=plan.signature,
        )
        self.assertTrue(outcome.created)
        self.assertEqual(outcome.event_key, f"evt-receipt-{receipt.pk}")
        self.assertEqual(outcome.previous_revision, 1)
        self.assertGreater(outcome.revision, outcome.previous_revision)
        # Corrected $150 nets $150 historical revenue and the verified $1,000 anchor.
        self.assertEqual(self._net(self.bank_code), 100000)
        self.assertEqual(self._net(REVENUE), -15000)
        # The original receipt and its accepted review are never rewritten.
        receipt.refresh_from_db()
        self.assertEqual(receipt.amount_cents, 20000)
        self.assertEqual(receipt.reference, "bank-deposit-2026-02-15")
        review = ReceiptComponentReview.objects.get(payment=receipt)
        self.assertEqual(review.receipt_amount_cents, 20000)
        self.assertEqual(review.service_cents, 20000)
        # The original posting history stands as its own revisions.
        self.assertTrue(
            JournalLine.objects.filter(
                account__code=REVENUE, direction="credit", amount_cents=20000
            ).exists()
        )
        self.assertEqual(
            [r.revision for r in PostingRecord.objects.filter(
                event_key=f"evt-receipt-{receipt.pk}"
            ).order_by("revision")],
            [1, 2, 3],
        )
        replacement = JournalEntry.objects.get(pk=outcome.entry_id)
        self.assertEqual(replacement.entry_type, "correction")
        self.assertEqual(replacement.replaces_id, original_event.pk)
        self.assertEqual(
            self._lines(replacement.pk),
            sorted([(self.bank_code, "debit", 15000), (REVENUE, "credit", 15000)]),
        )
        self.assertEqual(replacement.economic_date, RECEIPT_DATE)
        # The linked bridge moved with it, so the anchor is unchanged.
        bridge_after = JournalEntry.objects.get(pk=outcome.bridge_entry_id)
        self.assertEqual(
            self._lines(bridge_after.pk),
            sorted([(self.bank_code, "credit", 15000), (OPENING_EQUITY, "debit", 15000)]),
        )
        self.assertEqual(bridge_after.replaces_id, original_bridge.pk)
        self.assertNotEqual(bridge_after.pk, original_bridge.pk)
        # The batch item keeps its original link: the batch as reviewed is intact.
        item = HistoricalBatchItem.objects.get()
        self.assertEqual(item.entry_id, original_event.pk)
        self.assertEqual(item.amount_cents, 20000)
        # The durable correction row is the current result, linked to source, batch,
        # journal revision and the reviewed checkpoint facts.
        row = HistoricalBatchCorrection.objects.get()
        self.assertEqual(row.payment_id, receipt.pk)
        self.assertEqual(row.item_id, item.pk)
        self.assertEqual(row.batch_id, HistoricalBackfillBatch.objects.get().pk)
        self.assertEqual(row.event_key, f"evt-receipt-{receipt.pk}")
        self.assertEqual(row.previous_revision, 1)
        self.assertEqual(row.revision, outcome.revision)
        self.assertEqual(row.previous_amount_cents, 20000)
        self.assertEqual(row.amount_cents, 15000)
        self.assertEqual(row.components["service_cents"], 15000)
        self.assertEqual(row.evidence["reference"], "bank-deposit-2026-02-15")
        self.assertEqual(row.reviewer, "owner")
        self.assertEqual(row.reason, "the deposit was $150, not $200")
        self.assertEqual(row.entry_id, outcome.entry_id)
        self.assertEqual(row.bridge_entry_id, outcome.bridge_entry_id)
        self.assertIsNotNone(row.posting_record_id)
        facts = row.reviewed_facts
        self.assertEqual(facts["original_batch_key"], batch_plan.batch_key)
        self.assertEqual(facts["recorded_receipt_amount_cents"], 20000)
        self.assertEqual(facts["batch_reviewed_amount_cents"], 20000)
        self.assertEqual(facts["previous_amount_cents"], 20000)
        self.assertEqual(facts["source"]["reference"], "bank-deposit-2026-02-15")
        self.assertEqual(facts["checkpoint"]["closing_balance_cents"], 100000)
        self.assertEqual(facts["checkpoint"]["anchor_date"], ANCHOR.isoformat())
        # Nothing else was invented: no reconciliation, and the ledger stays balanced
        # with its balance-only bridge visible.
        self.assertEqual(StatementReconciliation.objects.count(), 0)
        self.assertTrue(cv.trial_balance()["balanced"])

    def test_guided_correction_exact_replay_records_nothing_new(self):
        receipt, _ = self._backfill_one()
        plan = hb.preview_historical_batch_correction(
            account=self.bank, correction=self._correction(receipt), reviewer="owner"
        )
        first = hb.confirm_historical_batch_correction(
            account=self.bank,
            correction=self._correction(receipt),
            reviewer="owner",
            reason="the deposit was $150, not $200",
            expected_signature=plan.signature,
        )
        again = hb.confirm_historical_batch_correction(
            account=self.bank,
            correction=self._correction(receipt),
            reviewer="owner",
            reason="the deposit was $150, not $200",
            expected_signature=plan.signature,
        )
        self.assertFalse(again.created)
        self.assertEqual(again.correction_key, first.correction_key)
        self.assertEqual(again.correction_id, first.correction_id)
        self.assertEqual(HistoricalBatchCorrection.objects.count(), 1)
        self.assertEqual(self._net(self.bank_code), 100000)
        self.assertEqual(self._net(REVENUE), -15000)
        self.assertEqual(
            PostingRecord.objects.filter(event_key=f"evt-receipt-{receipt.pk}").count(), 3
        )

    def test_guided_correction_replay_with_changed_reviewed_facts_is_a_conflict(self):
        receipt, _ = self._backfill_one()
        plan = hb.preview_historical_batch_correction(
            account=self.bank, correction=self._correction(receipt), reviewer="owner"
        )
        hb.confirm_historical_batch_correction(
            account=self.bank,
            correction=self._correction(receipt),
            reviewer="owner",
            reason="the deposit was $150, not $200",
            expected_signature=plan.signature,
        )
        # The same signature cannot authorize a different corrected amount, split,
        # evidence or review reason: each is a different reviewed action.
        variants = [
            (self._correction(receipt, amount_cents=12000, service=12000),
             "the deposit was $150, not $200"),
            (self._correction(receipt, service=10000, reimbursement=5000),
             "the deposit was $150, not $200"),
            (self._correction(receipt, evidence={"reference": "other-evidence"}),
             "the deposit was $150, not $200"),
            (self._correction(receipt), "a different review reason"),
        ]
        for correction, reason in variants:
            with self.assertRaises(hb.HistoricalBatchConflict):
                hb.confirm_historical_batch_correction(
                    account=self.bank,
                    correction=correction,
                    reviewer="owner",
                    reason=reason,
                    expected_signature=plan.signature,
                )
        self.assertEqual(HistoricalBatchCorrection.objects.count(), 1)
        self.assertEqual(self._net(REVENUE), -15000)
        self.assertEqual(self._net(self.bank_code), 100000)

    def test_guided_correction_with_a_moved_revision_or_checkpoint_is_refused(self):
        receipt, _ = self._backfill_one()
        plan = hb.preview_historical_batch_correction(
            account=self.bank, correction=self._correction(receipt), reviewer="owner"
        )
        # The revision this preview anchored against moves underneath it, through
        # the canonical adapter. The stale preview is refused, not re-based.
        cv.correct_backfill_event(
            account=self.bank,
            item_event_key=f"evt-receipt-{receipt.pk}",
            target_revision=1,
            replacement_lines=[
                {
                    "account_id": LedgerAccount.objects.get(code=self.bank_code).pk,
                    "direction": "debit",
                    "amount_cents": 18000,
                },
                {
                    "account_id": LedgerAccount.objects.get(code=REVENUE).pk,
                    "direction": "credit",
                    "amount_cents": 18000,
                },
            ],
            reviewer="owner",
            reason="adapter corrected it to $180 first",
            anchor_date=ANCHOR,
        )
        with self.assertRaises(hb.HistoricalBatchConflict):
            hb.confirm_historical_batch_correction(
                account=self.bank,
                correction=self._correction(receipt),
                reviewer="owner",
                reason="the deposit was $150, not $200",
                expected_signature=plan.signature,
            )
        self.assertEqual(HistoricalBatchCorrection.objects.count(), 0)
        self.assertEqual(self._net(REVENUE), -18000)
        self.assertEqual(self._net(self.bank_code), 100000)

    def test_guided_correction_in_a_locked_period_changes_nothing(self):
        receipt, _ = self._backfill_one()
        plan = hb.preview_historical_batch_correction(
            account=self.bank, correction=self._correction(receipt), reviewer="owner"
        )
        StatementReconciliation.objects.create(
            account=self.bank, period_start=date(2026, 8, 1), period_end=ANCHOR,
            status="locked", reviewed_by="owner", note="signed and closed",
        )
        before = JournalEntry.objects.count()
        with self.assertRaises(hb.HistoricalBatchBlocked):
            hb.confirm_historical_batch_correction(
                account=self.bank,
                correction=self._correction(receipt),
                reviewer="owner",
                reason="the deposit was $150, not $200",
                expected_signature=plan.signature,
            )
        # No residue: not the durable correction row, not a half-corrected chain.
        self.assertEqual(HistoricalBatchCorrection.objects.count(), 0)
        self.assertEqual(JournalEntry.objects.count(), before)
        self.assertEqual(self._net(REVENUE), -20000)
        self.assertEqual(self._net(self.bank_code), 100000)

    def test_guided_correction_late_failure_leaves_nothing_recorded(self):
        receipt, _ = self._backfill_one()
        plan = hb.preview_historical_batch_correction(
            account=self.bank, correction=self._correction(receipt), reviewer="owner"
        )
        before = JournalEntry.objects.count()
        _real_post_event = cv.posting.post_event

        def fail_bridge_correction(*args, **kwargs):
            if kwargs.get("event_key") == f"evt-receipt-{receipt.pk}::bridge":
                raise RuntimeError("simulated late write failure")
            return _real_post_event(*args, **kwargs)

        with mock.patch.object(cv.posting, "post_event", side_effect=fail_bridge_correction):
            with self.assertRaises(RuntimeError):
                hb.confirm_historical_batch_correction(
                    account=self.bank,
                    correction=self._correction(receipt),
                    reviewer="owner",
                    reason="the deposit was $150, not $200",
                    expected_signature=plan.signature,
                )
        # The event correction, the bridge and the durable correction row all rolled
        # back together: the reviewed $200 stands exactly as it did.
        self.assertEqual(HistoricalBatchCorrection.objects.count(), 0)
        self.assertEqual(JournalEntry.objects.count(), before)
        self.assertEqual(self._net(REVENUE), -20000)
        self.assertEqual(self._net(self.bank_code), 100000)

    def test_guided_correction_without_stated_evidence_or_components_stays_unresolved(self):
        receipt, _ = self._backfill_one()
        no_evidence = hb.preview_historical_batch_correction(
            account=self.bank,
            correction=self._correction(receipt, evidence=None),
            reviewer="owner",
        )
        self.assertFalse(no_evidence.ok)
        self.assertTrue(any("MISSING_EVIDENCE" in fact for fact in no_evidence.missing_facts))
        no_split = hb.preview_historical_batch_correction(
            account=self.bank,
            correction=self._correction(receipt, components=None),
            reviewer="owner",
        )
        self.assertFalse(no_split.ok)
        self.assertTrue(any("MISSING_COMPONENTS" in fact for fact in no_split.missing_facts))
        for correction, plan in (
            (self._correction(receipt, evidence=None), no_evidence),
            (self._correction(receipt, components=None), no_split),
        ):
            with self.assertRaises(hb.HistoricalBatchUnresolved):
                hb.confirm_historical_batch_correction(
                    account=self.bank,
                    correction=correction,
                    reviewer="owner",
                    reason="the deposit was $150, not $200",
                    expected_signature=plan.signature,
                )
        self.assertEqual(HistoricalBatchCorrection.objects.count(), 0)
        self.assertEqual(self._net(REVENUE), -20000)

    def test_guided_correction_that_changes_nothing_or_does_not_add_up_is_refused(self):
        receipt, _ = self._backfill_one()
        unchanged = hb.preview_historical_batch_correction(
            account=self.bank,
            correction=self._correction(receipt, amount_cents=20000, service=20000),
            reviewer="owner",
        )
        self.assertFalse(unchanged.ok)
        self.assertTrue(any("NO_CHANGE" in fact for fact in unchanged.blocked))
        mismatched = hb.preview_historical_batch_correction(
            account=self.bank,
            correction=self._correction(receipt, amount_cents=15000, service=14000),
            reviewer="owner",
        )
        self.assertFalse(mismatched.ok)
        self.assertTrue(any("COMPONENT_TOTAL" in fact for fact in mismatched.blocked))
        for correction, plan in (
            (self._correction(receipt, amount_cents=20000, service=20000), unchanged),
            (self._correction(receipt, amount_cents=15000, service=14000), mismatched),
        ):
            with self.assertRaises(hb.HistoricalBatchBlocked):
                hb.confirm_historical_batch_correction(
                    account=self.bank,
                    correction=correction,
                    reviewer="owner",
                    reason="the deposit was $150, not $200",
                    expected_signature=plan.signature,
                )
        self.assertEqual(HistoricalBatchCorrection.objects.count(), 0)
        self.assertEqual(self._net(REVENUE), -20000)

    def test_guided_correction_is_only_offered_over_a_confirmed_batch_source(self):
        unbackfilled = self._receipt(request_id="req-not-backfilled", on=date(2026, 4, 1))
        plan = hb.preview_historical_batch_correction(
            account=self.bank, correction=self._correction(unbackfilled), reviewer="owner"
        )
        self.assertFalse(plan.ok)
        self.assertTrue(any("NOT_BATCH_SOURCE" in fact for fact in plan.blocked))
        with self.assertRaises(hb.HistoricalBatchBlocked):
            hb.confirm_historical_batch_correction(
                account=self.bank,
                correction=self._correction(unbackfilled),
                reviewer="owner",
                reason="not a batch source",
                expected_signature=plan.signature,
            )
        self.assertEqual(HistoricalBatchCorrection.objects.count(), 0)

    def test_guided_correction_never_reopens_a_personal_or_card_register_incorrectly(self):
        # Personal: no business bridge is ever corrected for a personal register.
        personal = _fa("Personal Checking", ownership=OWNERSHIP_PERSONAL)
        plan = hb.preview_historical_batch_correction(
            account=personal, correction=self._correction(self._receipt()), reviewer="owner"
        )
        self.assertFalse(plan.ok)
        self.assertTrue(any("PERSONAL_ACCOUNT" in fact for fact in plan.blocked))
        # Card: a corrected card backfill keeps the verified card balance intact.
        card = _fa("Business Card", ACCOUNT_TYPE_CREDIT_CARD)
        cv.record_opening_position(
            account=card,
            closing_balance_cents=50000,
            economic_date=ANCHOR,
            source_ref={"kind": "statement", "ref": "stmt-card"},
            reviewer="owner",
        )
        card_code = LedgerAccount.objects.get(source_account=card).code
        receipt = self._receipt(request_id="req-card-200")
        ClientPayment.objects.filter(pk=receipt.pk).update(destination_account=card)
        card_receipt = ClientPayment.objects.get(pk=receipt.pk)
        selection = self._selection(card_receipt)
        batch_plan = hb.preview_historical_batch(
            account=card, selections=[selection], reviewer="owner"
        )
        hb.confirm_historical_batch(
            account=card,
            selections=[selection],
            reviewer="owner",
            reason="card backfill batch",
            expected_signature=batch_plan.signature,
        )
        plan = hb.preview_historical_batch_correction(
            account=card, correction=self._correction(card_receipt), reviewer="owner"
        )
        self.assertTrue(plan.ok)
        hb.confirm_historical_batch_correction(
            account=card,
            correction=self._correction(card_receipt),
            reviewer="owner",
            reason="the card deposit was $150, not $200",
            expected_signature=plan.signature,
        )
        # The verified card balance is reproduced exactly, with the corrected $150
        # historical revenue netting underneath it.
        self.assertEqual(self._net(card_code), -50000)
        self.assertEqual(self._net(REVENUE), -15000)
        self.assertTrue(cv.trial_balance()["balanced"])

    def test_backfill_history_reports_the_current_result_and_correction_chain(self):
        receipt, _ = self._backfill_one()
        before = hb.historical_batch_backfill_history(self.bank)
        self.assertEqual(len(before), 1)
        self.assertEqual(before[0]["current_amount_cents"], 20000)
        self.assertFalse(before[0]["corrected"])
        self.assertEqual(before[0]["corrections"], [])

        plan = hb.preview_historical_batch_correction(
            account=self.bank, correction=self._correction(receipt), reviewer="owner"
        )
        hb.confirm_historical_batch_correction(
            account=self.bank,
            correction=self._correction(receipt),
            reviewer="owner",
            reason="the deposit was $150, not $200",
            expected_signature=plan.signature,
        )
        after = hb.historical_batch_backfill_history(self.bank)
        self.assertEqual(after[0]["recorded_amount_cents"], 20000)
        self.assertEqual(after[0]["batch_amount_cents"], 20000)
        self.assertEqual(after[0]["current_amount_cents"], 15000)
        self.assertEqual(after[0]["current_components"]["service_cents"], 15000)
        self.assertTrue(after[0]["corrected"])
        self.assertEqual(len(after[0]["corrections"]), 1)
        row = after[0]["corrections"][0]
        self.assertEqual(row.previous_amount_cents, 20000)
        self.assertEqual(row.amount_cents, 15000)
        self.assertEqual(after[0]["revision"], row.revision)
        # The history read writes nothing.
        self.assertEqual(HistoricalBatchCorrection.objects.count(), 1)
        self.assertEqual(self._net(REVENUE), -15000)

    def test_reanchor_after_guided_backfill_reproduces_balance_without_new_income(self):
        receipt = self._receipt()
        plan = hb.preview_historical_batch(
            account=self.bank, selections=[self._selection(receipt)], reviewer="owner"
        )
        hb.confirm_historical_batch(
            account=self.bank,
            selections=[self._selection(receipt)],
            reviewer="owner",
            reason="reviewed 2026 backfill batch",
            expected_signature=plan.signature,
        )
        cv.reanchor(
            account=self.bank,
            new_anchor_date=date(2026, 1, 1),
            new_closing_balance_cents=80000,
            reviewer="owner",
            reason="reanchor to verified January 1",
            source_ref={"kind": "statement", "ref": "stmt-jan-2026"},
        )
        # The previously verified balance is reproduced and no income is reposted.
        self.assertEqual(self._net(self.bank_code), 100000)
        self.assertEqual(self._net(REVENUE), -20000)
        # The now-covered event stands on its own: its bridge was reversed.
        self.assertTrue(JournalEntry.objects.filter(entry_type="reversal").exists())


class GuidedBatchRaceTests(TransactionTestCase):
    """File-backed WAL concurrency at the guided batch seam: two competing
    confirmations of one preview must stand as exactly one reviewed batch.

    Real threads commit here, so this is a TransactionTestCase. Its teardown
    captures every posted-history guard trigger from sqlite_master, drops them
    only so the flush can clear the committed rows, and recreates the identical
    trigger SQL afterwards: the hard immutability boundary stays intact for
    every other test class and for the app.
    """

    def setUp(self):
        # The file-backed test DB is already migrated; make it WAL so a second
        # writer blocks on the write lock instead of failing instantly.
        connections["default"].cursor().execute("PRAGMA journal_mode=WAL;")
        self.client = Client.objects.create(name="Acme")
        self.bank = _fa("Business Checking")
        ledger.ensure_chart()
        cv.record_opening_position(
            account=self.bank,
            closing_balance_cents=100000,
            economic_date=ANCHOR,
            source_ref={"kind": "statement", "ref": "stmt-aug-2026"},
            reviewer="owner",
        )
        self.receipt = ClientPayment.objects.create(
            client=self.client,
            request_id="req-race-200",
            amount_cents=20000,
            status=CLIENT_PAYMENT_RECEIVED,
            received_on=RECEIPT_DATE,
            destination_account=self.bank,
            recorded_by="owner",
            reference="bank-deposit-race",
        )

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

    def _selection(self):
        return {
            "payment_id": self.receipt.pk,
            "components": {
                "service_cents": 20000,
                "reimbursement_cents": 0,
                "credit_cents": 0,
                "advance_cents": 0,
            },
        }

    def test_two_competing_confirmations_stand_as_one_batch(self):
        plan = hb.preview_historical_batch(
            account=self.bank, selections=[self._selection()], reviewer="owner"
        )
        barrier = threading.Barrier(2)
        outcomes = {}

        def worker(index):
            try:
                barrier.wait()
                outcome = hb.confirm_historical_batch(
                    account=self.bank,
                    selections=[self._selection()],
                    reviewer="owner",
                    reason="reviewed 2026 backfill batch",
                    expected_signature=plan.signature,
                )
                outcomes[index] = ("ok", outcome.batch_id)
            except (
                hb.HistoricalBatchConflict,
                hb.HistoricalBatchBlocked,
                hb.HistoricalBatchUnresolved,
            ) as exc:
                outcomes[index] = ("refused", type(exc).__name__)
            except Exception as exc:
                outcomes[index] = ("err", type(exc).__name__)
            finally:
                connections["default"].close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        connections["default"].close()
        # Exactly one reviewed batch, one item, one review, one event and bridge.
        self.assertEqual(HistoricalBackfillBatch.objects.count(), 1)
        self.assertEqual(HistoricalBatchItem.objects.count(), 1)
        self.assertEqual(ReceiptComponentReview.objects.count(), 1)
        self.assertEqual(JournalEntry.objects.count(), 3)
        batch_id = HistoricalBackfillBatch.objects.get().pk
        oks = [value for status, value in outcomes.values() if status == "ok"]
        self.assertTrue(oks, f"no confirmation completed: {outcomes}")
        for outcome_batch_id in oks:
            self.assertEqual(outcome_batch_id, batch_id)


# --- corrected source funds cap (independent review F4) -------------------------
#
# A reviewed downward correction of a backfilled source never rewrites the receipt
# row or its accepted review: those stay as the evidence (AGENTS.md rule 5). What
# MUST change is what the operational layer is allowed to spend. Every funds path —
# available headroom, the conditional application reservation, a refund proposal,
# a refund disbursement and each reviewed component pool — is capped by the CURRENT
# corrected amount and split, in the database guard itself and not only in what a
# page displays. A correction that would leave more committed than the corrected
# source now holds is refused with nothing written.

APPLY_DATE = date(2026, 3, 1)


class CorrectedSourceFundsTests(TestCase):
    """The funds-side rule of M4-005 C3 F4, tested through the real services.

    Same synthetic fixture as the guided batch tests — a $1,000 August 31
    checkpoint and one earlier reviewed $200 backfilled receipt — restated here
    so this class owns its own boundary rather than inheriting another suite."""

    def setUp(self):
        self.client = Client.objects.create(name="Acme")
        self.bank = _fa("Business Checking")
        ledger.ensure_chart()
        cv.record_opening_position(
            account=self.bank,
            closing_balance_cents=100000,
            economic_date=ANCHOR,
            source_ref={"kind": "statement", "ref": "stmt-aug-2026"},
            reviewer="owner",
        )

    def _receipt(self, amount_cents=20000, on=RECEIPT_DATE, **overrides):
        fields = {
            "client": self.client,
            "request_id": f"req-f4-{amount_cents}-{on}",
            "amount_cents": amount_cents,
            "status": CLIENT_PAYMENT_RECEIVED,
            "received_on": on,
            "destination_account": self.bank,
            "recorded_by": "owner",
            "reference": "bank-deposit-2026-02-15",
        }
        fields.update(overrides)
        return ClientPayment.objects.create(**fields)

    def _selection(self, payment, service=20000, reimbursement=0, credit=0, advance=0):
        return {
            "payment_id": payment.pk,
            "components": {
                "service_cents": service,
                "reimbursement_cents": reimbursement,
                "credit_cents": credit,
                "advance_cents": advance,
            },
        }

    def _correction(self, payment, amount_cents, service=0, reimbursement=0,
                    credit=0, advance=0, **overrides):
        """Only what the owner states: the corrected source amount, its exact
        component split and the evidence line. No event key, revision, journal
        line or anchor is ever named here."""
        fields = {
            "payment_id": payment.pk,
            "amount_cents": amount_cents,
            "components": {
                "service_cents": service,
                "reimbursement_cents": reimbursement,
                "credit_cents": credit,
                "advance_cents": advance,
            },
            "evidence": {
                "reference": payment.reference,
                "evidence_note": "teller slip shows $150 for this deposit",
            },
        }
        fields.update(overrides)
        return fields

    def _backfill_one(self, receipt=None):
        """Confirm one reviewed $200 backfill batch and return (receipt, batch_plan)."""
        receipt = receipt or self._receipt()
        plan = hb.preview_historical_batch(
            account=self.bank, selections=[self._selection(receipt)], reviewer="owner"
        )
        hb.confirm_historical_batch(
            account=self.bank,
            selections=[self._selection(receipt)],
            reviewer="owner",
            reason="reviewed 2026 backfill batch",
            expected_signature=plan.signature,
        )
        return receipt, plan

    def _invoice(self, total_cents):
        return Invoice.objects.create(
            client=self.client,
            status=INVOICE_STATUS_FINALIZED,
            frozen_total_cents=total_cents,
        )

    def _correct(self, receipt, amount_cents, service=0, reimbursement=0, credit=0, advance=0):
        """Preview and confirm one reviewed corrected source fact."""
        correction = self._correction(
            receipt,
            amount_cents=amount_cents,
            service=service,
            reimbursement=reimbursement,
            credit=credit,
            advance=advance,
        )
        plan = hb.preview_historical_batch_correction(
            self.bank, correction, reviewer="owner"
        )
        self.assertTrue(plan.ok, plan.blocked or plan.missing_facts)
        hb.confirm_historical_batch_correction(
            self.bank,
            correction,
            reviewer="owner",
            reason=f"teller slip corrected this deposit to {amount_cents}",
            expected_signature=plan.signature,
        )
        return plan

    def _apply(self, receipt, cents, request_id, invoice=None, **extras):
        row = {
            "invoice": invoice or self._invoice(cents),
            "amount_cents": cents,
            "effective_date": APPLY_DATE,
        }
        row.update(extras)
        return payment_service.apply_payment(receipt, [row], request_id=request_id)

    def test_corrected_amount_caps_applications_to_the_cent(self):
        receipt, _ = self._backfill_one()
        self._correct(receipt, 15000, service=15000)
        receipt.refresh_from_db()
        self.assertEqual(receipt.amount_cents, 20000, "the original evidence stands")
        self.assertEqual(payment_service.available_funds_cents(receipt), 15000)

        invoice = self._invoice(20000)
        self._apply(receipt, 15000, "apply-f4-full", invoice=invoice)
        receipt.refresh_from_db()
        self.assertEqual(receipt.consumed_cents, 15000)
        self.assertEqual(payment_service.available_funds_cents(receipt), 0)

        # One cent more than the corrected source is refused, and the refusal
        # leaves no residue: the reservation is one conditional UPDATE.
        with self.assertRaises(payment_service.PaymentServiceError):
            self._apply(receipt, 1, "apply-f4-cent", invoice=invoice)
        receipt.refresh_from_db()
        self.assertEqual(receipt.consumed_cents, 15000)
        self.assertEqual(receipt.reserved_cents, 0)
        self.assertEqual(
            PaymentApplication.objects.filter(payment=receipt, status=APPLICATION_APPLIED).count(),
            1,
        )

    def test_corrected_split_caps_the_reviewed_component_pools(self):
        receipt, _ = self._backfill_one()
        # The corrected split is what the pools are made of: the original review
        # said $200 of service and no credit; the corrected source says $100
        # service, $50 client credit, $50 advance.
        self._correct(receipt, 20000, service=10000, credit=5000, advance=5000)
        receipt.refresh_from_db()
        self.assertEqual(
            payment_service.reviewed_pool_headroom_cents(receipt, "credit"), 5000
        )
        self.assertEqual(
            payment_service.reviewed_pool_headroom_cents(receipt, "advance"), 5000
        )
        self.assertEqual(
            payment_service.reviewed_pool_headroom_cents(receipt, "direct"), 10000
        )

        with self.assertRaises(payment_service.PaymentServiceError):
            self._apply(
                receipt, 5001, "apply-f4-credit-over", source_receipt_credit=True
            )
        with self.assertRaises(payment_service.PaymentServiceError):
            self._apply(
                receipt, 10001, "apply-f4-direct-over"
            )
        self.assertEqual(
            PaymentApplication.objects.filter(payment=receipt).count(), 0
        )
        receipt.refresh_from_db()
        self.assertEqual(receipt.consumed_cents, 0)

        drawn = self._apply(
            receipt, 5000, "apply-f4-credit-pool", source_receipt_credit=True
        )
        receipt.refresh_from_db()
        self.assertEqual(drawn[0].funding_kind, "credit")
        self.assertEqual(
            payment_service.reviewed_pool_headroom_cents(receipt, "credit"), 0
        )

    def test_pending_and_disbursed_refunds_respect_the_corrected_amount(self):
        receipt, _ = self._backfill_one()
        self._correct(receipt, 15000, service=15000)
        receipt.refresh_from_db()

        with self.assertRaises(funds_service.FundsServiceError):
            funds_service.create_refund_intent(
                self.client, receipt, 15001, request_id="refund-f4-over"
            )
        self.assertEqual(RefundIntent.objects.filter(payment=receipt).count(), 0)

        intent = funds_service.create_refund_intent(
            self.client, receipt, 15000, request_id="refund-f4-full"
        )
        receipt.refresh_from_db()
        self.assertEqual(receipt.reserved_cents, 15000)
        self.assertEqual(payment_service.available_funds_cents(receipt), 0)

        # The corrected cap also caps what a *second* reservation may take.
        with self.assertRaises(funds_service.FundsServiceError):
            funds_service.create_refund_intent(
                self.client, receipt, 1, request_id="refund-f4-second"
            )

        refund = funds_service.confirm_refund(
            intent, self.bank, date(2026, 3, 20), request_id="refund-f4-confirm"
        )
        receipt.refresh_from_db()
        self.assertEqual(refund.amount_cents, 15000)
        self.assertEqual(receipt.consumed_cents, 15000)
        self.assertEqual(receipt.reserved_cents, 0)
        self.assertEqual(receipt.amount_cents, 20000)

    def test_corrected_credit_component_caps_a_reviewed_credit_refund(self):
        receipt, _ = self._backfill_one()
        # No reviewed client credit exists before the correction; the corrected
        # split creates exactly $50 of it, and that is the whole pool.
        with self.assertRaises(funds_service.FundsServiceError):
            funds_service.create_refund_intent(
                self.client, receipt, 1,
                request_id="refund-f4-credit-before", source_receipt_credit=True,
            )
        self._correct(receipt, 20000, service=15000, credit=5000)
        with self.assertRaises(funds_service.FundsServiceError):
            funds_service.create_refund_intent(
                self.client, receipt, 5001,
                request_id="refund-f4-credit-over", source_receipt_credit=True,
            )
        self.assertEqual(RefundIntent.objects.filter(payment=receipt).count(), 0)
        intent = funds_service.create_refund_intent(
            self.client, receipt, 5000,
            request_id="refund-f4-credit-pool", source_receipt_credit=True,
        )
        self.assertEqual(intent.amount_cents, 5000)
        self.assertEqual(
            payment_service.reviewed_pool_headroom_cents(receipt, "credit"), 0
        )

    def test_correction_below_committed_funds_refuses_and_changes_nothing(self):
        receipt, _ = self._backfill_one()
        self._apply(receipt, 15000, "apply-f4-before")
        receipt.refresh_from_db()
        self.assertEqual(receipt.consumed_cents, 15000)

        entries_before = JournalEntry.objects.count()
        postings_before = PostingRecord.objects.count()
        plan = hb.preview_historical_batch_correction(
            self.bank, self._correction(receipt, 10000, service=10000), reviewer="owner"
        )
        self.assertFalse(plan.ok)
        self.assertTrue(
            any(fact.startswith("COMMITTED_EXCEEDS_CORRECTION") for fact in plan.blocked),
            plan.blocked,
        )
        with self.assertRaises(hb.HistoricalBatchBlocked):
            hb.confirm_historical_batch_correction(
                self.bank,
                self._correction(receipt, 10000, service=10000),
                reviewer="owner",
                reason="corrected below committed funds",
                expected_signature=plan.signature,
            )
        # No partial state of any kind: no correction row, no new revision, no
        # moved counter, and the committed application still stands.
        self.assertEqual(HistoricalBatchCorrection.objects.count(), 0)
        self.assertEqual(JournalEntry.objects.count(), entries_before)
        self.assertEqual(PostingRecord.objects.count(), postings_before)
        receipt.refresh_from_db()
        self.assertEqual(receipt.consumed_cents, 15000)
        self.assertEqual(receipt.amount_cents, 20000)
        self.assertEqual(
            payment_service.available_funds_cents(receipt), 5000,
            "the uncorrected source still caps its own funds",
        )

    def test_correction_below_a_committed_component_pool_refuses(self):
        receipt, _ = self._backfill_one()
        self._apply(receipt, 15000, "apply-f4-pool-before")
        entries_before = JournalEntry.objects.count()
        postings_before = PostingRecord.objects.count()
        plan = hb.preview_historical_batch_correction(
            self.bank,
            self._correction(receipt, 20000, service=14000, credit=6000),
            reviewer="owner",
        )
        self.assertFalse(plan.ok)
        self.assertTrue(
            any(fact.startswith("COMMITTED_POOL_EXCEEDS_CORRECTION") for fact in plan.blocked),
            plan.blocked,
        )
        with self.assertRaises(hb.HistoricalBatchBlocked):
            hb.confirm_historical_batch_correction(
                self.bank,
                self._correction(receipt, 20000, service=14000, credit=6000),
                reviewer="owner",
                reason="corrected split below committed pool funds",
                expected_signature=plan.signature,
            )
        self.assertEqual(HistoricalBatchCorrection.objects.count(), 0)
        self.assertEqual(JournalEntry.objects.count(), entries_before)
        self.assertEqual(PostingRecord.objects.count(), postings_before)
        receipt.refresh_from_db()
        self.assertEqual(
            payment_service.reviewed_pool_headroom_cents(receipt, "direct"), 5000,
            "the original reviewed split still caps its own pools",
        )

    def test_reversal_restores_availability_at_the_corrected_amount(self):
        receipt, _ = self._backfill_one()
        self._correct(receipt, 15000, service=15000)
        application = self._apply(receipt, 15000, "apply-f4-reverse")[0]
        receipt.refresh_from_db()
        self.assertEqual(payment_service.available_funds_cents(receipt), 0)

        payment_service.reverse_application(application, "application was wrong")
        receipt.refresh_from_db()
        self.assertEqual(receipt.consumed_cents, 0)
        self.assertEqual(
            payment_service.available_funds_cents(receipt),
            15000,
            "a reversal releases funds back to the CURRENT corrected cap, never to "
            "the superseded original amount",
        )

    def test_uncorrected_backfill_and_ordinary_receipts_keep_their_own_cap(self):
        receipt, _ = self._backfill_one()
        self.assertEqual(payment_service.available_funds_cents(receipt), 20000)
        self._apply(receipt, 12000, "apply-f4-uncorrected")
        receipt.refresh_from_db()
        self.assertEqual(payment_service.available_funds_cents(receipt), 8000)

        ordinary = self._receipt(amount_cents=9000, on=date(2026, 6, 1),
                                  request_id="req-f4-ordinary")
        self.assertEqual(payment_service.available_funds_cents(ordinary), 9000)
        self.assertIsNone(payment_service.reviewed_receipt_components(ordinary))


class CorrectedSourceRaceTests(TransactionTestCase):
    """File-backed WAL race for F4: a reviewed correction and an application that
    compete for the same receipt may not together overspend it.

    Same teardown dance as ``GuidedBatchRaceTests``: capture the posted-history
    guard triggers, drop them only so the flush can clear committed rows, and
    recreate the identical SQL afterwards.
    """

    def setUp(self):
        connections["default"].cursor().execute("PRAGMA journal_mode=WAL;")
        self.client = Client.objects.create(name="Acme")
        self.bank = _fa("Business Checking")
        ledger.ensure_chart()
        cv.record_opening_position(
            account=self.bank,
            closing_balance_cents=100000,
            economic_date=ANCHOR,
            source_ref={"kind": "statement", "ref": "stmt-aug-2026"},
            reviewer="owner",
        )
        self.receipt = ClientPayment.objects.create(
            client=self.client,
            request_id="req-f4-race",
            amount_cents=20000,
            status=CLIENT_PAYMENT_RECEIVED,
            received_on=RECEIPT_DATE,
            destination_account=self.bank,
            recorded_by="owner",
            reference="bank-deposit-f4-race",
        )
        plan = hb.preview_historical_batch(
            account=self.bank,
            selections=[{
                "payment_id": self.receipt.pk,
                "components": {
                    "service_cents": 20000,
                    "reimbursement_cents": 0,
                    "credit_cents": 0,
                    "advance_cents": 0,
                },
            }],
            reviewer="owner",
        )
        hb.confirm_historical_batch(
            self.bank,
            [{
                "payment_id": self.receipt.pk,
                "components": {
                    "service_cents": 20000,
                    "reimbursement_cents": 0,
                    "credit_cents": 0,
                    "advance_cents": 0,
                },
            }],
            reviewer="owner",
            reason="reviewed 2026 backfill batch",
            expected_signature=plan.signature,
        )
        self.invoice = Invoice.objects.create(
            client=self.client,
            status=INVOICE_STATUS_FINALIZED,
            frozen_total_cents=20000,
        )
        self.correction = {
            "payment_id": self.receipt.pk,
            "amount_cents": 15000,
            "components": {
                "service_cents": 15000,
                "reimbursement_cents": 0,
                "credit_cents": 0,
                "advance_cents": 0,
            },
            "evidence": {
                "reference": self.receipt.reference,
                "evidence_note": "teller slip shows $150 for this deposit",
            },
        }
        self.correction_plan = hb.preview_historical_batch_correction(
            self.bank, self.correction, reviewer="owner"
        )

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

    def test_correction_and_application_never_overspend_the_same_receipt(self):
        barrier = threading.Barrier(2)
        outcomes = {}

        def worker(index):
            try:
                barrier.wait()
                if index == 0:
                    hb.confirm_historical_batch_correction(
                        self.bank,
                        self.correction,
                        reviewer="owner",
                        reason="deposit corrected to 150",
                        expected_signature=self.correction_plan.signature,
                    )
                else:
                    payment_service.apply_payment(
                        self.receipt,
                        [{
                            "invoice": self.invoice,
                            "amount_cents": 18000,
                            "effective_date": APPLY_DATE,
                        }],
                        request_id="apply-f4-race",
                    )
                outcomes[index] = "ok"
            except (
                hb.HistoricalBatchBlocked,
                hb.HistoricalBatchConflict,
                payment_service.PaymentServiceError,
            ) as exc:
                outcomes[index] = f"refused:{type(exc).__name__}"
            except Exception as exc:  # pragma: no cover - race diagnostics
                outcomes[index] = f"err:{type(exc).__name__}"
            finally:
                connections["default"].close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        connections["default"].close()

        self.assertFalse(
            any(value.startswith("err:") for value in outcomes.values()), outcomes
        )
        receipt = ClientPayment.objects.get(pk=self.receipt.pk)
        correction = HistoricalBatchCorrection.objects.filter(
            payment=receipt
        ).order_by("-revision", "-pk").first()
        applied = PaymentApplication.objects.filter(
            payment=receipt, status=APPLICATION_APPLIED
        ).aggregate(total=Sum("amount_cents"))["total"] or 0
        cap = int(correction.amount_cents) if correction is not None else 20000
        # The invariant: whatever stands committed never exceeds what the source is
        # CURRENTLY reviewed to be, and no counter went negative or invalid.
        self.assertLessEqual(applied + int(receipt.reserved_cents), cap, outcomes)
        self.assertGreaterEqual(receipt.consumed_cents, 0)
        self.assertGreaterEqual(receipt.reserved_cents, 0)
        self.assertLessEqual(int(receipt.consumed_cents) + int(receipt.reserved_cents), cap)
        # At most one of the two competing operations could land.
        self.assertTrue(correction is None or applied == 0, outcomes)
        self.assertEqual(int(receipt.amount_cents), 20000, "evidence preserved")
