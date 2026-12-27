"""M6-003 (first slice): tests for the read-only existing-event candidate read.

Everything is synthetic and account-scoped. Covered: a posted receipt on a cash
account and the same shape on a card account (the owed convention inverts the
sign); amount, direction, currency and zero-amount disagreements as hard
conflicts; a pending receipt and a destinationless pending receipt as review
blockers that are never treated as posted; two exactly equal posted receipts that
stay selectable instead of auto-matched; a backfilled historical receipt that is
one candidate corroborated by the live receipt rather than two matches, with its
opening bridge in the lineage; a reviewed charge on a card and on a cash account;
a corrected charge whose current basis and preserved original facts stay visible
with its full posting chain, and the same history as a hard conflict on the
account it no longer funds; an unreviewed capture and an audited no-post decision
as blockers; a vendor refund on a card and on a cash account; a refund that
touches issued billing as a review blocker; an event that already carries
statement-row evidence staying visible as lineage; and that the candidate read
writes, posts and links nothing.

The three review findings this slice tightens are each covered by a real-fixture
regression: an open fact about a source — a duplicate-review flag, a reversal — is
never overridden by a real posted revision standing behind it; a source is read only
when its recorded gross equals the movement exactly or one of its own recorded dates
equals the statement date, so an unrelated older record matching neither is not
returned while a plausible one stays visible as the conflict it is; and two identities
of one event key merge into one entry that carries their disagreement as a conflict
instead of becoming two selectable rows.

No transfer pairing, no date-window policy, no confirmation: those stay OPEN.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import FrozenInstanceError
from datetime import date

from django.test import TestCase

from core import historical_batch as hb
from core import ledger, ledger_cutover as cv, ledger_mapping as lm, statement_imports
from core import statement_match_candidates as smc
from core.expense_corrections import confirm_expense_correction, prepare_expense_correction
from core.expense_refunds import confirm_expense_refund, prepare_expense_refund
from core.expense_reimbursements import link_expense_to_purchase
from core.expense_review import confirm_expense_review, prepare_expense_review
from core.expenses import capture_expense, new_capture_token
from core.invoices import create_draft
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    CLIENT_PAYMENT_PENDING,
    CLIENT_PAYMENT_RECEIVED,
    CURRENCY_USD,
    POSTING_STATUS_NO_POST,
    POSTING_STATUS_POSTED,
    Business,
    Client,
    ClientPayment,
    EvidenceLink,
    ExpenseCapture,
    ExpenseCorrection,
    ExpenseRefund,
    ExpenseReview,
    FinancialAccount,
    HistoricalBackfillBatch,
    HistoricalBatchItem,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    MOVEMENT_SOURCE_ORIGINAL,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_PERSONAL,
    PeriodImpact,
    PostingRecord,
    StatementImport,
    StatementImportProfile,
    StatementImportRow,
    StatementMovement,
    StatementMovementSource,
    StatementReconciliation,
)
from core.payments import reverse_payment
from core.posting import link_evidence
from core.purchases import allocate_purchases_to_draft

MAPPING = {
    "date": "date", "description": "description", "amount": "amount",
    "date_format": "%Y-%m-%d", "delimiter": ",",
    "polarity": "positive_is_increase",
}
CAPTURE_DATE = date(2026, 10, 12)
STATEMENT_DATE = date(2026, 11, 2)
ANCHOR = date(2026, 8, 31)
HISTORICAL_DATE = date(2026, 2, 15)


def _stage_row(account, amount_cents, statement_date, currency=None, description="Synthetic row"):
    """Record one staged import row exactly as M6-001 would, for a movement to bind to."""
    mapping_hash = statement_imports.mapping_fingerprint(MAPPING)
    profile, _ = StatementImportProfile.objects.get_or_create(
        account=account, mapping_hash=mapping_hash, defaults={"mapping": MAPPING})
    content = b"date,description,amount\n"
    statement_import = StatementImport.objects.create(
        request_id=uuid.uuid4(), profile=profile,
        storage_key=f"synthetic-{uuid.uuid4().hex}.csv",
        original_filename="synthetic.csv",
        file_sha256=hashlib.sha256(content).hexdigest(),
        byte_length=len(content), header=["date", "description", "amount"], actor="owner")
    return StatementImportRow.objects.create(
        statement_import=statement_import, ordinal=1, line_start=2, line_end=2,
        raw_fields=[statement_date.isoformat(), description, str(amount_cents)],
        statement_date=statement_date, amount_cents=amount_cents,
        description=description, currency=currency, errors=[])


class CandidateTestBase(TestCase):
    """One synthetic book: two business accounts, one personal card, the fixed chart."""

    def setUp(self):
        self.customer = Client.objects.create(name="Synthetic customer")
        self.bank = FinancialAccount.objects.create(
            name="Business checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_BUSINESS)
        self.card = FinancialAccount.objects.create(
            name="Business card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership=OWNERSHIP_BUSINESS)
        self.personal_card = FinancialAccount.objects.create(
            name="Personal card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership=OWNERSHIP_PERSONAL)
        ledger.ensure_chart()
        self.category = LedgerAccount.objects.get(code="5000")

    # --- fixtures ---------------------------------------------------------------
    def movement(self, account, amount_cents, *, on=STATEMENT_DATE, currency=None,
                 description="Synthetic row"):
        row = _stage_row(account, amount_cents, on, currency, description)
        movement = StatementMovement.objects.create(
            account=account, original_row=row, statement_date=on,
            amount_cents=amount_cents, currency=currency or CURRENCY_USD,
            description=description, actor="owner")
        StatementMovementSource.objects.create(
            movement=movement, source_row=row, kind=MOVEMENT_SOURCE_ORIGINAL,
            actor="owner", reason="synthetic original occurrence")
        return movement

    def receipt(self, account, amount_cents, *, request_id=None,
                received_on=date(2026, 3, 1), bank_posted_on=None, notice_date=None,
                needs_review=False, status=CLIENT_PAYMENT_RECEIVED, post=True):
        payment = ClientPayment.objects.create(
            client=self.customer, request_id=request_id or f"req-{uuid.uuid4().hex[:12]}",
            amount_cents=amount_cents, status=status, received_on=received_on,
            bank_posted_on=bank_posted_on, notice_date=notice_date,
            needs_review=needs_review, destination_account=account,
            recorded_by="owner", reference="synthetic-deposit")
        if post and status == CLIENT_PAYMENT_RECEIVED:
            lm.post_receipt(payment=payment, service_cents=amount_cents,
                            actor="owner", reason="synthetic reviewed receipt")
        return payment

    def expense(self, account, amount_cents, *, on=CAPTURE_DATE, classification="business",
                personal_cents=0, ledger_id="use"):
        capture, _created = capture_expense(
            new_capture_token(), on, amount_cents, vendor="Synthetic supplier",
            business_purpose="Customer equipment", funding_account=account)
        facts = {
            "classification": classification,
            "funding_account_id": account.pk,
            "expense_ledger_id": self.category.pk if ledger_id else None,
            "business_cents": amount_cents - personal_cents,
            "personal_cents": personal_cents,
        }
        plan = prepare_expense_review(capture.pk, **facts)
        confirm_expense_review(capture.pk, **facts, actor="synthetic owner",
                               expected_digest=plan.digest)
        return capture

    def refund(self, capture, account, amount_cents, *, on=date(2026, 10, 14), personal_cents=0):
        facts = {
            "request_id": uuid.uuid4(), "destination_account_id": account.pk,
            "received_on": on, "amount_cents": amount_cents,
            "business_cents": amount_cents - personal_cents, "personal_cents": personal_cents,
            "reason": "Vendor credited the returned item",
        }
        plan = prepare_expense_refund(capture.pk, **facts)
        return confirm_expense_refund(capture.pk, **facts, actor="synthetic owner",
                                      expected_digest=plan.digest)

    def correct(self, capture, *, funding, business_cents, personal_cents,
                classification="mixed", on=date(2026, 11, 2)):
        facts = {
            "classification": classification, "funding_account_id": funding.pk,
            "expense_ledger_id": self.category.pk if business_cents else None,
            "business_cents": business_cents, "personal_cents": personal_cents,
            "effective_date": on, "reason": "The funding account was recorded wrong",
        }
        request_id = uuid.uuid4()
        plan = prepare_expense_correction(capture.pk, request_id=request_id, **facts)
        return confirm_expense_correction(capture.pk, request_id=request_id,
                                          actor="synthetic owner", expected_digest=plan.digest,
                                          **facts)

    def backfill(self, account, payment):
        selections = [{
            "payment_id": payment.pk,
            "components": {"service_cents": payment.amount_cents, "reimbursement_cents": 0,
                           "credit_cents": 0, "advance_cents": 0},
        }]
        plan = hb.preview_historical_batch(account=account, selections=selections,
                                           reviewer="owner")
        self.assertTrue(plan.ok, plan.missing_facts or plan.blocked)
        hb.confirm_historical_batch(account=account, selections=selections, reviewer="owner",
                                    reason="synthetic backfill batch",
                                    expected_signature=plan.signature)
        return HistoricalBatchItem.objects.get(payment=payment)

    @staticmethod
    def only(candidates):
        assert len(candidates) == 1, [c.source_label for c in candidates]
        return candidates[0]

    @staticmethod
    def text(candidate):
        return " ".join(list(candidate.conflicts) + list(candidate.blockers)
                        + list(candidate.notes))

    @staticmethod
    def of_kind(candidates, kind):
        found = [c for c in candidates if c.kind == kind]
        assert len(found) == 1, [c.source_label for c in candidates]
        return found[0]


# ---------------------------------------------------------------------------
# Live receipts
# ---------------------------------------------------------------------------

class ReceiptCandidateTests(CandidateTestBase):
    def test_posted_receipt_on_a_cash_account_is_one_compatible_candidate(self):
        payment = self.receipt(self.bank, 250000, received_on=date(2026, 10, 30),
                               bank_posted_on=STATEMENT_DATE)
        movement = self.movement(self.bank, 250000)

        candidate = self.only(smc.find_existing_candidates(movement.pk))
        self.assertEqual(candidate.kind, smc.KIND_CLIENT_PAYMENT)
        self.assertEqual(candidate.source_id, payment.pk)
        self.assertEqual(candidate.account_id, self.bank.pk)
        self.assertEqual(candidate.currency, CURRENCY_USD)
        self.assertEqual((candidate.gross_cents, candidate.signed_cents), (250000, 250000))
        self.assertEqual(candidate.direction, smc.DIRECTION_INCREASE)
        # The recorded dates are used, never invented: received is the economic
        # date, the later bank-posted date is the statement side.
        self.assertEqual(candidate.economic_date, date(2026, 10, 30))
        self.assertEqual(candidate.recorded_statement_date, STATEMENT_DATE)
        self.assertEqual(candidate.match_date, STATEMENT_DATE)
        self.assertEqual(candidate.event_key, f"evt-receipt-{payment.pk}")
        self.assertEqual((candidate.revision, candidate.revisions), (1, (1,)))
        posting = PostingRecord.objects.get(event_key=candidate.event_key)
        self.assertEqual(candidate.posting_status, posting.status)
        self.assertTrue(candidate.compatible, self.text(candidate))
        self.assertFalse(candidate.ambiguous)
        self.assertEqual(candidate.conflicts, ())
        self.assertEqual(candidate.blockers, ())
        self.assertEqual(candidate.lineage["client"], "Synthetic customer")
        self.assertEqual(candidate.lineage["status"], CLIENT_PAYMENT_RECEIVED)
        self.assertEqual(candidate.lineage["request_id"], payment.request_id)
        self.assertEqual(candidate.lineage["postings"], [{
            "revision": 1, "status": POSTING_STATUS_POSTED, "entry_id": posting.entry_id,
            "economic_date": posting.fact_snapshot["economic_date"],
            "evidence_refs": posting.evidence_refs}])
        # The receipt's own source evidence is part of the lineage the owner sees.
        self.assertIn({"kind": "m3_receipt", "ref": str(payment.pk)},
                      candidate.lineage["postings"][0]["evidence_refs"])
        self.assertIn("bank-posted", self.text(candidate))

    def test_the_same_receipt_on_a_card_account_registers_as_less_owed(self):
        payment = self.receipt(self.card, 90000)
        movement = self.movement(self.card, -90000)

        candidate = self.only(smc.find_existing_candidates(movement.pk))
        self.assertEqual(candidate.source_id, payment.pk)
        self.assertEqual((candidate.gross_cents, candidate.signed_cents), (90000, -90000))
        self.assertEqual(candidate.direction, smc.DIRECTION_DECREASE)
        self.assertTrue(candidate.compatible, self.text(candidate))

        # A card movement that reads as *more* owed is a direction conflict, not a
        # receipt reinterpreted to fit.
        opposite = self.only(smc.find_existing_candidates(self.movement(self.card, 90000).pk))
        self.assertFalse(opposite.compatible)
        self.assertEqual(len(opposite.conflicts), 1)
        self.assertIn("Direction disagrees", opposite.conflicts[0])
        self.assertIn("increase", opposite.conflicts[0])

    def test_amount_and_currency_disagreements_are_hard_conflicts(self):
        # The statement date is one of this receipt's own recorded dates, so it is read
        # for this movement even though its gross does not match: the disagreement is
        # reported, never dropped.
        self.receipt(self.bank, 120000, bank_posted_on=STATEMENT_DATE)
        candidate = self.only(smc.find_existing_candidates(self.movement(self.bank, 120001).pk))
        self.assertFalse(candidate.compatible)
        self.assertIn("Gross amount disagrees", candidate.conflicts[0])
        self.assertEqual(candidate.gross_cents, 120000)

        # A synthetic stand-in for a future non-USD statement: the disagreement is
        # reported, never converted, because currency is not correctable.
        foreign = self.only(smc.find_existing_candidates(
            self.movement(self.bank, 120000, currency="EUR").pk))
        self.assertFalse(foreign.compatible)
        self.assertIn("Currency disagrees", foreign.conflicts[0])

    def test_pending_and_destinationless_receipts_are_blockers_never_posted(self):
        # Its own notice date is the statement date, so this receipt stays in view for
        # every movement on this account that day, including the amount disagreement
        # asserted below.
        pending = self.receipt(self.bank, 40000, status=CLIENT_PAYMENT_PENDING,
                               received_on=None, notice_date=STATEMENT_DATE, post=False)
        candidate = self.only(smc.find_existing_candidates(self.movement(self.bank, 40000).pk))
        self.assertEqual(candidate.source_id, pending.pk)
        self.assertFalse(candidate.compatible)
        self.assertEqual(candidate.posting_status, smc.POSTING_UNPOSTED)
        self.assertIsNone(candidate.revision)
        self.assertEqual(candidate.revisions, ())
        self.assertIn("This receipt is pending", self.text(candidate))
        self.assertIn("No posting exists", self.text(candidate))
        self.assertIn("no economic date", self.text(candidate))

        # A pending receipt with no chosen destination has no register side at all:
        # it is surfaced with its blockers instead of being assumed into this account.
        floating = ClientPayment.objects.create(
            client=self.customer, request_id=f"req-{uuid.uuid4().hex[:12]}", amount_cents=70000,
            status=CLIENT_PAYMENT_PENDING, notice_date=date(2026, 10, 29), recorded_by="owner")
        candidates = smc.find_existing_candidates(self.movement(self.bank, 70000).pk)
        candidate = next(c for c in candidates if c.source_id == floating.pk)
        self.assertIsNone(candidate.account_id)
        self.assertFalse(candidate.compatible)
        self.assertIn("M3-DEST-001", self.text(candidate))
        self.assertIn("No destination account is chosen yet", self.text(candidate))
        # The account's own pending receipt is still read here, and its amount
        # disagreement stays a hard conflict: nothing is quietly swapped out.
        other = next(c for c in candidates if c.source_id == pending.pk)
        self.assertIn("Gross amount disagrees", other.conflicts[0])
        self.assertFalse(other.compatible)

    def test_a_posted_receipt_with_an_open_review_flag_is_never_compatible(self):
        # The reviewed finding's exact shape: the account, the statement date and the
        # cents all agree, and a real posted revision stands behind the receipt — but
        # the receipt itself still carries an open duplicate review flag.
        payment = self.receipt(self.bank, 250000, received_on=date(2026, 10, 30),
                               bank_posted_on=STATEMENT_DATE, needs_review=True)
        movement = self.movement(self.bank, 250000)

        candidate = self.only(smc.find_existing_candidates(movement.pk))
        self.assertEqual(candidate.source_id, payment.pk)
        self.assertEqual(candidate.account_id, self.bank.pk)
        self.assertEqual((candidate.gross_cents, candidate.match_date), (250000, STATEMENT_DATE))
        self.assertEqual(candidate.conflicts, ())
        # The posting lineage really is there, and it is shown.
        self.assertEqual(candidate.posting_status, POSTING_STATUS_POSTED)
        self.assertEqual((candidate.revision, candidate.revisions), (1, (1,)))
        # What decides is the open fact about the source, not the revision behind it.
        self.assertFalse(candidate.compatible)
        self.assertFalse(candidate.ambiguous)
        self.assertTrue(candidate.blockers)
        self.assertIn("open duplicate review flag", self.text(candidate))
        self.assertIn("does not make this selectable", self.text(candidate))
        self.assertTrue(candidate.lineage["needs_review"])
        self.assertEqual(candidate.lineage["status"], CLIENT_PAYMENT_RECEIVED)
        # The stored posting snapshot is passed through as the ISO text it is.
        posting = PostingRecord.objects.get(event_key=candidate.event_key)
        snapshot_date = candidate.lineage["postings"][0]["economic_date"]
        self.assertIsInstance(snapshot_date, str)
        self.assertEqual(snapshot_date, posting.fact_snapshot["economic_date"])

        # The same flag in the shape the duplicate check actually records it: needs_review
        # plus a duplicate_of link. Both receipts stay visible, neither is a match, and the
        # link the owner has to decide between is part of the lineage.
        twin = self.receipt(self.bank, 250000, received_on=date(2026, 10, 31),
                            bank_posted_on=STATEMENT_DATE, needs_review=True)
        ClientPayment.objects.filter(pk=twin.pk).update(duplicate_of=payment)
        candidates = smc.find_existing_candidates(movement.pk)
        self.assertEqual({c.source_id for c in candidates}, {payment.pk, twin.pk})
        for candidate in candidates:
            self.assertFalse(candidate.compatible)
            self.assertFalse(candidate.ambiguous)
            self.assertIn("open duplicate review flag", self.text(candidate))
        self.assertEqual({c.source_id: c.lineage["duplicate_of"] for c in candidates},
                         {payment.pk: None, twin.pk: payment.pk})

    def test_a_reversed_receipt_keeps_its_lineage_but_is_never_a_match(self):
        payment = self.receipt(self.bank, 30000, received_on=date(2026, 10, 30),
                               bank_posted_on=STATEMENT_DATE)
        reversed_payment = reverse_payment(payment, "Duplicate of an earlier deposit",
                                           actor="owner")

        candidate = self.only(smc.find_existing_candidates(self.movement(self.bank, 30000).pk))
        self.assertEqual(candidate.source_id, reversed_payment.pk)
        # The ledger revision the reversal did not rewrite is still part of the history.
        self.assertEqual(candidate.posting_status, POSTING_STATUS_POSTED)
        self.assertEqual(candidate.revisions, (1,))
        self.assertFalse(candidate.compatible)
        self.assertIn("This receipt was reversed", self.text(candidate))
        self.assertIn("money did not stay in this account", self.text(candidate))
        self.assertIn("does not make this selectable", self.text(candidate))

    def test_two_equal_posted_receipts_stay_selectable_instead_of_auto_matched(self):
        first = self.receipt(self.bank, 12000, request_id="req-a")
        second = self.receipt(self.bank, 12000, request_id="req-b",
                              received_on=date(2026, 3, 2))
        movement = self.movement(self.bank, 12000)

        candidates = smc.find_existing_candidates(movement.pk)
        self.assertEqual({c.source_id for c in candidates}, {first.pk, second.pk})
        self.assertTrue(all(c.compatible for c in candidates))
        self.assertTrue(all(c.ambiguous for c in candidates))
        for candidate in candidates:
            self.assertIn("choose one deliberately", self.text(candidate))
        # Nothing ranked or claimed: no evidence link exists on either event.
        self.assertEqual(EvidenceLink.objects.count(), 0)

    def test_a_candidate_that_already_carries_statement_evidence_stays_visible(self):
        payment = self.receipt(self.bank, 15000)
        posting = PostingRecord.objects.get(event_key=f"evt-receipt-{payment.pk}")
        link_evidence(posting.event_key, posting.revision,
                      {"kind": "csv_row", "ref": "already-claimed-row"})

        candidate = self.only(smc.find_existing_candidates(self.movement(self.bank, 15000).pk))
        self.assertTrue(candidate.compatible, self.text(candidate))
        self.assertIn("already carries 1 statement-row evidence link", self.text(candidate))
        self.assertIn({"kind": "csv_row", "ref": "already-claimed-row"},
                      candidate.lineage["postings"][0]["evidence_refs"])

    def test_an_unknown_movement_raises_and_an_account_with_nothing_recorded_is_empty(self):
        with self.assertRaises(smc.MovementNotFoundError):
            smc.find_existing_candidates(0)
        self.assertEqual(smc.find_existing_candidates(self.movement(self.bank, 100).pk), [])


# ---------------------------------------------------------------------------
# Historical backfill sources
# ---------------------------------------------------------------------------

class HistoricalCandidateTests(CandidateTestBase):
    def setUp(self):
        super().setUp()
        cv.record_opening_position(
            account=self.bank, closing_balance_cents=100000, economic_date=ANCHOR,
            source_ref={"kind": "statement", "ref": "synthetic-anchor"}, reviewer="owner")

    def test_backfilled_receipt_is_one_candidate_corroborated_by_the_live_receipt(self):
        payment = self.receipt(self.bank, 20000, received_on=HISTORICAL_DATE, post=False)
        item = self.backfill(self.bank, payment)
        movement = self.movement(self.bank, 20000, on=HISTORICAL_DATE)

        candidate = self.only(smc.find_existing_candidates(movement.pk))
        # The same economic event recorded through two source identities is one
        # candidate, not two matches, and the second identity stays visible.
        self.assertEqual(candidate.kind, smc.KIND_HISTORICAL_RECEIPT)
        self.assertEqual(candidate.source_id, item.pk)
        self.assertEqual(candidate.event_key, item.event_key)
        self.assertEqual(candidate.gross_cents, 20000)
        self.assertTrue(candidate.compatible, self.text(candidate))
        self.assertFalse(candidate.ambiguous)
        self.assertEqual(candidate.lineage["corroborated_by"], [{
            "kind": smc.KIND_CLIENT_PAYMENT, "source_id": payment.pk,
            "source_label": f"Client payment {payment.pk} (Synthetic customer)"}])
        self.assertIn("corroborated rather than matched twice", self.text(candidate))
        self.assertEqual(candidate.lineage["batch_key"], item.batch.batch_key)
        self.assertEqual(candidate.lineage["batch_anchor"]["date"], ANCHOR.isoformat())
        self.assertEqual(candidate.lineage["batch_anchor"]["balance_cents"], 100000)
        self.assertEqual(candidate.lineage["bridge_entry_id"], item.bridge_entry_id)
        self.assertIn("opening bridge", self.text(candidate))
        self.assertEqual(HistoricalBackfillBatch.objects.count(), 1)

    def test_a_statement_date_outside_the_recorded_dates_is_a_note_not_a_conflict(self):
        payment = self.receipt(self.bank, 20000, received_on=HISTORICAL_DATE, post=False)
        self.backfill(self.bank, payment)
        candidate = self.only(smc.find_existing_candidates(
            self.movement(self.bank, 20000, on=date(2026, 11, 20)).pk))
        self.assertTrue(candidate.compatible, self.text(candidate))
        self.assertEqual(candidate.conflicts, ())
        self.assertIn("Institution candidate windows are OPEN", self.text(candidate))

    def test_a_backfilled_source_behind_a_flagged_receipt_is_not_compatible(self):
        # The batch posted this event, so its posting lineage is complete — and that
        # still does not settle an open duplicate flag on the receipt behind it.
        payment = self.receipt(self.bank, 20000, received_on=HISTORICAL_DATE,
                               needs_review=True, post=False)
        item = self.backfill(self.bank, payment)

        candidate = self.only(smc.find_existing_candidates(
            self.movement(self.bank, 20000, on=HISTORICAL_DATE).pk))
        self.assertEqual(candidate.kind, smc.KIND_HISTORICAL_RECEIPT)
        self.assertEqual(candidate.source_id, item.pk)
        self.assertEqual(candidate.posting_status, POSTING_STATUS_POSTED)
        self.assertIsNotNone(candidate.revision)
        self.assertFalse(candidate.compatible)
        # The historical identity itself states the open fact, not only the live receipt
        # it is corroborated by.
        self.assertIn("receipt behind this historical source", " ".join(candidate.blockers))
        self.assertIn("open duplicate review flag", self.text(candidate))
        self.assertIn("does not make this selectable", self.text(candidate))
        self.assertTrue(candidate.lineage["payment_needs_review"])
        self.assertEqual(candidate.lineage["corroborated_by"], [{
            "kind": smc.KIND_CLIENT_PAYMENT, "source_id": payment.pk,
            "source_label": f"Client payment {payment.pk} (Synthetic customer)"}])

    def test_a_backfilled_source_behind_a_reversed_receipt_is_not_compatible(self):
        payment = self.receipt(self.bank, 20000, received_on=HISTORICAL_DATE, post=False)
        item = self.backfill(self.bank, payment)
        reverse_payment(payment, "The deposit was returned to the customer", actor="owner")

        candidate = self.only(smc.find_existing_candidates(
            self.movement(self.bank, 20000, on=HISTORICAL_DATE).pk))
        self.assertEqual(candidate.source_id, item.pk)
        self.assertEqual(candidate.posting_status, POSTING_STATUS_POSTED)
        self.assertFalse(candidate.compatible)
        self.assertIn("receipt behind this historical source was reversed",
                      self.text(candidate))
        self.assertEqual(candidate.lineage["payment_status"], "reversed")

    def test_two_identities_of_one_event_that_disagree_stay_one_conflicted_candidate(self):
        payment = self.receipt(self.bank, 20000, received_on=HISTORICAL_DATE, post=False)
        item = self.backfill(self.bank, payment)
        # Drift between the two identities of one event key: the batch item now records
        # a different gross from the receipt it names, which is exactly the state the
        # backfill checkpoint check exists to catch. One event stays one candidate.
        HistoricalBatchItem.objects.filter(pk=item.pk).update(amount_cents=21000)

        candidates = smc.find_existing_candidates(
            self.movement(self.bank, 21000, on=HISTORICAL_DATE).pk)
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate.source_id, item.pk)
        self.assertEqual(candidate.event_key, item.event_key)
        self.assertEqual(candidate.gross_cents, 21000)
        # The second identity is lineage, never a second selectable row.
        self.assertEqual(candidate.lineage["corroborated_by"], [{
            "kind": smc.KIND_CLIENT_PAYMENT, "source_id": payment.pk,
            "source_label": f"Client payment {payment.pk} (Synthetic customer)"}])
        self.assertEqual({c.kind for c in candidates}, {smc.KIND_HISTORICAL_RECEIPT})
        conflict = " ".join(candidate.conflicts)
        self.assertIn("One event identity", conflict)
        self.assertIn("$210.00 against $200.00", conflict)
        self.assertIn("never two selectable rows", conflict)
        self.assertFalse(candidate.compatible)
        self.assertFalse(candidate.ambiguous)


# ---------------------------------------------------------------------------
# Reviewed expense charges and corrections
# ---------------------------------------------------------------------------

class ExpenseCandidateTests(CandidateTestBase):
    def test_reviewed_charge_uses_the_funding_account_s_own_convention(self):
        on_card = self.expense(self.card, 12000)
        on_cash = self.expense(self.bank, 12000)

        card_candidate = self.only(
            smc.find_existing_candidates(self.movement(self.card, 12000).pk))
        self.assertEqual(card_candidate.kind, smc.KIND_EXPENSE_CHARGE)
        self.assertEqual(card_candidate.source_id, on_card.pk)
        self.assertEqual((card_candidate.gross_cents, card_candidate.signed_cents), (12000, 12000))
        self.assertEqual(card_candidate.direction, smc.DIRECTION_INCREASE)
        self.assertEqual(card_candidate.economic_date, CAPTURE_DATE)
        self.assertTrue(card_candidate.compatible, self.text(card_candidate))
        self.assertEqual(card_candidate.event_key, on_card.derived_event_key)
        self.assertEqual(card_candidate.lineage["expense_ledger_code"], "5000")
        self.assertEqual(card_candidate.lineage["current_funding_ownership"], OWNERSHIP_BUSINESS)

        cash_candidate = self.only(
            smc.find_existing_candidates(self.movement(self.bank, -12000).pk))
        self.assertEqual(cash_candidate.source_id, on_cash.pk)
        self.assertEqual((cash_candidate.gross_cents, cash_candidate.signed_cents), (12000, -12000))
        self.assertEqual(cash_candidate.direction, smc.DIRECTION_DECREASE)
        self.assertTrue(cash_candidate.compatible, self.text(cash_candidate))

        # A card charge read as *less* owed is a direction conflict.
        flipped = self.only(smc.find_existing_candidates(self.movement(self.card, -12000).pk))
        self.assertFalse(flipped.compatible)
        self.assertIn("Direction disagrees", flipped.conflicts[0])

    def test_corrected_charge_shows_the_current_basis_and_keeps_the_original_facts(self):
        capture = self.expense(self.personal_card, 10000)
        correction = self.correct(capture, funding=self.card, business_cents=6000,
                                  personal_cents=4000)

        candidate = self.only(smc.find_existing_candidates(self.movement(self.card, 10000).pk))
        self.assertTrue(candidate.compatible, self.text(candidate))
        self.assertEqual(candidate.gross_cents, 10000)
        self.assertEqual(candidate.event_key, capture.derived_event_key)
        # One economic event: the correction is a later revision under the same key.
        self.assertEqual(candidate.revisions, (1, 2, 3))
        self.assertEqual(candidate.revision, 3)
        self.assertEqual(candidate.posting_status, POSTING_STATUS_POSTED)
        lineage = candidate.lineage
        self.assertEqual(lineage["current_basis"], "correction")
        self.assertEqual(lineage["current_split"], [6000, 4000])
        self.assertEqual(lineage["current_funding_account_id"], self.card.pk)
        self.assertEqual(lineage["reviewed_split"], [10000, 0])
        self.assertEqual(lineage["reviewed_funding_account_id"], self.personal_card.pk)
        self.assertEqual(lineage["capture_amount_cents"], 10000)
        self.assertEqual(lineage["capture_date"], CAPTURE_DATE.isoformat())
        self.assertEqual(lineage["correction_request_id"], str(correction.request_id))
        self.assertEqual([p["status"] for p in lineage["postings"]], ["posted", "posted", "posted"])
        self.assertIn("preserved source facts", self.text(candidate))

        # The same history read on the account it no longer funds is a hard conflict,
        # kept visible as the conflicting history it is.
        stale = self.only(
            smc.find_existing_candidates(self.movement(self.personal_card, 10000).pk))
        self.assertFalse(stale.compatible)
        self.assertIn("not this", " ".join(stale.conflicts))
        self.assertIn("The current recorded basis funds this purchase on",
                      " ".join(stale.blockers))
        self.assertEqual(ExpenseCorrection.objects.count(), 1)
        self.assertEqual(ExpenseReview.objects.count(), 1)

    def test_unreviewed_capture_and_no_post_decision_are_blockers_not_matches(self):
        unreviewed, _created = capture_expense(
            new_capture_token(), CAPTURE_DATE, 8000, vendor="Synthetic supplier",
            business_purpose="Customer equipment", funding_account=self.card)
        candidate = self.only(smc.find_existing_candidates(self.movement(self.card, 8000).pk))
        self.assertEqual(candidate.source_id, unreviewed.pk)
        self.assertEqual(candidate.posting_status, smc.POSTING_UNPOSTED)
        self.assertFalse(candidate.compatible)
        self.assertIn("no owner review yet", self.text(candidate))

        personal = self.expense(self.personal_card, 5000, classification="personal",
                                personal_cents=5000, ledger_id=None)
        self.assertTrue(ExpenseReview.objects.get(capture=personal).no_business_posting)
        candidate = self.only(
            smc.find_existing_candidates(self.movement(self.personal_card, 5000).pk))
        self.assertEqual(candidate.posting_status, POSTING_STATUS_NO_POST)
        self.assertFalse(candidate.compatible)
        self.assertIn("personal-only activity", self.text(candidate))

    def test_a_no_post_decision_replaced_by_a_posted_correction_is_not_blocked_by_the_original(self):
        capture = self.expense(self.personal_card, 7000, classification="personal",
                               personal_cents=7000, ledger_id=None)
        self.assertTrue(ExpenseReview.objects.get(capture=capture).no_business_posting)
        self.correct(capture, funding=self.card, business_cents=7000, personal_cents=0,
                     classification="business")

        # The audited correction is the current recorded basis and posts the movement,
        # so the original no-post decision is history here, not a blocker on it.
        candidate = self.only(smc.find_existing_candidates(self.movement(self.card, 7000).pk))
        self.assertEqual(candidate.posting_status, POSTING_STATUS_POSTED)
        self.assertTrue(len(candidate.revisions) >= 2, candidate.revisions)
        self.assertEqual(candidate.revision, max(candidate.revisions))
        self.assertEqual(candidate.blockers, ())
        self.assertTrue(candidate.compatible, self.text(candidate))
        self.assertEqual(candidate.lineage["current_basis"], "correction")
        self.assertTrue(candidate.lineage["reviewed_no_business_posting"])
        self.assertEqual(candidate.lineage["current_split"], [7000, 0])
        self.assertIn("the original decision stays visible as history", self.text(candidate))

        # The account the charge no longer funds still sees the conflicting history.
        stale = self.only(smc.find_existing_candidates(self.movement(self.personal_card, 7000).pk))
        self.assertFalse(stale.compatible)
        self.assertIn("The current recorded basis funds this purchase on",
                      " ".join(stale.blockers))

    def test_a_zero_movement_matches_nothing_recorded(self):
        self.expense(self.card, 12000)
        self.receipt(self.card, 12000, received_on=CAPTURE_DATE)
        # Both records are read because the statement date is one of their own recorded
        # dates; a zero row still cannot be either of them.
        candidates = smc.find_existing_candidates(self.movement(self.card, 0, on=CAPTURE_DATE).pk)
        self.assertTrue(candidates)
        for candidate in candidates:
            self.assertFalse(candidate.compatible)
            self.assertIn("no balance change", " ".join(candidate.conflicts))


# ---------------------------------------------------------------------------
# Vendor refunds
# ---------------------------------------------------------------------------

class RefundCandidateTests(CandidateTestBase):
    def test_card_refund_candidate_reduces_what_the_card_owes(self):
        capture = self.expense(self.card, 10000)
        refund = self.refund(capture, self.card, 5000)

        candidates = smc.find_existing_candidates(self.movement(self.card, -5000, on=CAPTURE_DATE).pk)
        self.assertEqual({c.kind for c in candidates},
                         {smc.KIND_VENDOR_REFUND, smc.KIND_EXPENSE_CHARGE})
        candidate = self.of_kind(candidates, smc.KIND_VENDOR_REFUND)
        self.assertEqual(candidate.source_id, refund.pk)
        self.assertEqual((candidate.gross_cents, candidate.signed_cents), (5000, -5000))
        self.assertEqual(candidate.direction, smc.DIRECTION_DECREASE)
        self.assertEqual(candidate.economic_date, date(2026, 10, 14))
        self.assertTrue(candidate.compatible, self.text(candidate))
        self.assertEqual(candidate.event_key, f"evt-expense-refund-{refund.request_id}")
        self.assertEqual(candidate.revisions, (1,))
        # The charge it offsets stays visible as lineage, not as a second posting.
        self.assertEqual(candidate.lineage["charge_event_key"], capture.derived_event_key)
        self.assertEqual(candidate.lineage["original_posting"]["revision"], 1)
        self.assertEqual(candidate.lineage["refund_split"], [5000, 0])

        # The charge itself is not this movement: its gross disagrees.
        charge = self.of_kind(candidates, smc.KIND_EXPENSE_CHARGE)
        self.assertFalse(charge.compatible)
        self.assertIn("Gross amount disagrees", charge.conflicts[0])

    def test_cash_refund_candidate_raises_the_funds_held(self):
        capture = self.expense(self.bank, 10000)
        refund = self.refund(capture, self.bank, 5000)

        candidates = smc.find_existing_candidates(self.movement(self.bank, 5000, on=CAPTURE_DATE).pk)
        candidate = self.of_kind(candidates, smc.KIND_VENDOR_REFUND)
        self.assertEqual(candidate.source_id, refund.pk)
        self.assertEqual((candidate.gross_cents, candidate.signed_cents), (5000, 5000))
        self.assertEqual(candidate.direction, smc.DIRECTION_INCREASE)
        self.assertTrue(candidate.compatible, self.text(candidate))
        # A refund never reopens the charge it offsets: the charge is visible, and
        # it is not a second posting of anything.
        self.assertFalse(self.of_kind(candidates, smc.KIND_EXPENSE_CHARGE).compatible)

    def test_a_refund_touching_issued_billing_stays_a_review_blocker(self):
        Business.objects.create(name="Synthetic IT")
        capture = self.expense(self.card, 10000)
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        allocate_purchases_to_draft(create_draft(self.customer), [purchase])
        refund = self.refund(capture, self.card, 5000)
        self.assertTrue(refund.billing_review_required)

        candidates = smc.find_existing_candidates(self.movement(self.card, -5000, on=CAPTURE_DATE).pk)
        refund_candidate = self.of_kind(candidates, smc.KIND_VENDOR_REFUND)
        self.assertFalse(refund_candidate.compatible)
        self.assertIn("touches already-issued client billing", self.text(refund_candidate))
        charge_candidate = self.of_kind(candidates, smc.KIND_EXPENSE_CHARGE)
        self.assertIn("confirm that review before treating", self.text(charge_candidate))


# ---------------------------------------------------------------------------
# Which sources are read at all
# ---------------------------------------------------------------------------

class RelevanceCandidateTests(CandidateTestBase):
    def test_an_unrelated_older_record_on_the_same_account_is_not_a_candidate(self):
        # Different amount and different recorded date: not this movement's event.
        unrelated = self.receipt(self.bank, 120000, request_id="req-old",
                                 received_on=date(2025, 5, 6))
        matched = self.receipt(self.bank, 250000, request_id="req-matched",
                               received_on=date(2026, 10, 30), bank_posted_on=STATEMENT_DATE)

        candidates = smc.find_existing_candidates(self.movement(self.bank, 250000).pk)
        self.assertEqual([c.source_id for c in candidates], [matched.pk])
        self.assertNotIn(unrelated.pk, [c.source_id for c in candidates])

        # The older receipt is not hidden anywhere: read against its own recorded date
        # and amount it is the candidate, and the newer one is not returned for it.
        candidates = smc.find_existing_candidates(
            self.movement(self.bank, 120000, on=date(2025, 5, 6)).pk)
        self.assertEqual([c.source_id for c in candidates], [unrelated.pk])
        self.assertTrue(candidates[0].compatible, self.text(candidates[0]))

    def test_a_record_on_the_statement_date_is_read_even_when_its_amount_differs(self):
        charge = self.expense(self.card, 10000, on=STATEMENT_DATE)
        self.expense(self.card, 10000, on=date(2026, 1, 9))

        # The charge captured on the statement date is a plausible reading of this row
        # and stays visible as the gross conflict it is; the older equal-amount charge
        # matches neither the cents nor the day, so it is not returned.
        candidates = smc.find_existing_candidates(self.movement(self.card, 9000).pk)
        self.assertEqual([c.source_id for c in candidates], [charge.pk])
        self.assertFalse(candidates[0].compatible)
        self.assertIn("Gross amount disagrees", candidates[0].conflicts[0])

    def test_a_corrected_charge_is_relevant_from_its_current_recorded_date_too(self):
        capture = self.expense(self.personal_card, 10000)
        self.correct(capture, funding=self.card, business_cents=6000, personal_cents=4000)

        # The movement's cents match neither the original capture nor the corrected
        # total, but the correction takes effect on the statement date and names this
        # account, so the charge is still read here, as a gross conflict.
        candidate = self.only(smc.find_existing_candidates(self.movement(self.card, 9000).pk))
        self.assertEqual(candidate.source_id, capture.pk)
        self.assertEqual(candidate.gross_cents, 10000)
        self.assertFalse(candidate.compatible)
        self.assertIn("Gross amount disagrees", candidate.conflicts[0])

        # The same charge on a day nothing about it records is not returned at all.
        self.assertEqual(
            smc.find_existing_candidates(
                self.movement(self.card, 9000, on=date(2026, 11, 20)).pk),
            [])


# ---------------------------------------------------------------------------
# Read-only guarantee
# ---------------------------------------------------------------------------

class ReadOnlyCandidateTests(CandidateTestBase):
    WATCHED_MODELS = [
        ClientPayment, ExpenseCapture, ExpenseReview, ExpenseCorrection, ExpenseRefund,
        HistoricalBackfillBatch, HistoricalBatchItem, JournalEntry, JournalLine,
        PostingRecord, EvidenceLink, StatementImport, StatementImportRow, StatementMovement,
        StatementMovementSource, StatementReconciliation, PeriodImpact,
    ]

    def _snapshot(self):
        return {
            model.__name__: model.objects.count() for model in self.WATCHED_MODELS
        } | {
            "postings": list(PostingRecord.objects.order_by("event_key", "revision")
                             .values("event_key", "revision", "status", "fact_snapshot",
                                     "evidence_refs", "entry_id")),
            "journal_lines": list(JournalLine.objects.values("account__code", "direction",
                                                             "amount_cents", "entry_id")),
        }

    def _build_book(self):
        posted = self.receipt(self.bank, 250000, request_id="req-posted")
        self.receipt(self.bank, 40000, request_id="req-pending",
                     status=CLIENT_PAYMENT_PENDING, received_on=None, post=False)
        self.receipt(self.bank, 250000, request_id="req-twin", received_on=date(2026, 3, 2))
        charge = self.expense(self.card, 10000)
        self.refund(charge, self.card, 4000)
        capture_expense(new_capture_token(), CAPTURE_DATE, 3000, vendor="Synthetic supplier",
                        business_purpose="Customer equipment", funding_account=self.card)
        cv.record_opening_position(
            account=self.bank, closing_balance_cents=100000, economic_date=ANCHOR,
            source_ref={"kind": "statement", "ref": "synthetic-anchor"}, reviewer="owner")
        historical = self.receipt(self.bank, 20000, request_id="req-historical",
                                  received_on=HISTORICAL_DATE, post=False)
        self.backfill(self.bank, historical)
        movements = [
            self.movement(self.bank, 250000), self.movement(self.bank, 40000),
            self.movement(self.bank, 20000, on=HISTORICAL_DATE),
            self.movement(self.card, -4000), self.movement(self.card, 3000),
        ]
        return movements, posted

    def test_the_candidate_read_writes_posts_and_links_nothing(self):
        movements, _posted = self._build_book()
        before = self._snapshot()

        results = {movement.pk: smc.find_existing_candidates(movement.pk)
                   for movement in movements}

        self.assertEqual(self._snapshot(), before)
        self.assertEqual(EvidenceLink.objects.count(), 0)
        # Candidates are typed, immutable review facts: nothing was staged for a
        # confirmation, and no reading exists to be confirmed.
        candidate = results[movements[0].pk][0]
        self.assertIsInstance(candidate, smc.MatchCandidate)
        with self.assertRaises(FrozenInstanceError):
            candidate.compatible = False
        with self.assertRaises(AttributeError):
            candidate.conflicts.append("appended by a caller")
        # The ambiguity of the equal receipts is reported, never resolved.
        twins = [c for c in results[movements[0].pk] if c.compatible]
        self.assertEqual(len(twins), 2)
        self.assertTrue(all(c.ambiguous for c in twins))
        # Every other movement got its own account-scoped answer.
        self.assertTrue(all(c.account_id in (None, self.bank.pk)
                            for c in results[movements[1].pk]))
        self.assertTrue(all(c.account_id == self.card.pk
                            for c in results[movements[3].pk]))
        self.assertTrue(any(c.kind == smc.KIND_HISTORICAL_RECEIPT
                            for c in results[movements[2].pk]))
        self.assertTrue(any(c.kind == smc.KIND_VENDOR_REFUND and c.compatible
                            for c in results[movements[3].pk]))
        self.assertTrue(all(not c.compatible for c in results[movements[4].pk]))
