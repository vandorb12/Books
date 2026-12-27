"""M6-003 (evidence-only slice): the existing-event confirmation, tested through
the real services.

Covered: confirming a movement as a posted receipt attaches every accepted
statement occurrence of that movement as ``csv_row`` evidence on the exact reviewed
posting revision, and creates no journal line, posting record, receipt, expense,
refund or period row; a corrected charge is claimed at its current revision with
the original history preserved; a vendor refund is claimed as its own event without
reopening the charge it offsets; and one event recorded through a historical
backfill source and the live receipt it corroborates is claimed once, whichever of
its two identities the owner names; an exact replay returns the recorded claim and
links nothing a second time, while a changed payload under the same request id is
refused; one event revision cannot be claimed by two distinct register movements,
and statement evidence already attached to another movement's row is a review
conflict rather than a reusable claim; a preview that moved — a new agreeing
candidate or a newly accepted source occurrence — is refused as stale; a failed
evidence link rolls the claim back; an incompatible or unlisted source is refused;
a date difference is reported in the preview and bound into the digest, confirmed
with the owner's own words;
and the claim model's own guards (one claim per movement, one per (event_key,
side), one per (request_id, side), existing resolutions claim the whole movement).

Nothing here implements transfer pairing, period-lock checks or candidate windows.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import date
from unittest import mock

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase

from core import historical_batch as hb
from core import ledger, ledger_cutover as cv, ledger_mapping as lm, statement_imports
from core import statement_match as sm
from core.expense_corrections import confirm_expense_correction, prepare_expense_correction
from core.expense_refunds import confirm_expense_refund, prepare_expense_refund
from core.expense_review import confirm_expense_review, prepare_expense_review
from core.expenses import capture_expense, new_capture_token
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    CLIENT_PAYMENT_PENDING,
    CLIENT_PAYMENT_RECEIVED,
    CURRENCY_USD,
    MOVEMENT_SOURCE_ORIGINAL,
    MOVEMENT_SOURCE_OWNER_DUPLICATE,
    MOVEMENT_RESOLUTION_EXISTING,
    MOVEMENT_RESOLUTION_TRANSFER,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_PERSONAL,
    RESOLUTION_SIDE_IN,
    RESOLUTION_SIDE_OUT,
    RESOLUTION_SIDE_SINGLE,
    Client,
    ClientPayment,
    EvidenceLink,
    ExpenseCapture,
    ExpenseCorrection,
    ExpenseRefund,
    FinancialAccount,
    HistoricalBatchItem,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    PeriodImpact,
    PostingRecord,
    StatementImport,
    StatementImportProfile,
    StatementImportRow,
    StatementMovement,
    StatementMovementResolution,
    StatementMovementSource,
    StatementReconciliation,
)
from core.posting import link_evidence, post_event

MAPPING = {
    "date": "date", "description": "description", "amount": "amount",
    "date_format": "%Y-%m-%d", "delimiter": ",",
    "polarity": "positive_is_increase",
}
STATEMENT_DATE = date(2026, 11, 2)
RECEIVED_DATE = date(2026, 10, 30)
CAPTURE_DATE = date(2026, 10, 12)
REFUND_DATE = date(2026, 10, 14)
ANCHOR = date(2026, 8, 31)
HISTORICAL_DATE = date(2026, 2, 15)


def _stage_row(account, amount_cents, statement_date, description="Synthetic row"):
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
        description=description, currency=CURRENCY_USD, errors=[])


class MatchTestBase(TestCase):
    """One synthetic book: a cash account, a business card, a personal card, the chart."""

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
    def movement(self, account, amount_cents, *, on=STATEMENT_DATE,
                 description="Synthetic row"):
        row = _stage_row(account, amount_cents, on, description)
        movement = StatementMovement.objects.create(
            account=account, original_row=row, statement_date=on,
            amount_cents=amount_cents, currency=CURRENCY_USD,
            description=description, actor="owner")
        StatementMovementSource.objects.create(
            movement=movement, source_row=row, kind=MOVEMENT_SOURCE_ORIGINAL,
            actor="owner", reason="synthetic original occurrence")
        return movement

    def occurrence(self, movement, *, kind=MOVEMENT_SOURCE_OWNER_DUPLICATE,
                   amount_cents=None, on=STATEMENT_DATE, reason="duplicate occurrence"):
        row = _stage_row(movement.account,
                         amount_cents if amount_cents is not None else movement.amount_cents,
                         on, "Synthetic duplicate row")
        StatementMovementSource.objects.create(
            movement=movement, source_row=row, kind=kind, actor="owner", reason=reason)
        return row

    def receipt(self, account, amount_cents, *, received_on=STATEMENT_DATE,
                bank_posted_on=None, status=CLIENT_PAYMENT_RECEIVED, post=True):
        payment = ClientPayment.objects.create(
            client=self.customer, request_id=f"req-{uuid.uuid4().hex[:12]}",
            amount_cents=amount_cents, status=status, received_on=received_on,
            bank_posted_on=bank_posted_on, needs_review=False,
            destination_account=account, recorded_by="owner", reference="synthetic-deposit")
        if post and status == CLIENT_PAYMENT_RECEIVED:
            lm.post_receipt(payment=payment, service_cents=amount_cents,
                            actor="owner", reason="synthetic reviewed receipt")
        return payment

    def charge(self, account, amount_cents, *, on=CAPTURE_DATE, personal_cents=0):
        capture, _created = capture_expense(
            new_capture_token(), on, amount_cents, vendor="Synthetic supplier",
            business_purpose="Customer equipment", funding_account=account)
        facts = {
            "classification": "mixed" if personal_cents else "business",
            "funding_account_id": account.pk, "expense_ledger_id": self.category.pk,
            "business_cents": amount_cents - personal_cents, "personal_cents": personal_cents,
        }
        plan = prepare_expense_review(capture.pk, **facts)
        confirm_expense_review(capture.pk, **facts, actor="synthetic owner",
                               expected_digest=plan.digest)
        return capture

    def correct(self, capture, *, funding, business_cents, personal_cents,
                on=STATEMENT_DATE):
        facts = {
            "classification": "mixed", "funding_account_id": funding.pk,
            "expense_ledger_id": self.category.pk if business_cents else None,
            "business_cents": business_cents, "personal_cents": personal_cents,
            "effective_date": on, "reason": "The funding account was recorded wrong",
        }
        request_id = uuid.uuid4()
        plan = prepare_expense_correction(capture.pk, request_id=request_id, **facts)
        return confirm_expense_correction(capture.pk, request_id=request_id,
                                         actor="synthetic owner", expected_digest=plan.digest,
                                         **facts)

    def refund(self, capture, account, amount_cents, *, on=REFUND_DATE):
        facts = {
            "request_id": uuid.uuid4(), "destination_account_id": account.pk,
            "received_on": on, "amount_cents": amount_cents,
            "business_cents": amount_cents, "personal_cents": 0,
            "reason": "Vendor credited the returned item",
        }
        plan = prepare_expense_refund(capture.pk, **facts)
        return confirm_expense_refund(capture.pk, **facts, actor="synthetic owner",
                                      expected_digest=plan.digest)

    def backfill(self, account, payment):
        selections = [{
            "payment_id": payment.pk,
            "components": {"service_cents": payment.amount_cents, "reimbursement_cents": 0,
                           "credit_cents": 0, "advance_cents": 0},
        }]
        plan = hb.preview_historical_batch(account=account, selections=selections,
                                           reviewer="owner")
        assert plan.ok, (plan.missing_facts, plan.blocked)
        hb.confirm_historical_batch(account=account, selections=selections,
                                    reviewer="owner", reason="synthetic backfill batch",
                                    expected_signature=plan.signature)
        return HistoricalBatchItem.objects.get(payment=payment)

    def prepare(self, movement, candidate, *, source_kind=None):
        return sm.prepare_existing_match(
            movement.pk, MOVEMENT_RESOLUTION_EXISTING, candidate.source_id,
            source_kind=source_kind)

    def confirm(self, movement, candidate, *, reason="This statement row is the receipt "
                "I recorded.", request_id=None, digest=None, preview=None):
        preview = preview or self.prepare(movement, candidate)
        return sm.confirm_existing_match(
            movement.pk, MOVEMENT_RESOLUTION_EXISTING, candidate.source_id,
            request_id=request_id or uuid.uuid4(), actor="owner", reason=reason,
            expected_digest=digest or preview.digest)

    def candidate_for(self, movement, source_id, *, source_kind=None):
        from core.statement_match_candidates import find_existing_candidates
        found = [c for c in find_existing_candidates(movement.pk)
                 if c.source_id == source_id
                 and (source_kind is None or c.kind == source_kind)]
        assert len(found) == 1, [c.source_label for c in found]
        return found[0]

    @staticmethod
    def ledger_counts():
        """Every record an evidence-only confirmation must leave untouched."""
        return {
            "entries": JournalEntry.objects.count(),
            "lines": JournalLine.objects.count(),
            "postings": PostingRecord.objects.count(),
            "payments": ClientPayment.objects.count(),
            "period": PeriodImpact.objects.count(),
            "reconciliations": StatementReconciliation.objects.count(),
            "captures": ExpenseCapture.objects.count(),
            "corrections": ExpenseCorrection.objects.count(),
            "refunds": ExpenseRefund.objects.count(),
            "movements": StatementMovement.objects.count(),
            "sources": StatementMovementSource.objects.count(),
        }


# ---------------------------------------------------------------------------
# Confirming a posted receipt
# ---------------------------------------------------------------------------

class ConfirmExistingReceiptTests(MatchTestBase):
    def test_confirmation_links_statement_rows_and_creates_no_ledger_row(self):
        payment = self.receipt(self.bank, 250000, bank_posted_on=STATEMENT_DATE)
        movement = self.movement(self.bank, 250000)
        candidate = self.candidate_for(movement, payment.pk)
        before = self.ledger_counts()
        csv_before = EvidenceLink.objects.filter(kind="csv_row").count()

        preview = self.prepare(movement, candidate)
        self.assertEqual(preview.kind, MOVEMENT_RESOLUTION_EXISTING)
        self.assertEqual(preview.side, RESOLUTION_SIDE_SINGLE)
        self.assertEqual(preview.event_key, f"evt-receipt-{payment.pk}")
        self.assertEqual(preview.revision, 1)
        self.assertEqual(preview.posting_status, "posted")
        self.assertEqual([item["row"] for item in preview.source_rows],
                         [movement.original_row_id])
        self.assertEqual(preview.claims["foreign_rows"], [])
        self.assertEqual(preview.alternatives,
                         ({"kind": "client_payment", "source_id": payment.pk,
                           "event_key": f"evt-receipt-{payment.pk}", "compatible": True},))

        result = self.confirm(movement, candidate, preview=preview)
        self.assertFalse(result.replayed)
        self.assertEqual(result.event_key, preview.event_key)
        self.assertEqual(result.revision, 1)
        self.assertEqual(result.attached_rows, (movement.original_row_id,))

        # The accounting invariant: evidence only. Nothing else gained a row.
        self.assertEqual(self.ledger_counts(), before)
        self.assertEqual(EvidenceLink.objects.filter(kind="csv_row").count(), csv_before + 1)
        link = EvidenceLink.objects.get(posting_record_id=result.posting_record_id,
                                        kind="csv_row")
        self.assertEqual(link.ref, str(movement.original_row_id))
        self.assertEqual(link.data, {"kind": "csv_row", "ref": str(movement.original_row_id)})

        resolution = StatementMovementResolution.objects.get(pk=result.resolution_id)
        self.assertEqual(resolution.movement_id, movement.pk)
        self.assertEqual(resolution.posting_id, result.posting_record_id)
        self.assertEqual((resolution.kind, resolution.side),
                         (MOVEMENT_RESOLUTION_EXISTING, RESOLUTION_SIDE_SINGLE))
        self.assertEqual((resolution.event_key, resolution.revision),
                         (preview.event_key, 1))
        self.assertEqual(resolution.preview_digest, preview.digest)
        self.assertEqual(resolution.request_digest, result.request_digest)
        self.assertEqual(len(resolution.facts_digest), 64)
        # The facts digest is the canonical signed facts claimed, not a copy of the
        # preview digest: the same event reviewed against a different movement's
        # cents or date is a different claim.
        self.assertNotEqual(resolution.facts_digest, resolution.preview_digest)
        self.assertIn(f"{resolution.event_key} rev{resolution.revision}", str(resolution))

        # The original rows are read, never mutated.
        movement.refresh_from_db()
        payment.refresh_from_db()
        posting = PostingRecord.objects.get(pk=result.posting_record_id)
        self.assertEqual((movement.statement_date, movement.amount_cents),
                         (STATEMENT_DATE, 250000))
        self.assertEqual(payment.status, CLIENT_PAYMENT_RECEIVED)
        self.assertIn({"kind": "csv_row", "ref": str(movement.original_row_id)},
                      posting.evidence_refs)
        self.assertIn({"kind": "m3_receipt", "ref": str(payment.pk)}, posting.evidence_refs)

    def test_every_accepted_occurrence_of_the_movement_is_attached(self):
        payment = self.receipt(self.bank, 120000, bank_posted_on=STATEMENT_DATE)
        movement = self.movement(self.bank, 120000)
        extra = self.occurrence(movement, kind=MOVEMENT_SOURCE_OWNER_DUPLICATE,
                                reason="the same row appeared in a second export")
        candidate = self.candidate_for(movement, payment.pk)
        ledger_before = self.ledger_counts()

        preview = self.prepare(movement, candidate)
        self.assertEqual(sorted(item["row"] for item in preview.source_rows),
                         sorted([movement.original_row_id, extra.pk]))
        result = self.confirm(movement, candidate, preview=preview)
        self.assertEqual(sorted(result.attached_rows),
                         sorted([movement.original_row_id, extra.pk]))
        refs = {link.ref for link in EvidenceLink.objects.filter(
            posting_record_id=result.posting_record_id, kind="csv_row")}
        self.assertEqual(refs, {str(movement.original_row_id), str(extra.pk)})
        # Two accepted occurrences of one movement corroborate one event: still one
        # claim, and no ledger row anywhere.
        self.assertEqual(StatementMovementResolution.objects.count(), 1)
        self.assertEqual(self.ledger_counts(), ledger_before)

    def test_a_deliberate_choice_among_agreeing_candidates_is_preserved(self):
        first = self.receipt(self.bank, 90000, bank_posted_on=STATEMENT_DATE)
        second = self.receipt(self.bank, 90000, bank_posted_on=STATEMENT_DATE)
        movement_a = self.movement(self.bank, 90000, description="first row")
        movement_b = self.movement(self.bank, 90000, description="second row")

        candidate_a = self.candidate_for(movement_a, first.pk)
        candidate_b = self.candidate_for(movement_b, second.pk)
        self.assertTrue(candidate_a.ambiguous and candidate_b.ambiguous)

        preview_a = self.prepare(movement_a, candidate_a)
        self.assertEqual(len(preview_a.alternatives), 2)
        result_a = self.confirm(movement_a, candidate_a, preview=preview_a,
                                reason="Two receipts agree; this row is the one from "
                                       "the client's own confirmation.")
        self.assertEqual(result_a.event_key, f"evt-receipt-{first.pk}")

        # The other candidate is still selectable for the other movement: nothing
        # auto-paired it, and nothing reuses the claimed event.
        result_b = self.confirm(movement_b, candidate_b,
                                reason="Two receipts agree; this row is the later deposit.")
        self.assertEqual(result_b.event_key, f"evt-receipt-{second.pk}")
        self.assertEqual(StatementMovementResolution.objects.count(), 2)

    def test_a_date_difference_is_reviewed_in_the_preview_not_required_in_the_reason(self):
        payment = self.receipt(self.bank, 45000, received_on=RECEIVED_DATE,
                               bank_posted_on=STATEMENT_DATE)
        movement = self.movement(self.bank, 45000)
        candidate = self.candidate_for(movement, payment.pk)
        preview = self.prepare(movement, candidate)
        self.assertEqual(preview.date_review, ({"fact": "economic",
                                                "recorded": RECEIVED_DATE.isoformat(),
                                                "statement_date": STATEMENT_DATE.isoformat()},))
        self.assertIn("no tolerance is assumed", " ".join(preview.notes))

        # The date difference is reviewed in the preview and bound into the digest;
        # the reason is the owner's own words, with no required date wording.
        result = self.confirm(movement, candidate, preview=preview,
                              reason="This is the client payment.")
        self.assertEqual(result.preview_digest, preview.digest)
        self.assertEqual(StatementMovementResolution.objects.get(
            pk=result.resolution_id).reason, "This is the client payment.")
        self.assertEqual(EvidenceLink.objects.filter(
            posting_record_id=result.posting_record_id, kind="csv_row").count(), 1)

        # A moved date still moves the digest: the review stays bound to the
        # confirmation even though the reason no longer has to name it.
        later = self.receipt(self.bank, 45000, received_on=date(2026, 10, 31),
                             bank_posted_on=STATEMENT_DATE)
        movement_b = self.movement(self.bank, 45000, description="row b")
        candidate_b = self.candidate_for(movement_b, later.pk)
        preview_b = self.prepare(movement_b, candidate_b)
        self.assertEqual(preview_b.date_review[0]["recorded"], date(2026, 10, 31).isoformat())
        with self.assertRaises(sm.StatementMatchStalePreview):
            self.confirm(movement_b, candidate_b, preview=preview,
                         reason="This is the client payment.")
        self.assertEqual(StatementMovementResolution.objects.count(), 1)


# ---------------------------------------------------------------------------
# Replays, staleness, and competing claims
# ---------------------------------------------------------------------------

class ReplayAndClaimTests(MatchTestBase):
    def test_exact_replay_returns_the_recorded_claim_and_links_nothing_again(self):
        payment = self.receipt(self.bank, 250000, bank_posted_on=STATEMENT_DATE)
        movement = self.movement(self.bank, 250000)
        candidate = self.candidate_for(movement, payment.pk)
        request_id = uuid.uuid4()
        csv_before = EvidenceLink.objects.filter(kind="csv_row").count()
        ledger_before = self.ledger_counts()

        # One reviewed preview, three submissions of the same request: the retry is
        # answered from the recorded claim, never by re-deciding the movement.
        preview = self.prepare(movement, candidate)
        first = self.confirm(movement, candidate, request_id=request_id, preview=preview)
        replay = self.confirm(movement, candidate, request_id=request_id, preview=preview)
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.resolution_id, first.resolution_id)
        self.assertEqual(replay.request_digest, first.request_digest)
        self.assertEqual(replay.facts_digest, first.facts_digest)
        self.assertEqual(replay.evidence_refs, first.evidence_refs)
        self.assertEqual(replay.attached_rows, ())
        self.assertEqual(StatementMovementResolution.objects.count(), 1)
        self.assertEqual(EvidenceLink.objects.filter(kind="csv_row").count(), csv_before + 1)
        self.assertEqual(self.ledger_counts(), ledger_before)

        # A third attempt, with the same request and the same payload, is still one claim.
        again = self.confirm(movement, candidate, request_id=request_id, preview=preview)
        self.assertTrue(again.replayed)
        self.assertEqual(StatementMovementResolution.objects.count(), 1)

        # And the resolved movement is not silently re-previewable for a fresh request.
        with self.assertRaises(sm.StatementMatchClaimConflict):
            self.prepare(movement, candidate)

    def test_a_changed_payload_under_the_same_request_id_is_refused(self):
        payment = self.receipt(self.bank, 250000, bank_posted_on=STATEMENT_DATE)
        movement = self.movement(self.bank, 250000)
        candidate = self.candidate_for(movement, payment.pk)
        request_id = uuid.uuid4()
        preview = self.prepare(movement, candidate)
        first = self.confirm(movement, candidate, request_id=request_id, preview=preview,
                             reason="Confirmed against the client's notice.")
        with self.assertRaises(sm.StatementMatchReplayConflict) as refused:
            self.confirm(movement, candidate, request_id=request_id, preview=preview,
                         reason="Actually I meant the other receipt.")
        self.assertIn("already confirmed something else", str(refused.exception))
        self.assertEqual(StatementMovementResolution.objects.count(), 1)
        self.assertEqual(StatementMovementResolution.objects.get(
            pk=first.resolution_id).reason, "Confirmed against the client's notice.")
        self.assertEqual(EvidenceLink.objects.filter(kind="csv_row").count(), 1)

    def test_a_transfer_request_id_is_never_reused_for_an_existing_match(self):
        # A paired transfer claims sides 'out'/'in' under its request id; an
        # existing match claims 'single'. Uniqueness is per (request_id, side), so
        # only the confirmation's own read can tell the kinds apart: the transfer's
        # request id must never silently gain a match claim.
        payment = self.receipt(self.bank, 45000, bank_posted_on=STATEMENT_DATE)
        movement = self.movement(self.bank, 45000)
        candidate = self.candidate_for(movement, payment.pk)
        preview = self.prepare(movement, candidate)

        request_id = uuid.uuid4()
        settlement = post_event(
            event_key="evt-synthetic-transfer", revision=1, currency=CURRENCY_USD,
            economic_date=STATEMENT_DATE, actor="owner",
            reason="synthetic paired transfer", lines=[], no_business_posting=True)
        posted = PostingRecord.objects.get(pk=settlement.posting_record_id)
        out = self.movement(self.bank, -45000, description="transfer out row")
        inn = self.movement(self.card, 45000, description="transfer in row")
        for side_movement, side in ((out, RESOLUTION_SIDE_OUT), (inn, RESOLUTION_SIDE_IN)):
            StatementMovementResolution.objects.create(
                movement=side_movement, kind=MOVEMENT_RESOLUTION_TRANSFER, side=side,
                event_key="evt-synthetic-transfer", revision=1, posting=posted,
                request_id=request_id, actor="owner", reason="synthetic pairing",
                preview_digest="1" * 64, request_digest="2" * 64, facts_digest="3" * 64)

        with self.assertRaises(sm.StatementMatchReplayConflict) as refused:
            self.confirm(movement, candidate, preview=preview, request_id=request_id,
                         reason="This statement row is the receipt I recorded.")
        self.assertIn("one request id cannot mean both a match and a paired transfer",
                      str(refused.exception))
        self.assertIn("evt-synthetic-transfer", str(refused.exception))
        # Only the transfer's two claims exist: nothing was written for the match.
        self.assertEqual(StatementMovementResolution.objects.count(), 2)
        self.assertEqual(EvidenceLink.objects.filter(kind="csv_row").count(), 0)

        # The same movement confirms cleanly under its own fresh request id.
        result = self.confirm(movement, candidate, preview=preview)
        self.assertEqual(StatementMovementResolution.objects.count(), 3)
        self.assertEqual(result.attached_rows, (movement.original_row_id,))

    def test_one_event_revision_cannot_be_claimed_by_two_movements(self):
        payment = self.receipt(self.bank, 70000, bank_posted_on=STATEMENT_DATE)
        movement_a = self.movement(self.bank, 70000, description="row a")
        movement_b = self.movement(self.bank, 70000, description="row b")
        candidate = self.candidate_for(movement_a, payment.pk)
        self.confirm(movement_a, candidate, reason="Row a is this deposit.")

        other = self.candidate_for(movement_b, payment.pk)
        with self.assertRaises(sm.StatementMatchClaimConflict) as refused:
            self.prepare(movement_b, other)
        self.assertIn("two distinct movements cannot both claim one settlement side",
                      str(refused.exception))
        # The confirmation refuses too, on its own re-read: a digest is never what
        # makes a competing claim safe.
        with self.assertRaises(sm.StatementMatchClaimConflict) as also:
            sm.confirm_existing_match(
                movement_b.pk, MOVEMENT_RESOLUTION_EXISTING, other.source_id,
                request_id=uuid.uuid4(), actor="owner",
                reason="Row b is the same deposit.", expected_digest="0" * 64)
        self.assertIn("two distinct movements cannot both claim one settlement side",
                      str(also.exception))
        self.assertEqual(StatementMovementResolution.objects.count(), 1)

    def test_a_movement_already_resolved_is_refused_instead_of_rewritten(self):
        payment = self.receipt(self.bank, 30000, bank_posted_on=STATEMENT_DATE)
        movement = self.movement(self.bank, 30000)
        candidate = self.candidate_for(movement, payment.pk)
        preview = self.prepare(movement, candidate)
        first = self.confirm(movement, candidate, preview=preview,
                             reason="This row is the deposit.")
        # A fresh request re-deciding the same movement is refused, even with the
        # digest the owner originally reviewed: the recorded claim stands.
        with self.assertRaises(sm.StatementMatchClaimConflict) as refused:
            self.confirm(movement, candidate, preview=preview, request_id=uuid.uuid4(),
                         reason="Re-deciding the same row.")
        self.assertIn("already resolved as", str(refused.exception))
        self.assertEqual(str(StatementMovementResolution.objects.get(
            pk=first.resolution_id).request_id), first.request_id)

    def test_statement_evidence_of_another_movement_is_a_review_conflict(self):
        payment = self.receipt(self.bank, 55000, bank_posted_on=STATEMENT_DATE)
        movement_a = self.movement(self.bank, 55000, description="row a")
        movement_b = self.movement(self.bank, 55000, description="row b")
        # Old CSV evidence attached to movement b's row, through the accepted link
        # service, now sits on this event.
        link_evidence(f"evt-receipt-{payment.pk}", 1,
                      {"kind": "csv_row", "ref": str(movement_b.original_row_id)})
        candidate = self.candidate_for(movement_a, payment.pk)
        with self.assertRaises(sm.StatementMatchClaimConflict) as refused:
            self.prepare(movement_a, candidate)
        self.assertIn("belonging to another movement", str(refused.exception))
        self.assertIn(f"row {movement_b.original_row_id} of movement {movement_b.pk}",
                      str(refused.exception))
        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        # The foreign link is preserved as evidence: a conflict is reviewed, not erased.
        self.assertEqual(EvidenceLink.objects.filter(
            posting_record_id=PostingRecord.objects.get(
                event_key=f"evt-receipt-{payment.pk}").pk, kind="csv_row").count(), 1)

    def test_a_new_agreeing_candidate_makes_an_unconfirmed_preview_stale(self):
        first = self.receipt(self.bank, 80000, bank_posted_on=STATEMENT_DATE)
        movement = self.movement(self.bank, 80000)
        candidate = self.candidate_for(movement, first.pk)
        preview = self.prepare(movement, candidate)
        self.receipt(self.bank, 80000, bank_posted_on=STATEMENT_DATE)

        with self.assertRaises(sm.StatementMatchStalePreview) as refused:
            self.confirm(movement, candidate, preview=preview)
        self.assertIn("no longer previews as the match", str(refused.exception))
        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        self.assertEqual(EvidenceLink.objects.filter(kind="csv_row").count(), 0)

        fresh = self.prepare(movement, candidate)
        self.assertNotEqual(fresh.digest, preview.digest)
        self.assertEqual(len(fresh.alternatives), 2)
        result = self.confirm(movement, candidate, preview=fresh,
                              reason="Two agree; this row is the one I reviewed.")
        self.assertEqual(result.preview_digest, fresh.digest)

    def test_a_newly_accepted_source_occurrence_makes_the_preview_stale(self):
        payment = self.receipt(self.bank, 61000, bank_posted_on=STATEMENT_DATE)
        movement = self.movement(self.bank, 61000)
        candidate = self.candidate_for(movement, payment.pk)
        preview = self.prepare(movement, candidate)
        extra = self.occurrence(movement, reason="the same row in a second export")

        with self.assertRaises(sm.StatementMatchStalePreview):
            self.confirm(movement, candidate, preview=preview)
        fresh = self.prepare(movement, candidate)
        self.assertNotEqual(fresh.digest, preview.digest)
        result = self.confirm(movement, candidate, preview=fresh)
        self.assertEqual(sorted(result.attached_rows),
                         sorted([movement.original_row_id, extra.pk]))

    def test_a_source_row_of_another_register_is_never_attached(self):
        payment = self.receipt(self.bank, 42000, bank_posted_on=STATEMENT_DATE)
        movement = self.movement(self.bank, 42000)
        candidate = self.candidate_for(movement, payment.pk)
        preview = self.prepare(movement, candidate)
        # A row of another account's register cannot be this movement's source:
        # the claim stays bound to the occurrences reviewed for this movement.
        foreign_row = _stage_row(self.card, 42000, STATEMENT_DATE, "card register row")
        StatementMovement.objects.create(
            account=self.card, original_row=foreign_row, statement_date=STATEMENT_DATE,
            amount_cents=42000, currency=CURRENCY_USD, description="card register row",
            actor="owner")
        self.assertEqual([item["row"] for item in preview.source_rows],
                         [movement.original_row_id])
        result = self.confirm(movement, candidate, preview=preview)
        self.assertEqual(result.attached_rows, (movement.original_row_id,))
        self.assertEqual(EvidenceLink.objects.filter(kind="csv_row").count(), 1)


# ---------------------------------------------------------------------------
# Atomicity and refusals
# ---------------------------------------------------------------------------

class AtomicityAndRefusalTests(MatchTestBase):
    def test_a_failed_evidence_link_rolls_the_claim_back(self):
        payment = self.receipt(self.bank, 250000, bank_posted_on=STATEMENT_DATE)
        movement = self.movement(self.bank, 250000)
        candidate = self.candidate_for(movement, payment.pk)
        preview = self.prepare(movement, candidate)
        posting = PostingRecord.objects.get(event_key=f"evt-receipt-{payment.pk}")
        ledger_before = self.ledger_counts()

        def refuse(event_key, revision, source_ref, using="default"):
            raise OperationalFailure("protected document storage refused the link")

        with mock.patch("core.posting.link_evidence", side_effect=refuse):
            with self.assertRaises(OperationalFailure):
                sm.confirm_existing_match(
                    movement.pk, MOVEMENT_RESOLUTION_EXISTING, candidate.source_id,
                    request_id=uuid.uuid4(), actor="owner", reason="Confirmed match.",
                    expected_digest=preview.digest)

        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        self.assertEqual(EvidenceLink.objects.filter(kind="csv_row").count(), 0)
        self.assertEqual(self.ledger_counts(), ledger_before)
        posting.refresh_from_db()
        self.assertNotIn({"kind": "csv_row", "ref": str(movement.original_row_id)},
                         posting.evidence_refs)
        self.assertEqual(EvidenceLink.objects.filter(
            posting_record_id=posting.pk, kind="csv_row").count(), 0)

    def test_an_incompatible_source_is_refused(self):
        pending = self.receipt(self.bank, 200000, status=CLIENT_PAYMENT_PENDING)
        movement = self.movement(self.bank, 200000)
        candidate = self.candidate_for(movement, pending.pk)
        self.assertFalse(candidate.compatible)
        with self.assertRaises(sm.StatementMatchIncompatible) as refused:
            self.prepare(movement, candidate)
        self.assertIn("not a selectable match", str(refused.exception))
        self.assertIn("pending", str(refused.exception))
        with self.assertRaises(sm.StatementMatchIncompatible) as also:
            sm.confirm_existing_match(
                movement.pk, MOVEMENT_RESOLUTION_EXISTING, pending.pk,
                request_id=uuid.uuid4(), actor="owner", reason="Match it anyway.",
                expected_digest="0" * 64)
        self.assertIn("not a selectable match", str(also.exception))
        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        self.assertEqual(EvidenceLink.objects.filter(kind="csv_row").count(), 0)

    def test_a_gross_disagreement_is_refused_not_adjusted(self):
        # The deposit is relevant to this row by its recorded bank-posted date, but
        # the amounts disagree. The candidate service reports that as a conflict;
        # nothing here adjusts an amount to make a match appear.
        payment = self.receipt(self.bank, 120000, bank_posted_on=STATEMENT_DATE)
        movement = self.movement(self.bank, 120001)
        candidate = self.candidate_for(movement, payment.pk)
        self.assertFalse(candidate.compatible)
        self.assertIn("Gross amount disagrees", candidate.conflicts[0])
        with self.assertRaises(sm.StatementMatchIncompatible) as refused:
            self.prepare(movement, candidate)
        self.assertIn("Gross amount disagrees", str(refused.exception))
        with self.assertRaises(sm.StatementMatchIncompatible) as also:
            sm.confirm_existing_match(
                movement.pk, MOVEMENT_RESOLUTION_EXISTING, payment.pk,
                request_id=uuid.uuid4(), actor="owner", reason="Close enough.",
                expected_digest="0" * 64)
        self.assertIn("Gross amount disagrees", str(also.exception))
        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        self.assertEqual(payment.amount_cents, 120000)
        movement.refresh_from_db()
        self.assertEqual(movement.amount_cents, 120001)

    def test_a_source_that_is_not_a_candidate_is_refused(self):
        payment = self.receipt(self.bank, 250000, bank_posted_on=STATEMENT_DATE)
        movement = self.movement(self.bank, 250000)
        with self.assertRaises(sm.StatementMatchRequestError) as refused:
            sm.prepare_existing_match(movement.pk, MOVEMENT_RESOLUTION_EXISTING, 999999)
        self.assertIn("no existing-event candidate with source id", str(refused.exception))
        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        self.assertEqual(payment.status, CLIENT_PAYMENT_RECEIVED)

    def test_a_transfer_kind_is_refused_until_the_transfer_command_exists(self):
        payment = self.receipt(self.bank, 250000, bank_posted_on=STATEMENT_DATE)
        movement = self.movement(self.bank, 250000)
        with self.assertRaises(sm.StatementMatchRequestError) as refused:
            sm.prepare_existing_match(movement.pk, "transfer", payment.pk)
        self.assertIn("paired transfer resolution is not written by this slice",
                      str(refused.exception))
        with self.assertRaises(sm.StatementMatchRequestError):
            sm.prepare_existing_match(movement.pk, "expense_charge", payment.pk)

    def test_request_validation_is_explicit(self):
        payment = self.receipt(self.bank, 250000, bank_posted_on=STATEMENT_DATE)
        movement = self.movement(self.bank, 250000)
        candidate = self.candidate_for(movement, payment.pk)
        preview = self.prepare(movement, candidate)
        base = dict(request_id=uuid.uuid4(), actor="owner", reason="Confirmed match.",
                    expected_digest=preview.digest)

        with self.assertRaises(sm.StatementMatchMovementMissing):
            sm.confirm_existing_match(999999, MOVEMENT_RESOLUTION_EXISTING,
                                      payment.pk, **base)
        with self.assertRaises(sm.StatementMatchRequestError) as refused:
            sm.confirm_existing_match(movement.pk, MOVEMENT_RESOLUTION_EXISTING,
                                      payment.pk, **{**base, "request_id": "not-a-uuid"})
        self.assertIn("request_id", str(refused.exception))
        with self.assertRaises(sm.StatementMatchRequestError):
            sm.confirm_existing_match(movement.pk, MOVEMENT_RESOLUTION_EXISTING,
                                      payment.pk, **{**base, "actor": "  "})
        with self.assertRaises(sm.StatementMatchRequestError):
            sm.confirm_existing_match(movement.pk, MOVEMENT_RESOLUTION_EXISTING,
                                      payment.pk, **{**base, "reason": ""})
        with self.assertRaises(sm.StatementMatchRequestError):
            sm.confirm_existing_match(movement.pk, MOVEMENT_RESOLUTION_EXISTING,
                                      payment.pk, **{**base, "expected_digest": "nope"})
        self.assertEqual(StatementMovementResolution.objects.count(), 0)

    def test_a_shared_source_id_names_its_kind_instead_of_guessing(self):
        payment = self.receipt(self.bank, 250000, bank_posted_on=STATEMENT_DATE)
        movement = self.movement(self.bank, 250000)
        # The same numeric id can exist in two source families; here the historical
        # family is not a candidate at all, so the bare id still resolves one way.
        preview = self.prepare(movement, self.candidate_for(movement, payment.pk))
        self.assertEqual(preview.source_kind, "client_payment")
        with self.assertRaises(sm.StatementMatchRequestError) as refused:
            sm.prepare_existing_match(movement.pk, MOVEMENT_RESOLUTION_EXISTING,
                                      payment.pk, source_kind="vendor_refund")
        self.assertIn("not one of the candidate kinds", str(refused.exception))


class OperationalFailure(Exception):
    """A stand-in for a storage or link failure inside the confirmation."""


# ---------------------------------------------------------------------------
# A corrected charge: the claim binds the current revision, history preserved
# ---------------------------------------------------------------------------

class CorrectedChargeTests(MatchTestBase):
    def test_a_corrected_charge_is_claimed_at_its_current_revision(self):
        capture = self.charge(self.personal_card, 100000)
        correction = self.correct(capture, funding=self.card, business_cents=90000,
                                  personal_cents=10000)
        movement = self.movement(self.card, 100000)
        candidate = self.candidate_for(movement, capture.pk, source_kind="expense_charge")
        self.assertTrue(candidate.compatible, candidate.conflicts + candidate.blockers)
        self.assertEqual(candidate.revision, max(candidate.revisions))
        self.assertEqual(candidate.gross_cents, 100000)
        self.assertEqual(candidate.event_key, capture.derived_event_key)

        preview = self.prepare(movement, candidate)
        before = self.ledger_counts()
        csv_before = EvidenceLink.objects.filter(kind="csv_row").count()
        # The claim binds the current recorded basis, and the earlier revisions of
        # the same event stay visible inside the reviewed lineage.
        self.assertEqual(preview.revision, candidate.revision)
        self.assertEqual(preview.revisions, candidate.revisions)
        self.assertGreater(len(preview.revisions), 1)
        self.assertEqual(preview.claims["linked_rows"], [])
        # The capture date is an economic date, not the statement date: the preview
        # reports the difference and the digest binds it.
        self.assertEqual(preview.date_review[0]["fact"], "economic")
        self.assertEqual(preview.date_review[0]["recorded"], CAPTURE_DATE.isoformat())

        reason = (f"The card row is this purchase; it was captured "
                  f"{CAPTURE_DATE.isoformat()} and the funding correction of "
                  f"{STATEMENT_DATE.isoformat()} is the current basis.")
        result = self.confirm(movement, candidate, preview=preview, reason=reason)
        self.assertEqual(result.revision, candidate.revision)
        self.assertEqual(self.ledger_counts(), before)
        self.assertEqual(EvidenceLink.objects.filter(kind="csv_row").count(), csv_before + 1)
        claimed = StatementMovementResolution.objects.get(pk=result.resolution_id)
        self.assertEqual(claimed.posting_id, PostingRecord.objects.get(
            event_key=capture.derived_event_key, revision=candidate.revision).pk)
        self.assertEqual(claimed.posting.status, "posted")
        # Every revision of the event is still recorded; a claim never rewrites one.
        self.assertEqual(PostingRecord.objects.filter(
            event_key=capture.derived_event_key).count(), len(candidate.revisions))
        self.assertEqual(EvidenceLink.objects.filter(
            posting_record_id=claimed.posting_id, kind="csv_row").count(), 1)
        capture.refresh_from_db()
        self.assertEqual(capture.amount_cents, 100000)
        self.assertEqual(StatementMovementResolution.objects.count(), 1)

    def test_a_forged_digest_never_claims_a_superseded_revision(self):
        capture = self.charge(self.card, 30000)
        self.correct(capture, funding=self.card, business_cents=20000, personal_cents=10000)
        movement = self.movement(self.card, 30000)
        candidate = self.candidate_for(movement, capture.pk, source_kind="expense_charge")
        preview = self.prepare(movement, candidate)
        self.assertLess(min(preview.revisions), preview.revision)

        # The confirmation re-derives the reviewed state itself: a digest that is not
        # the current preview's — whatever it was forged from — is refused, and the
        # superseded revision is never claimed.
        with self.assertRaises(sm.StatementMatchStalePreview) as refused:
            sm.confirm_existing_match(
                movement.pk, MOVEMENT_RESOLUTION_EXISTING, candidate.source_id,
                request_id=uuid.uuid4(), actor="owner", reason="Claim the first one.",
                expected_digest="0" * 64)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        self.assertEqual(EvidenceLink.objects.filter(kind="csv_row").count(), 0)
        self.assertEqual(PostingRecord.objects.filter(
            event_key=capture.derived_event_key).count(), len(preview.revisions))


# ---------------------------------------------------------------------------
# The claim model's own guards
# ---------------------------------------------------------------------------

class ResolutionModelGuardTests(MatchTestBase):
    def setUp(self):
        super().setUp()
        self.payment = self.receipt(self.bank, 250000, bank_posted_on=STATEMENT_DATE)
        self.movement_a = self.movement(self.bank, 250000, description="row a")
        self.movement_b = self.movement(self.bank, 250000, description="row b")
        self.posting = PostingRecord.objects.get(event_key=f"evt-receipt-{self.payment.pk}")
        self.request = uuid.uuid4()

    def claim(self, movement, *, request_id=None, event_key=None, revision=None,
              posting=None, side=RESOLUTION_SIDE_SINGLE,
              kind=MOVEMENT_RESOLUTION_EXISTING):
        return StatementMovementResolution(
            movement=movement, kind=kind, side=side,
            event_key=event_key or self.posting.event_key,
            revision=revision or self.posting.revision,
            posting=posting or self.posting, request_id=request_id or uuid.uuid4(),
            actor="owner", reason="synthetic claim",
            preview_digest="a" * 64, request_digest="b" * 64, facts_digest="c" * 64)

    def test_clean_refuses_a_claim_that_names_the_wrong_posting(self):
        wrong = self.claim(self.movement_a, event_key="evt-something-else", revision=7)
        with self.assertRaises(ValidationError) as refused:
            wrong.full_clean()
        self.assertIn("exact posting record", refused.exception.message_dict["posting"][0])

        with self.assertRaises(ValidationError) as refused:
            self.claim(self.movement_a, posting=PostingRecord.objects.create(
                event_key="evt-other-1", revision=1, status="posted",
                fact_snapshot={}, entry=None)).full_clean()
        self.assertIn("posting", refused.exception.message_dict)

    def test_clean_refuses_missing_actor_reason_or_digest(self):
        claim = self.claim(self.movement_a)
        claim.actor = " "
        claim.reason = ""
        claim.facts_digest = "not-a-digest"
        with self.assertRaises(ValidationError) as refused:
            claim.full_clean()
        self.assertEqual(set(refused.exception.message_dict),
                         {"actor", "reason", "facts_digest"})

    def test_one_movement_holds_one_claim(self):
        self.claim(self.movement_a, request_id=self.request).save()
        with transaction.atomic(), self.assertRaises(IntegrityError) as refused:
            self.claim(self.movement_a, request_id=uuid.uuid4(),
                       event_key="evt-another-1").save()
        self.assertIn("ledger_statement_movement_resolution.movement_id",
                      str(refused.exception))

    def test_one_settlement_side_holds_one_claim(self):
        self.claim(self.movement_a, request_id=self.request).save()
        with transaction.atomic(), self.assertRaises(IntegrityError) as refused:
            self.claim(self.movement_b, request_id=uuid.uuid4()).save()
        # SQLite names the columns, not the constraint: this is exactly the shape the
        # service classifies as a competing movement.
        text = str(refused.exception)
        self.assertIn("ledger_statement_movement_resolution.event_key", text)
        self.assertIn("ledger_statement_movement_resolution.side", text)
        self.assertTrue(sm._is_event_side_collision(refused.exception))
        self.assertFalse(sm._is_request_claim_collision(refused.exception))

    def test_one_request_holds_one_claim_per_side(self):
        self.claim(self.movement_a, request_id=self.request).save()
        other_event = self.receipt(self.bank, 250000, bank_posted_on=STATEMENT_DATE)
        other_posting = PostingRecord.objects.get(event_key=f"evt-receipt-{other_event.pk}")
        with transaction.atomic(), self.assertRaises(IntegrityError) as refused:
            self.claim(self.movement_b, request_id=self.request, posting=other_posting,
                       event_key=other_posting.event_key).save()
        text = str(refused.exception)
        self.assertIn("ledger_statement_movement_resolution.request_id", text)
        self.assertIn("ledger_statement_movement_resolution.side", text)
        self.assertTrue(sm._is_request_claim_collision(refused.exception))
        self.assertFalse(sm._is_event_side_collision(refused.exception))

    def test_an_existing_claim_claims_the_whole_movement(self):
        # 'existing' resolutions always claim the whole movement: a paired side is
        # reserved for the later transfer command and is refused by the database.
        with transaction.atomic(), self.assertRaises(IntegrityError) as refused:
            self.claim(self.movement_a, side=RESOLUTION_SIDE_OUT).save()
        self.assertIn("movement_resolution_existing_side_single", str(refused.exception))

        # The paired sides stay schema-ready for the transfer command: an existing
        # claim may use 'single', and the same movement may not be claimed twice.
        self.claim(self.movement_a, request_id=self.request).save()
        self.assertEqual(StatementMovementResolution.objects.count(), 1)


# ---------------------------------------------------------------------------
# A vendor refund, and a historical source corroborating a live receipt
# ---------------------------------------------------------------------------

class VendorRefundClaimTests(MatchTestBase):
    def test_a_card_refund_is_claimed_as_its_own_event_without_reopening_the_charge(self):
        capture = self.charge(self.card, 10000)
        refund = self.refund(capture, self.card, 5000)
        movement = self.movement(self.card, -5000, on=REFUND_DATE)
        candidate = self.candidate_for(movement, refund.pk, source_kind="vendor_refund")
        self.assertTrue(candidate.compatible, candidate.conflicts + candidate.blockers)

        preview = self.prepare(movement, candidate)
        self.assertEqual(preview.event_key, f"evt-expense-refund-{refund.request_id}")
        self.assertEqual(preview.revision, 1)
        self.assertEqual(preview.date_review, ())
        self.assertEqual(preview.claims["foreign_rows"], [])
        before = self.ledger_counts()
        charge_postings = PostingRecord.objects.filter(
            event_key=capture.derived_event_key).count()

        result = self.confirm(movement, candidate, preview=preview,
                              reason="This credit on the card statement is the vendor "
                                     "refund I recorded for the returned item.")
        self.assertEqual(result.event_key, f"evt-expense-refund-{refund.request_id}")
        # Evidence only: no new journal, posting, capture, refund or movement row,
        # and the charge the refund offsets is neither edited nor reposted.
        self.assertEqual(self.ledger_counts(), before)
        self.assertEqual(PostingRecord.objects.filter(
            event_key=capture.derived_event_key).count(), charge_postings)
        self.assertEqual(EvidenceLink.objects.filter(
            posting_record__event_key=capture.derived_event_key,
            kind="csv_row").count(), 0)
        self.assertEqual(EvidenceLink.objects.filter(
            posting_record_id=result.posting_record_id, kind="csv_row").count(), 1)
        claimed = StatementMovementResolution.objects.get(pk=result.resolution_id)
        self.assertEqual(claimed.posting_id, PostingRecord.objects.get(
            event_key=result.event_key, revision=1).pk)
        refund.refresh_from_db()
        self.assertEqual(refund.amount_cents, 5000)
        self.assertEqual(StatementMovementResolution.objects.count(), 1)


class HistoricalSourceClaimTests(MatchTestBase):
    def setUp(self):
        super().setUp()
        cv.record_opening_position(
            account=self.bank, closing_balance_cents=100000, economic_date=ANCHOR,
            source_ref={"kind": "statement", "ref": "synthetic-anchor"}, reviewer="owner")

    def test_one_event_recorded_twice_is_claimed_once_whichever_identity_is_named(self):
        payment = self.receipt(self.bank, 20000, received_on=HISTORICAL_DATE, post=False)
        item = self.backfill(self.bank, payment)
        movement = self.movement(self.bank, 20000, on=HISTORICAL_DATE)
        candidate = self.candidate_for(movement, item.pk, source_kind="historical_receipt")
        preview = self.prepare(movement, candidate)
        # The historical source and the live receipt behind it are one candidate, so
        # naming either identity reviews the same state and the same digest.
        self.assertEqual(len(preview.alternatives), 1)
        self.assertEqual(preview.source_kind, "historical_receipt")
        self.assertEqual(preview.event_key, item.event_key)
        by_live = sm.prepare_existing_match(movement.pk, MOVEMENT_RESOLUTION_EXISTING,
                                            payment.pk)
        self.assertEqual(by_live.digest, preview.digest)
        self.assertEqual(by_live.source_id, item.pk)
        before = self.ledger_counts()

        result = self.confirm(movement, candidate, preview=by_live,
                              reason="This deposit is the historical receipt I backfilled.")
        self.assertEqual(result.event_key, item.event_key)
        self.assertEqual(self.ledger_counts(), before)
        self.assertEqual(EvidenceLink.objects.filter(
            posting_record_id=result.posting_record_id, kind="csv_row").count(), 1)
        self.assertEqual(StatementMovementResolution.objects.count(), 1)

        # A second register row of the same amount is not silently matched to the
        # event this movement already claims: it is refused as a competing claim.
        other = self.movement(self.bank, 20000, on=HISTORICAL_DATE, description="row b")
        with self.assertRaises(sm.StatementMatchClaimConflict) as refused:
            self.prepare(other, self.candidate_for(other, item.pk,
                                                   source_kind="historical_receipt"))
        self.assertIn("already resolves movement", str(refused.exception))
        self.assertIn(str(movement.pk), str(refused.exception))
