"""M6-004 (bounded slice): reviewed pre-anchor register expenses through the reviewed
historical bridge, tested through the real services.

Covered: a pre-anchor cash purchase and a pre-anchor $100 60/40 business-card split post
the exact cents the register row shows, at the row's own economic date, credited to the
funding account the movement itself names, each with one linked balance-only opening
bridge at the anchor date that leaves the verified checkpoint balance exactly what it was;
the preview is read-only and derives the event key, the journal lines, the bridge lines,
the anchor date, the anchor balance and the checkpoint revision itself, so nothing a
caller could supply decides the posting; the durable batch row, the expense review, the
movement claim, the capture and the per-occurrence ``csv_row`` evidence links all name the
same posting revision, and a duplicate occurrence attaches its own row; an exact replay of
a confirmed request is answered from its recorded claim, and an identical confirmation
under a new request id recognizes the stored batch and posts nothing new; a stale preview,
a reused request id carrying different facts, a competing recorded event without the
owner's acknowledgement, a capture recording a different purchase, a posting failure and a
rolled-back unit leave nothing partial behind; a movement dated after the anchor, on the
anchor day, on personal funding, without a verified checkpoint, inside a formally locked
reconciliation range, or that is not spending in its own account is refused with its own
reason instead of guessed past — and the accepted forward M5 review still refuses the same
facts on its own path, so this seam never routes a pre-anchor expense through it. A purchase
whose reviewed date equals the checkpoint's closing date while its own register row is dated
after it is withheld: the mapped CSV date is not evidence for the earlier position, whatever
acknowledgement a caller supplies, and the row stays in Needs Review. The request digest and
the plan signature a confirmation stores reproduce the exact payloads a pre-change approval
recorded, so a stored claim and its batch still recognize their own replay.

Synthetic fixtures only: no real books, no real statement rows, no network.
"""

from __future__ import annotations

import hashlib
import inspect
import uuid
from datetime import date, timedelta
from types import SimpleNamespace
from unittest import mock

from django.test import TestCase

from . import expense_review
from . import ledger as ledger_service
from . import ledger_cutover as cv
from . import posting
from . import statement_classification as sc
from . import statement_historical_expense as hx
from . import statement_imports
from .expenses import capture_expense, new_capture_token
from .models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    CURRENCY_USD,
    EXPENSE_CLASS_BUSINESS,
    EXPENSE_CLASS_MIXED,
    EXPENSE_CLASS_PERSONAL,
    EXPENSE_REVIEW_REVIEWED,
    EvidenceLink,
    ExpenseCapture,
    ExpenseReview,
    FinancialAccount,
    HistoricalBackfillBatch,
    HistoricalBatchItem,
    HistoricalExpenseBatchItem,
    JOURNAL_DIRECTION_CREDIT,
    JOURNAL_DIRECTION_DEBIT,
    JOURNAL_ENTRY_BRIDGE,
    JOURNAL_ENTRY_CORRECTION,
    JOURNAL_ENTRY_NORMAL,
    JOURNAL_ENTRY_REVERSAL,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    MOVEMENT_SOURCE_ORIGINAL,
    MOVEMENT_SOURCE_OWNER_DUPLICATE,
    MOVEMENT_RESOLUTION_CLASSIFIED,
    MOVEMENT_RESOLUTION_EXISTING,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_PERSONAL,
    PeriodImpact,
    PostingRecord,
    RECONCILIATION_LOCKED,
    RECONCILIATION_NEEDS_RECHECK,
    RECONCILIATION_RECONCILED,
    RESOLUTION_SIDE_SINGLE,
    StatementImport,
    StatementImportProfile,
    StatementImportRow,
    StatementMovement,
    StatementMovementResolution,
    StatementMovementSource,
    StatementReconciliation,
)

MAPPING = {
    "date": "date", "description": "description", "amount": "amount",
    "date_format": "%Y-%m-%d", "delimiter": ",",
    "polarity": "positive_is_increase",
}
ANCHOR = date(2026, 8, 31)
PRE_ANCHOR = date(2026, 8, 15)
OTHER_PRE_ANCHOR = date(2026, 8, 20)
FORWARD_DATE = date(2026, 11, 2)
LOCKED_START = date(2026, 8, 1)
LOCKED_END = date(2026, 8, 31)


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


def _movement_id(movement):
    return movement.pk if hasattr(movement, "pk") else movement


class HistoricalExpenseTestBase(TestCase):
    """One synthetic book: business cash, a business card, a personal card, the chart."""

    def setUp(self):
        self.bank = FinancialAccount.objects.create(
            name="Business checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_BUSINESS)
        self.card = FinancialAccount.objects.create(
            name="Business card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership=OWNERSHIP_BUSINESS)
        self.personal_card = FinancialAccount.objects.create(
            name="Personal card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership=OWNERSHIP_PERSONAL)
        ledger_service.ensure_chart()
        self.category = LedgerAccount.objects.get(code="5000")
        self.draws = LedgerAccount.objects.get(code="3200")
        self.contributions = LedgerAccount.objects.get(code="3100")
        self.equity = LedgerAccount.objects.get(code=cv.OPENING_EQUITY_CODE)
        self.bank_code = f"FA-{self.bank.pk}"
        self.card_code = f"FA-{self.card.pk}"

    # --- fixtures ---------------------------------------------------------------
    def movement(self, account, amount_cents, *, on=PRE_ANCHOR,
                 description="Old supplier"):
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
                   reason="duplicate occurrence"):
        row = _stage_row(movement.account, movement.amount_cents,
                         movement.statement_date, "Synthetic duplicate row")
        StatementMovementSource.objects.create(
            movement=movement, source_row=row, kind=kind, actor="owner", reason=reason)
        return row

    def checkpoint(self, account, *, closing_on=ANCHOR, balance=100000):
        return cv.record_opening_position(
            account=account, closing_balance_cents=balance, economic_date=closing_on,
            source_ref={"kind": "statement", "ref": f"stmt-m6004-{closing_on.isoformat()}"},
            reviewer="synthetic owner")

    def reconcile(self, account, status, *, start=LOCKED_START, end=LOCKED_END):
        return StatementReconciliation.objects.create(
            account=account, period_start=start, period_end=end, status=status,
            reviewed_by="synthetic owner", note="synthetic prior review")

    def new_account(self, name, *, account_type=ACCOUNT_TYPE_CHECKING,
                    ownership=OWNERSHIP_BUSINESS):
        """A tracked account created after the chart was ensured: no chart link yet."""
        return FinancialAccount.objects.create(
            name=name, account_type=account_type, ownership=ownership)

    def charge(self, account, amount_cents, *, on=PRE_ANCHOR, personal_cents=0,
               vendor="Synthetic supplier"):
        """A separately recorded, already-reviewed and posted purchase."""
        capture, _created = capture_expense(
            new_capture_token(), on, amount_cents, vendor=vendor,
            business_purpose="Customer equipment", funding_account=account)
        facts = {
            "classification": EXPENSE_CLASS_MIXED if personal_cents else EXPENSE_CLASS_BUSINESS,
            "funding_account_id": account.pk,
            "expense_ledger_id": self.category.pk,
            "business_cents": amount_cents - personal_cents,
            "personal_cents": personal_cents,
        }
        plan = expense_review.prepare_expense_review(capture.pk, **facts)
        expense_review.confirm_expense_review(capture.pk, **facts,
                                              actor="synthetic owner",
                                              expected_digest=plan.digest)
        return capture

    def claim_elsewhere(self, movement, *, kind=MOVEMENT_RESOLUTION_EXISTING,
                        event_key="synthetic-other-event", on=PRE_ANCHOR,
                        amount_cents=100):
        """A recorded claim for this movement against a hand-posted synthetic event."""
        record = posting.post_event(
            event_key=event_key, revision=1, currency=CURRENCY_USD, economic_date=on,
            actor="synthetic owner", reason="synthetic prior posting",
            lines=[{"account_id": self.category.pk, "direction": JOURNAL_DIRECTION_DEBIT,
                    "amount_cents": amount_cents, "currency": CURRENCY_USD,
                    "memo": "synthetic"},
                   {"account_id": LedgerAccount.objects.get(
                       code=f"FA-{movement.account_id}").pk,
                    "direction": JOURNAL_DIRECTION_CREDIT, "amount_cents": amount_cents,
                    "currency": CURRENCY_USD, "memo": "synthetic"}],
            source_refs=[{"kind": "synthetic", "ref": event_key}],
            entry_type=JOURNAL_ENTRY_NORMAL, confirmed=True)
        return StatementMovementResolution.objects.create(
            movement=movement, kind=kind, side=RESOLUTION_SIDE_SINGLE,
            event_key=event_key, revision=1, posting_id=record.posting_record_id,
            request_id=uuid.uuid4(), actor="synthetic owner",
            reason="synthetic prior claim", preview_digest="0" * 64,
            request_digest="0" * 64, facts_digest="0" * 64)

    # --- the reviewed request ---------------------------------------------------
    def request(self, *, classification, business_cents, personal_cents=0,
                expense_ledger=None, capture_date=PRE_ANCHOR,
                vendor="Old supplier", description="",
                business_purpose="Customer equipment"):
        return {
            "classification": classification,
            "business_cents": business_cents,
            "personal_cents": personal_cents,
            "expense_ledger_id": expense_ledger.pk if expense_ledger is not None else None,
            "capture_date": capture_date,
            "vendor": vendor,
            "description": description,
            "business_purpose": business_purpose,
            "reviewer": "synthetic owner",
        }

    def preview(self, movement, req):
        return hx.prepare_historical_expense_review(_movement_id(movement), **req)

    def confirm(self, movement, req, preview, *, request_id=None,
                actor="synthetic owner",
                reason="This pre-anchor register row is the purchase I made.",
                ack=None, closing_ack=None):
        """``ack=True`` supplies the acknowledgement this preview issues for the
        candidates it lists; ``ack=False`` (or omitted) supplies none, which is what a
        caller who did not weigh the candidates would send. A string supplies that exact
        token, so a token from another preview can be tested directly. ``closing_ack``
        works the same way for the closing-balance decision a checkpoint-date preview
        asks for (DEC-M6-ANCHOR-001): ``True`` supplies the acknowledgement this preview
        issues, a string supplies that exact token, and an omitted one is what a caller
        who never weighed the verified closing balance would send."""
        acknowledgement = None
        if ack is True:
            acknowledgement = preview.candidates_acknowledgement
        elif ack not in (None, False):
            acknowledgement = ack
        closing_balance_ack = None
        if closing_ack is True:
            closing_balance_ack = preview.closing_balance_acknowledgement
        elif closing_ack not in (None, False):
            closing_balance_ack = closing_ack
        return hx.confirm_historical_expense(
            _movement_id(movement), **req, request_id=request_id or uuid.uuid4(),
            actor=actor, reason=reason, expected_signature=preview.signature,
            reviewed_candidates_ack=acknowledgement,
            closing_balance_ack=closing_balance_ack)

    # --- reads --------------------------------------------------------------------
    def posted_lines(self, posting_record_id):
        """The journal lines actually written for one posting, as reviewable facts."""
        record = PostingRecord.objects.get(pk=posting_record_id)
        return self.entry_lines(record.entry_id)

    def preview_lines(self, preview):
        return sorted((line["code"], line["direction"], line["amount_cents"])
                      for line in preview.lines)

    def bridge_lines(self, preview):
        return sorted((line["code"], line["direction"], line["amount_cents"])
                      for line in preview.bridge["lines"])

    def entry_lines(self, entry_id):
        return sorted((line.account.code, line.direction, line.amount_cents)
                      for line in JournalLine.objects.filter(entry_id=entry_id))

    def assert_balanced(self, entry_id):
        debits = sum(line.amount_cents for line in JournalLine.objects.filter(
            entry_id=entry_id, direction=JOURNAL_DIRECTION_DEBIT))
        credits = sum(line.amount_cents for line in JournalLine.objects.filter(
            entry_id=entry_id, direction=JOURNAL_DIRECTION_CREDIT))
        self.assertEqual(debits, credits)
        return debits

    def ledger_net(self, code):
        """The ledger balance one chart account currently carries, in cents."""
        debit = sum(line.amount_cents for line in JournalLine.objects.filter(
            account__code=code, direction=JOURNAL_DIRECTION_DEBIT))
        credit = sum(line.amount_cents for line in JournalLine.objects.filter(
            account__code=code, direction=JOURNAL_DIRECTION_CREDIT))
        return debit - credit

    def counts(self):
        return {
            "captures": ExpenseCapture.objects.count(),
            "reviews": ExpenseReview.objects.count(),
            "postings": PostingRecord.objects.count(),
            "entries": JournalEntry.objects.count(),
            "bridges": JournalEntry.objects.filter(
                entry_type=JOURNAL_ENTRY_BRIDGE).count(),
            "lines": JournalLine.objects.count(),
            "batches": HistoricalBackfillBatch.objects.count(),
            "claims": StatementMovementResolution.objects.count(),
            "chart": LedgerAccount.objects.count(),
            "evidence": EvidenceLink.objects.filter(kind="csv_row").count(),
            "movements": StatementMovement.objects.count(),
            "sources": StatementMovementSource.objects.count(),
        }

    def claim_rows(self, movement):
        return list(StatementMovementResolution.objects.filter(movement=movement))

    def evidence_refs(self, posting_record_id):
        return sorted(
            (link.kind, link.ref) for link in EvidenceLink.objects.filter(
                posting_record_id=posting_record_id, kind="csv_row"))


# ---------------------------------------------------------------------------
# What one reviewed historical expense confirmation posts
# ---------------------------------------------------------------------------

class ReviewedHistoricalExpenseTests(HistoricalExpenseTestBase):
    """What the reviewed historical bridge does: exact postings, exact linkage, replay."""

    def test_preview_is_read_only_and_names_the_exact_event_and_bridge(self):
        opening = self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        before = self.counts()
        plan = self.preview(movement, req)
        self.assertEqual(self.counts(), before, "the preview wrote something")
        self.assertTrue(plan.ok)
        self.assertEqual(plan.blocked, ())
        self.assertEqual(plan.review_required, ())
        self.assertEqual(plan.gross_cents, 79500)
        self.assertEqual(plan.signed_cents, -79500)
        self.assertEqual(plan.funding_ledger_code, self.bank_code)
        self.assertEqual(plan.expense_ledger_code, "5000")
        # The capture identity comes from the movement, so the posting identity the
        # confirmation will derive is fixed by the register row, not by the request.
        self.assertEqual(plan.capture_token, f"{sc.CAPTURE_TOKEN_PREFIX}-{movement.pk}")
        self.assertEqual(plan.capture_date, PRE_ANCHOR.isoformat())
        self.assertEqual(self.preview_lines(plan), [
            ("5000", JOURNAL_DIRECTION_DEBIT, 79500),
            (self.bank_code, JOURNAL_DIRECTION_CREDIT, 79500)])
        # The bridge is shown at the anchor date, balance-only, mirroring the event.
        self.assertEqual(plan.bridge["economic_date"], ANCHOR.isoformat())
        self.assertEqual(self.bridge_lines(plan), [
            ("3000", JOURNAL_DIRECTION_CREDIT, 79500),
            (self.bank_code, JOURNAL_DIRECTION_DEBIT, 79500)])
        # The anchor facts come from the verified checkpoint, never from the caller.
        self.assertEqual(plan.checkpoint["anchor_date"], ANCHOR.isoformat())
        self.assertEqual(plan.checkpoint["closing_balance_cents"], 100000)
        self.assertEqual(plan.checkpoint["revision"], opening.revision)
        self.assertTrue(any("bridge" in note for note in plan.notes))
        self.assertTrue(plan.signature and plan.batch_key)

    def test_pre_anchor_cash_purchase_posts_once_at_its_own_date_with_its_bridge(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        plan = self.preview(movement, req)
        before = self.counts()
        result = self.confirm(movement, req, plan)
        after = self.counts()
        self.assertFalse(result.replayed)
        self.assertEqual(after["captures"], before["captures"] + 1)
        self.assertEqual(after["reviews"], before["reviews"] + 1)
        self.assertEqual(after["claims"], before["claims"] + 1)
        self.assertEqual(after["batches"], before["batches"] + 1)
        self.assertEqual(after["postings"], before["postings"] + 2)
        self.assertEqual(after["entries"], before["entries"] + 2)
        self.assertEqual(after["bridges"], before["bridges"] + 1)
        self.assertEqual(after["lines"], before["lines"] + 4)
        self.assertEqual(after["evidence"], before["evidence"] + 1)

        event_entry = JournalEntry.objects.get(
            pk=PostingRecord.objects.get(pk=result.posting_record_id).entry_id)
        self.assertEqual(event_entry.entry_type, JOURNAL_ENTRY_NORMAL)
        # The event posts at the row's own economic date, not at the anchor or today.
        self.assertEqual(event_entry.economic_date, PRE_ANCHOR)
        self.assertEqual(self.posted_lines(result.posting_record_id), [
            ("5000", JOURNAL_DIRECTION_DEBIT, 79500),
            (self.bank_code, JOURNAL_DIRECTION_CREDIT, 79500)])
        self.assert_balanced(event_entry.pk)

        bridge_entry = JournalEntry.objects.get(pk=result.bridge_entry_id)
        self.assertEqual(bridge_entry.entry_type, JOURNAL_ENTRY_BRIDGE)
        self.assertEqual(bridge_entry.economic_date, ANCHOR)
        self.assertEqual(self.entry_lines(bridge_entry.pk), [
            ("3000", JOURNAL_DIRECTION_CREDIT, 79500),
            (self.bank_code, JOURNAL_DIRECTION_DEBIT, 79500)])
        self.assert_balanced(bridge_entry.pk)
        self.assertEqual(result.event_key, f"evt-expense-{result.capture_id}")
        self.assertEqual(result.bridge_event_key, f"{result.event_key}::bridge")
        self.assertEqual(result.economic_date, PRE_ANCHOR.isoformat())
        self.assertEqual(result.anchor_date, ANCHOR.isoformat())

        # The verified anchor balance is exactly what it was before the backfill.
        self.assertEqual(self.ledger_net(self.bank_code), 100000)
        self.assertEqual(self.ledger_net("5000"), 79500)

    def test_business_card_split_posts_the_exact_split_and_keeps_the_anchor(self):
        # $100 charged on the business card, 60% business / 40% personal.
        self.checkpoint(self.card, balance=0)
        movement = self.movement(self.card, 10000, description="Copier rental")
        req = self.request(classification=EXPENSE_CLASS_MIXED, business_cents=6000,
                           personal_cents=4000, expense_ledger=self.category,
                           vendor="Copier rental")
        plan = self.preview(movement, req)
        self.assertEqual(self.preview_lines(plan), [
            ("3200", JOURNAL_DIRECTION_DEBIT, 4000),
            ("5000", JOURNAL_DIRECTION_DEBIT, 6000),
            (self.card_code, JOURNAL_DIRECTION_CREDIT, 10000)])
        self.assertEqual(self.bridge_lines(plan), [
            ("3000", JOURNAL_DIRECTION_CREDIT, 10000),
            (self.card_code, JOURNAL_DIRECTION_DEBIT, 10000)])
        before = self.counts()
        result = self.confirm(movement, req, plan)
        entry = JournalEntry.objects.get(
            pk=PostingRecord.objects.get(pk=result.posting_record_id).entry_id)
        self.assertEqual(self.entry_lines(entry.pk), [
            ("3200", JOURNAL_DIRECTION_DEBIT, 4000),
            ("5000", JOURNAL_DIRECTION_DEBIT, 6000),
            (self.card_code, JOURNAL_DIRECTION_CREDIT, 10000)])
        self.assert_balanced(entry.pk)
        self.assertEqual(self.entry_lines(
            JournalEntry.objects.get(pk=result.bridge_entry_id).pk), [
                ("3000", JOURNAL_DIRECTION_CREDIT, 10000),
                (self.card_code, JOURNAL_DIRECTION_DEBIT, 10000)])
        # The full charge credits the card liability the movement names; the personal
        # part is an owner draw, and the verified card anchor is still 0.
        self.assertEqual(self.ledger_net(self.card_code), 0)
        self.assertEqual(self.ledger_net("5000"), 6000)
        self.assertEqual(self.ledger_net("3200"), 4000)
        self.assertEqual(self.counts()["captures"], before["captures"] + 1)
        self.assertEqual(result.business_cents, 6000)
        self.assertEqual(result.personal_cents, 4000)

    def test_every_durable_row_names_the_same_posting_and_anchor(self):
        opening = self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        plan = self.preview(movement, req)
        request_id = uuid.uuid4()
        result = self.confirm(movement, req, plan, request_id=request_id)

        batch = HistoricalBackfillBatch.objects.get(pk=result.batch_id)
        self.assertEqual(batch.batch_key, plan.batch_key)
        self.assertEqual(batch.account, self.bank)
        self.assertEqual(batch.anchor_date, ANCHOR)
        self.assertEqual(batch.anchor_balance_cents, 100000)
        self.assertEqual(batch.anchor_revision, opening.revision)
        self.assertEqual(batch.review_signature, plan.signature)
        self.assertEqual(batch.currency, CURRENCY_USD)
        self.assertEqual(batch.reviewer, "synthetic owner")

        review = ExpenseReview.objects.get(pk=result.expense_review_id)
        capture = ExpenseCapture.objects.get(pk=result.capture_id)
        self.assertEqual(capture.capture_token, plan.capture_token)
        self.assertEqual(capture.amount_cents, 79500)
        self.assertEqual(capture.capture_date, PRE_ANCHOR)
        self.assertEqual(capture.funding_account, self.bank)
        self.assertEqual(capture.review_status, EXPENSE_REVIEW_REVIEWED)
        self.assertEqual(review.capture, capture)
        self.assertEqual(review.classification, EXPENSE_CLASS_BUSINESS)
        self.assertEqual(review.business_cents, 79500)
        self.assertEqual(review.personal_cents, 0)
        self.assertEqual(review.capture_amount_cents, 79500)
        self.assertEqual(review.funding_account, self.bank)
        self.assertEqual(review.funding_ownership, OWNERSHIP_BUSINESS)
        self.assertEqual(review.expense_ledger, self.category)
        self.assertEqual(review.event_key, result.event_key)
        self.assertEqual(review.revision, result.revision)
        self.assertEqual(review.posting_record_id, result.posting_record_id)
        self.assertEqual(review.reviewed_by, "synthetic owner")

        claim = StatementMovementResolution.objects.get(movement=movement)
        self.assertEqual(self.claim_rows(movement), [claim])
        self.assertEqual(claim.kind, MOVEMENT_RESOLUTION_CLASSIFIED)
        self.assertEqual(claim.side, RESOLUTION_SIDE_SINGLE)
        self.assertEqual(claim.event_key, review.event_key)
        self.assertEqual(claim.revision, review.revision)
        self.assertEqual(claim.posting_id, review.posting_record_id)
        self.assertEqual(claim.request_id, request_id)
        self.assertEqual(claim.preview_digest, plan.signature)
        self.assertEqual(claim.request_digest, result.request_digest)
        self.assertEqual(claim.facts_digest, result.facts_digest)

        # The statement row itself is attached to the posting it produced.
        self.assertEqual(self.evidence_refs(result.posting_record_id),
                         [("csv_row", str(movement.original_row_id))])
        # And the posting names the reviewed batch that posted it, in its own lineage.
        self.assertEqual(
            [(link.kind, link.ref) for link in EvidenceLink.objects.filter(
                posting_record_id=result.posting_record_id)
             if link.kind == hx.EVENT_SOURCE_KIND],
            [(hx.EVENT_SOURCE_KIND, plan.batch_key)])
        # And the bridge names the event it offsets and the batch that posted it, on its
        # own durable lineage, exactly as the canonical backfill command records it.
        bridge_record = PostingRecord.objects.get(
            event_key=result.bridge_event_key, revision=result.revision)
        self.assertEqual(
            [(ref["kind"], ref["ref"]) for ref in bridge_record.evidence_refs],
            [(cv.BRIDGE_LINK_KIND, result.event_key)])
        self.assertEqual(bridge_record.evidence_refs[0]["batch_key"], plan.batch_key)
        self.assertEqual(bridge_record.evidence_refs[0]["anchor_date"], ANCHOR.isoformat())
        self.assertEqual(
            sorted(ref["kind"] for ref in PostingRecord.objects.get(
                pk=result.posting_record_id).evidence_refs),
            sorted(["csv_row", hx.EVENT_SOURCE_KIND]))

    def test_duplicate_occurrences_attach_their_own_rows_to_the_one_posting(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        duplicate = self.occurrence(movement)
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        plan = self.preview(movement, req)
        self.assertEqual(len(plan.source_rows), 2)
        result = self.confirm(movement, req, plan)
        self.assertEqual(self.counts()["postings"], 3)  # checkpoint + event + bridge
        self.assertEqual(self.counts()["captures"], 1)
        self.assertEqual(self.counts()["reviews"], 1)
        self.assertEqual(self.evidence_refs(result.posting_record_id),
                         sorted([("csv_row", str(movement.original_row_id)),
                                 ("csv_row", str(duplicate.pk))]))

    def test_exact_replay_of_a_confirmed_request_posts_nothing_new(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        plan = self.preview(movement, req)
        request_id = uuid.uuid4()
        first = self.confirm(movement, req, plan, request_id=request_id)
        before = self.counts()
        again = self.confirm(movement, req, plan, request_id=request_id)
        self.assertEqual(self.counts(), before, "a replay wrote something")
        self.assertTrue(again.replayed)
        self.assertEqual(again.batch_id, first.batch_id)
        self.assertEqual(again.expense_review_id, first.expense_review_id)
        self.assertEqual(again.resolution_id, first.resolution_id)
        self.assertEqual(again.event_key, first.event_key)
        self.assertEqual(again.revision, first.revision)
        self.assertEqual(again.posting_record_id, first.posting_record_id)
        self.assertEqual(again.evidence_refs, first.evidence_refs)
        self.assertEqual(self.counts()["postings"], 3)

    def test_identical_confirmation_under_a_new_request_id_recognizes_the_batch(self):
        # The signature is the reviewed plan's identity: a fresh request id carrying the
        # same reviewed confirmation is answered from the stored batch, not reposted.
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        plan = self.preview(movement, req)
        first = self.confirm(movement, req, plan)
        before = self.counts()
        again = self.confirm(movement, req, plan, request_id=uuid.uuid4())
        self.assertEqual(self.counts(), before, "the same reviewed plan posted twice")
        self.assertTrue(again.replayed)
        self.assertEqual(again.batch_id, first.batch_id)
        self.assertEqual(again.event_key, first.event_key)
        self.assertEqual(again.posting_record_id, first.posting_record_id)
        self.assertEqual(HistoricalBackfillBatch.objects.count(), 1)
        self.assertEqual(self.counts()["postings"], 3)

    def test_the_forward_review_refuses_the_same_facts_on_its_own_path(self):
        # This seam never routes a pre-anchor expense through the accepted M5 review:
        # that review refuses it by design and points at the reviewed historical batch.
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        forward_req = {key: value for key, value in req.items() if key != "reviewer"}
        forward_preview = sc.prepare_classification_preview(movement.pk, **forward_req)
        self.assertTrue(any("historical batch" in item for item in forward_preview.blocked))
        before = self.counts()
        with self.assertRaises(sc.StatementClassificationReviewBlocked) as refused:
            sc.confirm_classification(
                movement.pk, **forward_req, request_id=uuid.uuid4(),
                actor="synthetic owner", reason="synthetic forward attempt",
                expected_digest=forward_preview.digest)
        self.assertIn("already-verifie", str(refused.exception))
        self.assertEqual(self.counts(), before, "the refused forward confirm wrote")
        # The same reviewed facts confirm through the historical seam, once.
        plan = self.preview(movement, req)
        result = self.confirm(movement, req, plan)
        self.assertEqual(self.counts()["postings"], 3)
        self.assertEqual(self.ledger_net(self.bank_code), 100000)
        self.assertEqual(
            ExpenseReview.objects.get(pk=result.expense_review_id).event_key,
            result.event_key)

    def test_a_closing_day_purchase_reviewed_as_included_posts_at_the_closing_day(self):
        # DEC-M6-ANCHOR-001 answered: the owner confirms with the acknowledgement this
        # preview issues, so the purchase posts on the closing date itself, with its
        # balance-only bridge on that same date, and the verified balance is unchanged.
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, on=ANCHOR, description="Closing day")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category, capture_date=ANCHOR)
        plan = self.preview(movement, req)
        self.assertIsNotNone(plan.closing_balance_review)
        self.assertEqual(plan.bridge["economic_date"], ANCHOR.isoformat())
        before = self.counts()
        result = self.confirm(movement, req, plan, closing_ack=True)
        after = self.counts()
        self.assertFalse(result.replayed)
        self.assertTrue(result.reviewed_in_closing_balance)
        self.assertEqual(after["postings"], before["postings"] + 2)
        self.assertEqual(after["entries"], before["entries"] + 2)
        self.assertEqual(after["bridges"], before["bridges"] + 1)
        self.assertEqual(after["batches"], before["batches"] + 1)
        self.assertEqual(after["claims"], before["claims"] + 1)

        event_entry = JournalEntry.objects.get(
            pk=PostingRecord.objects.get(pk=result.posting_record_id).entry_id)
        self.assertEqual(event_entry.economic_date, ANCHOR)
        self.assertEqual(self.posted_lines(result.posting_record_id), [
            ("5000", JOURNAL_DIRECTION_DEBIT, 79500),
            (self.bank_code, JOURNAL_DIRECTION_CREDIT, 79500)])
        bridge_entry = JournalEntry.objects.get(pk=result.bridge_entry_id)
        self.assertEqual(bridge_entry.entry_type, JOURNAL_ENTRY_BRIDGE)
        self.assertEqual(bridge_entry.economic_date, ANCHOR)
        self.assertEqual(self.entry_lines(bridge_entry.pk), [
            ("3000", JOURNAL_DIRECTION_CREDIT, 79500),
            (self.bank_code, JOURNAL_DIRECTION_DEBIT, 79500)])
        # Event and bridge stand on the same date and net to zero there: the statement's
        # verified closing balance is exactly what it was, and the expense appears once.
        self.assertEqual(self.ledger_net(self.bank_code), 100000)
        self.assertEqual(self.ledger_net("5000"), 79500)
        self.assertEqual(result.economic_date, ANCHOR.isoformat())
        self.assertEqual(result.anchor_date, ANCHOR.isoformat())

    def test_the_day_before_the_closing_day_needs_no_decision_the_day_after_is_forward(self):
        # The inclusive boundary is the closing date itself, never a window around it.
        self.checkpoint(self.bank)
        day_before = ANCHOR - timedelta(days=1)
        movement = self.movement(self.bank, -79500, on=day_before, description="Day before")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category, capture_date=day_before)
        plan = self.preview(movement, req)
        self.assertIsNone(plan.closing_balance_review, "the day before asks no question")
        self.assertTrue(plan.ok, plan.blocked)
        result = self.confirm(movement, req, plan)
        self.assertFalse(result.reviewed_in_closing_balance)
        self.assertEqual(JournalEntry.objects.get(
            pk=PostingRecord.objects.get(pk=result.posting_record_id).entry_id
        ).economic_date, day_before)
        self.assertEqual(JournalEntry.objects.get(
            pk=result.bridge_entry_id).economic_date, ANCHOR)
        self.assertEqual(self.ledger_net(self.bank_code), 100000)
        # The day after the closing date opens the next statement: forward activity, which
        # this route refuses exactly as it did before.
        day_after = ANCHOR + timedelta(days=1)
        later = self.movement(self.bank, -40000, on=day_after, description="Next statement")
        next_req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=40000,
                                expense_ledger=self.category, capture_date=day_after)
        next_plan = self.preview(later, next_req)
        self.assertIsNone(next_plan.closing_balance_review)
        self.assertFalse(next_plan.ok)
        self.assertTrue(any("forward review path" in item for item in next_plan.blocked))
        before = self.counts()
        with self.assertRaises(hx.HistoricalExpenseNotHistorical):
            self.confirm(later, next_req, next_plan)
        self.assertEqual(self.counts(), before)

    def test_a_closing_day_confirmation_replays_only_when_the_request_agrees(self):
        # The closing-balance decision is part of what the request means, so a replay is
        # recognized only when the recorded acknowledgement agrees.
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, on=ANCHOR, description="Closing day")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category, capture_date=ANCHOR)
        plan = self.preview(movement, req)
        request_id = uuid.uuid4()
        first = self.confirm(movement, req, plan, request_id=request_id, closing_ack=True)
        before = self.counts()
        again = self.confirm(movement, req, plan, request_id=request_id, closing_ack=True)
        self.assertTrue(again.replayed)
        self.assertTrue(again.reviewed_in_closing_balance)
        self.assertEqual(again.batch_id, first.batch_id)
        self.assertEqual(again.event_key, first.event_key)
        self.assertEqual(again.posting_record_id, first.posting_record_id)
        self.assertEqual(self.counts(), before, "an acknowledged replay posted again")
        # The same request id without the decision means something else, so it is refused.
        with self.assertRaises(hx.HistoricalExpenseReplayConflict):
            self.confirm(movement, req, plan, request_id=request_id)
        self.assertEqual(self.counts(), before)
        # A new request id carrying the same reviewed signature is answered from the stored
        # batch only when it carries the same reviewed decision the claim recorded: the
        # decision was already made, so nothing new is posted and the replay reports the
        # decision the durable item actually recorded.
        replay = self.confirm(movement, req, plan, request_id=uuid.uuid4(), closing_ack=True)
        self.assertTrue(replay.replayed)
        self.assertTrue(replay.reviewed_in_closing_balance)
        self.assertEqual(replay.batch_id, first.batch_id)
        self.assertEqual(self.counts(), before)

    def test_a_same_day_cross_request_replay_needs_the_exact_reviewed_decision(self):
        # The stored batch is keyed on the signature the owner confirmed, and that signature
        # is only part of what the confirmation meant. A fresh request id carrying the same
        # closing-day signature is answered from the stored batch only when it reproduces the
        # request digest recorded beside the claim that batch produced — the same reviewed
        # facts, the same actor, and the exact closing-balance acknowledgement the decision
        # was carried by. Omitting that acknowledgement, replacing it, or changing the actor
        # means something else, so the request is refused toward the recorded claim and no
        # second posting, batch row, item row or period consequence appears anywhere.
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, on=ANCHOR, description="Closing day")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category, capture_date=ANCHOR)
        plan = self.preview(movement, req)
        self.assertIsNotNone(plan.closing_balance_review)
        first = self.confirm(movement, req, plan, closing_ack=True)
        claim = StatementMovementResolution.objects.get(pk=first.resolution_id)
        self.assertEqual(claim.preview_digest, plan.signature)
        self.assertEqual(claim.request_digest, first.request_digest)
        before = self.counts()
        before_items = HistoricalExpenseBatchItem.objects.count()
        before_impacts = PeriodImpact.objects.count()
        before_evidence = EvidenceLink.objects.count()

        # Absence: the confirmed signature carrying none of the decision it was confirmed with.
        with self.assertRaises(hx.HistoricalExpenseReplayConflict) as refused:
            self.confirm(movement, req, plan, request_id=uuid.uuid4())
        self.assertIn("does not reproduce", str(refused.exception))
        self.assertEqual(self.counts(), before, "an unacknowledged replay wrote something")

        # Change: an acknowledgement that is not the one the recorded confirmation carried.
        with self.assertRaises(hx.HistoricalExpenseReplayConflict):
            self.confirm(movement, req, plan, request_id=uuid.uuid4(), closing_ack="a" * 64)
        self.assertEqual(self.counts(), before)

        # Change: the acknowledgement a different reviewed-candidates state would answer.
        with self.assertRaises(hx.HistoricalExpenseReplayConflict):
            self.confirm(movement, req, plan, request_id=uuid.uuid4(), ack="b" * 64,
                         closing_ack=True)
        self.assertEqual(self.counts(), before)

        # Change: the actor. The signature binds the reviewed plan, never who submitted it,
        # so only the digest recorded beside the claim recognizes this difference.
        with self.assertRaises(hx.HistoricalExpenseReplayConflict):
            self.confirm(movement, req, plan, request_id=uuid.uuid4(),
                         actor="someone else", closing_ack=True)
        self.assertEqual(self.counts(), before)

        # Nothing any of those refusals could have written: one event, one bridge, one batch,
        # one claim, one durable item, two period impacts, and the verified balance intact.
        self.assertEqual(HistoricalExpenseBatchItem.objects.count(), before_items)
        self.assertEqual(PeriodImpact.objects.count(), before_impacts)
        self.assertEqual(EvidenceLink.objects.count(), before_evidence)
        self.assertEqual(PostingRecord.objects.filter(event_key=first.event_key).count(), 1)
        self.assertEqual(self.counts()["postings"], 3)
        self.assertEqual(self.counts()["batches"], 1)
        self.assertEqual(self.counts()["claims"], 1)
        self.assertEqual(self.ledger_net(self.bank_code), 100000)
        self.assertEqual(self.ledger_net("5000"), 79500)

        # The same reviewed confirmation under a distinct request id, carrying the exact
        # acknowledgement, is still recognized as a replay of the recorded claim: it answers
        # from the stored batch, reports the claim's own request id, and posts nothing again.
        replay = self.confirm(movement, req, plan, request_id=uuid.uuid4(), closing_ack=True)
        self.assertTrue(replay.replayed)
        self.assertTrue(replay.reviewed_in_closing_balance)
        self.assertEqual(replay.batch_id, first.batch_id)
        self.assertEqual(replay.resolution_id, first.resolution_id)
        self.assertEqual(replay.expense_review_id, first.expense_review_id)
        self.assertEqual(replay.event_key, first.event_key)
        self.assertEqual(replay.posting_record_id, first.posting_record_id)
        self.assertEqual(replay.request_digest, claim.request_digest)
        self.assertEqual(replay.request_id, str(claim.request_id))
        self.assertEqual(self.counts(), before, "the recognized replay posted a second time")
        self.assertEqual(HistoricalExpenseBatchItem.objects.count(), before_items)
        self.assertEqual(PeriodImpact.objects.count(), before_impacts)
        self.assertEqual(EvidenceLink.objects.count(), before_evidence)
        self.assertEqual(self.ledger_net(self.bank_code), 100000)
        self.assertEqual(self.ledger_net("5000"), 79500)

    def test_the_day_before_the_closing_day_never_borrows_a_closing_day_posting(self):
        # Two movements on either side of the closing date are two reviewed plans with two
        # signatures and two batches: the reviewed inclusion of one never answers the other.
        self.checkpoint(self.bank)
        closing = self.movement(self.bank, -79500, on=ANCHOR, description="Closing day")
        closing_req = self.request(classification=EXPENSE_CLASS_BUSINESS,
                                   business_cents=79500, expense_ledger=self.category,
                                   capture_date=ANCHOR)
        closing_plan = self.preview(closing, closing_req)
        earlier = self.movement(self.bank, -79500, description="Day before")
        earlier_req = self.request(classification=EXPENSE_CLASS_BUSINESS,
                                   business_cents=79500, expense_ledger=self.category)
        earlier_plan = self.preview(earlier, earlier_req)
        self.assertNotEqual(closing_plan.signature, earlier_plan.signature)
        self.assertNotEqual(closing_plan.batch_key, earlier_plan.batch_key)
        self.assertNotEqual(closing_plan.closing_balance_acknowledgement,
                            earlier_plan.closing_balance_acknowledgement)
        closing_result = self.confirm(closing, closing_req, closing_plan, closing_ack=True)
        # The posting moved what the register sees, so the day-before plan is reviewed
        # afresh against what stands now - its own signature, never the closing day's.
        # What stands now includes the closing day's own reviewed event: same account, the
        # same exact gross, so the re-read plan names it as a competing recorded event the
        # owner must weigh before this seam may post a second purchase at that gross.
        earlier_plan = self.preview(earlier, earlier_req)
        self.assertNotEqual(earlier_plan.signature, closing_plan.signature)
        self.assertFalse(earlier_plan.ok)
        self.assertTrue(earlier_plan.review_required)
        candidate_keys = {candidate["event_key"] for candidate in earlier_plan.candidates
                          if candidate["compatible"]}
        closing_capture = ExpenseCapture.objects.get(pk=closing_result.capture_id)
        self.assertIn(closing_capture.derived_event_key, candidate_keys,
                      "the re-read day-before plan does not name the closing day's event")
        self.assertEqual(closing_result.event_key, closing_capture.derived_event_key)
        # Weighed against that distinct reviewed event, the day-before purchase posts as
        # its own second event, with its own acknowledgement of the candidate it lists.
        earlier_result = self.confirm(earlier, earlier_req, earlier_plan, ack=True)
        self.assertNotIn(earlier_result.event_key, candidate_keys)
        self.assertNotEqual(closing_result.event_key, earlier_result.event_key)
        self.assertNotEqual(closing_result.batch_id, earlier_result.batch_id)
        self.assertTrue(closing_result.reviewed_in_closing_balance)
        self.assertFalse(earlier_result.reviewed_in_closing_balance)
        # Both post, each with its own bridge, and the verified balance is still 100000.
        self.assertEqual(self.counts()["bridges"], 2)
        self.assertEqual(self.ledger_net(self.bank_code), 100000)
        self.assertEqual(self.ledger_net("5000"), 159000)


# ---------------------------------------------------------------------------
# Every route guard: its own reason, nothing written
# ---------------------------------------------------------------------------

class HistoricalExpenseRefusalTests(HistoricalExpenseTestBase):
    """Every route guard: each refusal names its own reason and writes nothing."""

    def test_a_stale_preview_is_refused_and_posts_nothing(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        plan = self.preview(movement, req)
        self.occurrence(movement)  # the accepted source rows this plan fingerprinted moved
        before = self.counts()
        with self.assertRaises(hx.HistoricalExpenseStalePreview) as refused:
            self.confirm(movement, req, plan)
        self.assertIn("no longer previews", str(refused.exception))
        self.assertEqual(self.counts(), before)

    def test_a_reused_request_id_carrying_different_facts_is_refused(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        plan = self.preview(movement, req)
        request_id = uuid.uuid4()
        self.confirm(movement, req, plan, request_id=request_id)
        before = self.counts()
        changed = self.request(classification=EXPENSE_CLASS_MIXED, business_cents=39750,
                               personal_cents=39750, expense_ledger=self.category)
        other_plan = self.preview(movement, changed)
        # The movement now carries one current claim, so a differently reviewed request is
        # reported against that claim instead of being offered as a second posting.
        self.assertFalse(other_plan.ok)
        self.assertTrue(any("already resolved" in item for item in other_plan.blocked))
        with self.assertRaises(hx.HistoricalExpenseReplayConflict) as refused:
            self.confirm(movement, changed, other_plan, request_id=request_id)
        self.assertIn("cannot mean two different", str(refused.exception))
        self.assertEqual(self.counts(), before)

    def test_a_competing_recorded_event_is_refused_without_the_acknowledgement(self):
        self.checkpoint(self.bank)
        # A separately recorded, already-posted purchase of the same gross on the same
        # account: relevant by exact amount, whatever its own recorded date.
        charge = self.charge(self.bank, 79500, on=FORWARD_DATE)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        plan = self.preview(movement, req)
        self.assertFalse(plan.ok)
        self.assertTrue(plan.review_required)
        self.assertTrue(any(candidate["compatible"] for candidate in plan.candidates))
        before = self.counts()
        with self.assertRaises(hx.HistoricalExpenseReviewRequired) as refused:
            self.confirm(movement, req, plan)
        self.assertIn("does not acknowledge", str(refused.exception))
        self.assertEqual(self.counts(), before)
        # An acknowledgement issued for a different candidate state is not accepted.
        with self.assertRaises(hx.HistoricalExpenseStalePreview):
            self.confirm(movement, req, plan, ack="0" * 64)
        self.assertEqual(self.counts(), before)
        # Weighed and acknowledged, the owner's second event posts; the first stands.
        result = self.confirm(movement, req, plan, ack=True)
        self.assertFalse(result.replayed)
        self.assertEqual(self.counts()["postings"], before["postings"] + 2)
        self.assertNotEqual(result.event_key, charge.derived_event_key)
        self.assertEqual(StatementMovementResolution.objects.count(), 1)

    def test_a_saved_capture_recording_a_different_purchase_is_refused(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        capture_expense(f"{sc.CAPTURE_TOKEN_PREFIX}-{movement.pk}", PRE_ANCHOR, 79500,
                        vendor="A different vendor",
                        business_purpose="Customer equipment", funding_account=self.bank)
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        before = self.counts()
        with self.assertRaises(hx.HistoricalExpenseCaptureConflict) as refused:
            self.preview(movement, req)
        self.assertIn("different facts", str(refused.exception))
        with self.assertRaises(hx.HistoricalExpenseCaptureConflict):
            hx.confirm_historical_expense(
                movement.pk, **req, request_id=uuid.uuid4(), actor="synthetic owner",
                reason="synthetic", expected_signature="0" * 64)
        self.assertEqual(self.counts(), before)

    def test_a_backfill_posting_failure_rolls_back_the_whole_unit(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        plan = self.preview(movement, req)
        before = self.counts()
        with mock.patch.object(cv, "record_backfill_batch",
                               side_effect=RuntimeError("simulated posting failure")):
            with self.assertRaises(RuntimeError):
                self.confirm(movement, req, plan)
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.ledger_net(self.bank_code), 100000)

    def test_a_failed_evidence_link_rolls_back_the_whole_unit(self):
        # A movement is never left claiming a posting whose statement rows were not
        # attached: the batch row, capture, review, event, bridge and claim unwind together.
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        plan = self.preview(movement, req)
        before = self.counts()
        with mock.patch.object(hx.posting, "link_evidence",
                               side_effect=RuntimeError("simulated evidence failure")):
            with self.assertRaises(RuntimeError):
                self.confirm(movement, req, plan)
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.ledger_net(self.bank_code), 100000)

    def test_a_movement_after_the_anchor_goes_to_the_forward_route(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, on=FORWARD_DATE,
                                 description="Current supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category, capture_date=FORWARD_DATE)
        plan = self.preview(movement, req)
        self.assertFalse(plan.ok)
        self.assertTrue(any("forward review path" in item for item in plan.blocked))
        before = self.counts()
        with self.assertRaises(hx.HistoricalExpenseNotHistorical):
            self.confirm(movement, req, plan)
        self.assertEqual(self.counts(), before)

    def test_a_movement_on_the_closing_day_is_not_a_refusal_but_a_question(self):
        # DEC-M6-ANCHOR-001: a verified statement closing balance covers the statement
        # through its closing date, so a purchase dated exactly on that date is history
        # only on the owner's reviewed decision that it is already inside the verified
        # closing position. The preview records that question instead of refusing the
        # date, and an unanswered row stays in Needs Review.
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, on=ANCHOR, description="Closing day")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category, capture_date=ANCHOR)
        plan = self.preview(movement, req)
        self.assertEqual(plan.blocked, (), "the closing day is no longer a blocked date")
        self.assertFalse(plan.ok, "an unanswered closing-balance question is not confirmable")
        self.assertIsNotNone(plan.closing_balance_review)
        before = self.counts()
        with self.assertRaises(hx.HistoricalExpenseClosingBalanceReviewRequired) as refused:
            self.confirm(movement, req, plan)
        self.assertIn("included in that verified closing position", str(refused.exception))
        self.assertIn("not inferred from the date", str(refused.exception))
        self.assertEqual(self.counts(), before)

    def test_a_closing_day_purchase_on_a_later_statement_is_withheld(self):
        # The reviewed purchase date equals the checkpoint's closing date, but the register row
        # is itself dated after it. A statement closing balance covers the statement through its
        # closing date (DEC-M6-ANCHOR-001), so the verified closing position at the anchor cannot
        # already contain a row this statement dates later: the mapped CSV date is not evidence
        # for the earlier position, the historical confirmation is withheld, and the row stays in
        # Needs Review even when the caller supplies the closing-balance acknowledgement.
        self.checkpoint(self.bank)                     # closes 2026-08-31
        statement_day = ANCHOR + timedelta(days=15)    # the next statement's own row date
        movement = self.movement(self.bank, -79500, on=statement_day,
                                 description="Closing-day purchase, later statement")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category, capture_date=ANCHOR)
        plan = self.preview(movement, req)
        self.assertFalse(plan.ok, "a mapped date the register row contradicts is not confirmable")
        self.assertTrue(any("not evidence for the earlier position" in item
                            for item in plan.blocked), plan.blocked)
        self.assertIsNone(plan.closing_balance_review,
                          "no inclusion question is asked of a row this statement dates later")
        before = self.counts()
        with self.assertRaises(hx.HistoricalExpenseNotHistorical) as refused:
            self.confirm(movement, req, plan, closing_ack=True)
        self.assertIn("answers a question this row's own date contradicts", str(refused.exception))
        self.assertEqual(self.counts(), before, "the withheld confirmation wrote something")
        self.assertEqual(self.ledger_net(self.bank_code), 100000)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        self.assertEqual(HistoricalExpenseBatchItem.objects.count(), 0)
        # Ordinary behavior stands: the same purchase date on a row this statement dates on the
        # closing day is still the reviewed question, and the owner's answer still posts it once
        # at that date with its same-date bridge.
        covered = self.movement(self.bank, -40000, on=ANCHOR, description="Closing day")
        covered_req = self.request(classification=EXPENSE_CLASS_BUSINESS,
                                   business_cents=40000, expense_ledger=self.category,
                                   capture_date=ANCHOR)
        covered_plan = self.preview(covered, covered_req)
        self.assertIsNotNone(covered_plan.closing_balance_review)
        covered_result = self.confirm(covered, covered_req, covered_plan, closing_ack=True)
        self.assertTrue(covered_result.reviewed_in_closing_balance)
        self.assertEqual(self.counts()["postings"], before["postings"] + 2)
        self.assertEqual(self.ledger_net(self.bank_code), 100000)
        self.assertEqual(self.ledger_net("5000"), 40000)

    def test_a_foreign_closing_balance_acknowledgement_is_refused_as_stale(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, on=ANCHOR, description="Closing day")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category, capture_date=ANCHOR)
        plan = self.preview(movement, req)
        before = self.counts()
        with self.assertRaises(hx.HistoricalExpenseStalePreview):
            self.confirm(movement, req, plan, closing_ack="f" * 64)
        self.assertEqual(self.counts(), before)

    def test_a_closing_balance_acknowledgement_from_another_preview_is_refused(self):
        # A row dated strictly before the closing day asks no closing-balance question. An
        # acknowledgement issued for a different preview - another movement's answer to the
        # closing-day question - is recognizably foreign here, so it is refused rather than
        # quietly taken as a review.
        self.checkpoint(self.bank)
        closing = self.movement(self.bank, -40000, on=ANCHOR, description="Closing day")
        closing_req = self.request(classification=EXPENSE_CLASS_BUSINESS,
                                   business_cents=40000, expense_ledger=self.category,
                                   capture_date=ANCHOR)
        closing_plan = self.preview(closing, closing_req)
        self.assertIsNotNone(closing_plan.closing_balance_review)

        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        plan = self.preview(movement, req)
        self.assertIsNone(plan.closing_balance_review)
        self.assertTrue(plan.ok, plan.blocked)
        self.assertNotEqual(plan.closing_balance_acknowledgement,
                            closing_plan.closing_balance_acknowledgement)
        before = self.counts()
        with self.assertRaises(hx.HistoricalExpenseStalePreview) as refused:
            self.confirm(movement, req, plan,
                         closing_ack=closing_plan.closing_balance_acknowledgement)
        self.assertIn("asks no closing-balance question at all", str(refused.exception))
        self.assertEqual(self.counts(), before)
        with self.assertRaises(hx.HistoricalExpenseStalePreview):
            self.confirm(movement, req, plan, closing_ack="e" * 64)
        self.assertEqual(self.counts(), before)
        # The token this preview itself issues answers a question it never asked, so
        # carrying it changes nothing: the reviewed question, not a token, is what makes a
        # posting a closing-balance inclusion.
        result = self.confirm(movement, req, plan,
                              closing_ack=plan.closing_balance_acknowledgement)
        self.assertFalse(result.reviewed_in_closing_balance)
        self.assertNotIn(hx.CLOSING_BALANCE_EVIDENCE_KIND,
                         [ref["kind"] for ref in PostingRecord.objects.get(
                             pk=result.posting_record_id).evidence_refs])
        self.assertFalse(HistoricalExpenseBatchItem.objects.get(
            batch_id=result.batch_id, movement=movement).reviewed_in_closing_balance)

    def test_a_movement_on_personal_funding_is_refused(self):
        self.checkpoint(self.personal_card, balance=0)
        movement = self.movement(self.personal_card, 3000, description="Groceries")
        req = self.request(classification=EXPENSE_CLASS_PERSONAL, business_cents=0,
                           personal_cents=3000, expense_ledger=None)
        plan = self.preview(movement, req)
        self.assertFalse(plan.ok)
        self.assertTrue(any("personal-ownership" in item for item in plan.blocked))
        before = self.counts()
        with self.assertRaises(hx.HistoricalExpenseNotHistorical):
            self.confirm(movement, req, plan)
        self.assertEqual(self.counts(), before)

    def test_a_movement_without_a_verified_checkpoint_is_refused(self):
        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        plan = self.preview(movement, req)
        self.assertFalse(plan.ok)
        self.assertTrue(any("no verified opening checkpoint" in item for item in plan.blocked))
        self.assertIsNone(plan.bridge)
        before = self.counts()
        with self.assertRaises(hx.HistoricalExpenseBlocked) as refused:
            self.confirm(movement, req, plan)
        self.assertIn("Record the account's opening position first", str(refused.exception))
        self.assertEqual(self.counts(), before)

    def test_a_movement_inside_a_locked_range_is_refused_never_adjusted(self):
        self.checkpoint(self.bank)
        self.reconcile(self.bank, RECONCILIATION_LOCKED)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        plan = self.preview(movement, req)
        self.assertFalse(plan.ok)
        self.assertTrue(any("M4-PERIOD-001" in item for item in plan.blocked))
        before = self.counts()
        with self.assertRaises(hx.HistoricalExpenseBlocked) as refused:
            self.confirm(movement, req, plan)
        self.assertIn("locked period is never mutated", str(refused.exception))
        self.assertEqual(self.counts(), before)

    def test_a_closing_day_posting_inside_a_locked_range_is_refused_never_adjusted(self):
        # The reviewed closing-balance route does not open an exception through a formally
        # locked period either: the closing day is a date like any other for that guard.
        self.checkpoint(self.bank)
        self.reconcile(self.bank, RECONCILIATION_LOCKED)  # 2026-08-01 through 2026-08-31
        movement = self.movement(self.bank, -79500, on=ANCHOR, description="Closing day")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category, capture_date=ANCHOR)
        plan = self.preview(movement, req)
        self.assertIsNotNone(plan.closing_balance_review)
        self.assertFalse(plan.ok)
        self.assertTrue(any("M4-PERIOD-001" in item for item in plan.blocked))
        before = self.counts()
        with self.assertRaises(hx.HistoricalExpenseBlocked) as refused:
            self.confirm(movement, req, plan, closing_ack=True)
        self.assertIn("locked period is never mutated", str(refused.exception))
        self.assertEqual(self.counts(), before)
        self.assertEqual(HistoricalExpenseBatchItem.objects.count(), 0)

    def test_a_reconciled_range_that_is_not_locked_does_not_block_the_bridge(self):
        self.checkpoint(self.bank)
        self.reconcile(self.bank, RECONCILIATION_RECONCILED)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        plan = self.preview(movement, req)
        self.assertTrue(plan.ok)
        self.assertTrue(plan.reconciliations)
        self.confirm(movement, req, plan)
        self.assertEqual(self.ledger_net(self.bank_code), 100000)

    def test_a_movement_that_is_not_spending_in_its_own_account_is_refused(self):
        self.checkpoint(self.bank)
        self.checkpoint(self.card, balance=0)
        arriving_cash = self.movement(self.bank, 4000, description="Client payment")
        card_payment = self.movement(self.card, -4000, description="Card payment")
        for movement, req in (
            (arriving_cash, self.request(classification=EXPENSE_CLASS_BUSINESS,
                                         business_cents=4000, expense_ledger=self.category)),
            (card_payment, self.request(classification=EXPENSE_CLASS_BUSINESS,
                                        business_cents=4000, expense_ledger=self.category)),
        ):
            plan = self.preview(movement, req)
            self.assertFalse(plan.ok)
            self.assertEqual(plan.lines, ())
            before = self.counts()
            with self.assertRaises(hx.HistoricalExpenseNotExpense):
                self.confirm(movement, req, plan)
            self.assertEqual(self.counts(), before)

    def test_a_movement_that_already_has_a_claim_is_refused(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        self.claim_elsewhere(movement)
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        plan = self.preview(movement, req)
        self.assertFalse(plan.ok)
        self.assertTrue(any("already resolved" in item for item in plan.blocked))
        before = self.counts()
        with self.assertRaises(hx.HistoricalExpenseBlocked):
            self.confirm(movement, req, plan)
        self.assertEqual(self.counts(), before)

    def test_an_event_already_claimed_by_another_movement_is_refused(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        other = self.movement(self.bank, -79500, on=OTHER_PRE_ANCHOR,
                              description="Other register row")
        # The capture this movement's own token names was already confirmed against a
        # different register row: one event cannot settle two movements.
        capture_expense(f"{sc.CAPTURE_TOKEN_PREFIX}-{movement.pk}", PRE_ANCHOR, 79500,
                        vendor="Old supplier", business_purpose="Customer equipment",
                        funding_account=self.bank)
        capture = ExpenseCapture.objects.get(
            capture_token=f"{sc.CAPTURE_TOKEN_PREFIX}-{movement.pk}")
        record = posting.post_event(
            event_key=capture.derived_event_key, revision=1, currency=CURRENCY_USD,
            economic_date=PRE_ANCHOR, actor="synthetic owner", reason="synthetic",
            lines=[{"account_id": self.category.pk, "direction": JOURNAL_DIRECTION_DEBIT,
                    "amount_cents": 79500, "currency": CURRENCY_USD, "memo": "expense"},
                   {"account_id": LedgerAccount.objects.get(
                       code=self.bank_code).pk, "direction": JOURNAL_DIRECTION_CREDIT,
                    "amount_cents": 79500, "currency": CURRENCY_USD, "memo": "funding"}],
            source_refs=[{"kind": "synthetic", "ref": "other-movement"}],
            entry_type=JOURNAL_ENTRY_NORMAL, confirmed=True)
        StatementMovementResolution.objects.create(
            movement=other, kind=MOVEMENT_RESOLUTION_EXISTING,
            side=RESOLUTION_SIDE_SINGLE, event_key=capture.derived_event_key,
            revision=1, posting_id=record.posting_record_id, request_id=uuid.uuid4(),
            actor="synthetic owner", reason="synthetic prior claim",
            preview_digest="0" * 64, request_digest="0" * 64, facts_digest="0" * 64)
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        plan = self.preview(movement, req)
        self.assertFalse(plan.ok)
        self.assertTrue(any("a different register movement" in item
                            for item in plan.blocked))
        before = self.counts()
        with self.assertRaises(hx.HistoricalExpenseBlocked):
            self.confirm(movement, req, plan)
        self.assertEqual(self.counts(), before)

    def test_a_funding_account_without_a_chart_link_is_reported_never_relinked(self):
        self.checkpoint(self.bank)
        account = self.new_account("Later checking")
        movement = self.movement(account, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        before = self.counts()
        plan = self.preview(movement, req)
        self.assertFalse(plan.ok)
        self.assertTrue(any("no linked ledger account" in item for item in plan.blocked))
        self.assertEqual(self.counts(), before, "the preview created a chart row")
        self.assertFalse(LedgerAccount.objects.filter(code=f"FA-{account.pk}").exists())
        with self.assertRaises(hx.HistoricalExpenseBlocked):
            self.confirm(movement, req, plan)
        self.assertEqual(self.counts(), before)
        self.assertFalse(LedgerAccount.objects.filter(code=f"FA-{account.pk}").exists())

    def test_a_split_that_does_not_match_the_register_row_is_refused(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        with self.assertRaises(hx.HistoricalExpenseRequestError) as refused:
            self.preview(movement, self.request(classification=EXPENSE_CLASS_BUSINESS,
                                                 business_cents=79000,
                                                 expense_ledger=self.category))
        self.assertIn("does not match", str(refused.exception))
        self.assertEqual(self.counts()["postings"], 1)  # only the checkpoint posting

    def test_no_caller_supplies_the_journal_the_event_key_or_the_anchor(self):
        # The posting identity is derived server-side. No public entry point takes a
        # journal line set, an event key, a revision, a batch key or anchor facts.
        forbidden = {"lines", "line", "event_key", "revision", "batch_key", "anchor",
                     "anchor_date", "anchor_balance_cents", "anchor_revision", "journal",
                     "entry_type", "account_id", "ledger_account_id", "digest",
                     "signature", "bridge"}
        for func in (hx.prepare_historical_expense_review, hx.confirm_historical_expense):
            params = set(inspect.signature(func).parameters)
            self.assertFalse(params & forbidden,
                             f"{func.__name__} takes {sorted(params & forbidden)}")
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        # A malformed signature or a nonexistent category is a bad request, not a guess.
        with self.assertRaises(hx.HistoricalExpenseRequestError):
            hx.confirm_historical_expense(
                movement.pk, **req, request_id=uuid.uuid4(), actor="synthetic owner",
                reason="synthetic", expected_signature="not-a-digest")
        bad = dict(req, expense_ledger_id=self.draws.pk)
        plan = hx.prepare_historical_expense_review(movement.pk, **bad)
        self.assertFalse(plan.ok)
        before = self.counts()
        with self.assertRaises(hx.HistoricalExpenseBlocked):
            hx.confirm_historical_expense(
                movement.pk, **bad, request_id=uuid.uuid4(), actor="synthetic owner",
                reason="synthetic", expected_signature=plan.signature)


# ---------------------------------------------------------------------------
# The durable batch item and the period consequence (M6-004 remediation)
# ---------------------------------------------------------------------------

class HistoricalExpenseBatchItemTests(HistoricalExpenseTestBase):
    """What an independent review found missing: a confirmed historical expense must
    leave a durable item row naming exactly what its batch posted, and every
    reconciled period that posting landed on must say it needs rechecking."""

    def confirmed_cash_purchase(self):
        """One reviewed pre-anchor cash purchase, confirmed once against a verified
        checkpoint, returned with the facts a test needs to check its lineage."""
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        plan = self.preview(movement, req)
        self.assertTrue(plan.ok, plan.blocked)
        return movement, req, plan, self.confirm(movement, req, plan)

    def confirmed_closing_day_purchase(self):
        """One reviewed purchase dated exactly on the checkpoint's closing date, confirmed
        with the closing-balance decision DEC-M6-ANCHOR-001 asks for."""
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, on=ANCHOR, description="Closing day")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category, capture_date=ANCHOR)
        plan = self.preview(movement, req)
        self.assertIsNotNone(plan.closing_balance_review)
        return movement, req, plan, self.confirm(movement, req, plan, closing_ack=True)

    def impacts(self):
        """The ``PeriodImpact`` rows this seam records. The opening checkpoint has an
        impact of its own, recorded by the cutover command under a different strategy,
        so this read names only what a historical-expense confirmation writes."""
        return list(PeriodImpact.objects.filter(
            strategy__in=(hx.IMPACT_STRATEGY, hx.BRIDGE_IMPACT_STRATEGY)
        ).order_by("event_key", "revision"))

    def test_confirmation_writes_one_durable_item_naming_the_exact_chain(self):
        movement, req, plan, result = self.confirmed_cash_purchase()
        items = list(HistoricalExpenseBatchItem.objects.filter(batch__account=self.bank))
        self.assertEqual(len(items), 1, "the batch was confirmed without a durable item row")
        item = items[0]
        # The source it reviewed, the review it produced and the event it derived.
        self.assertEqual(item.batch_id, result.batch_id)
        self.assertEqual(item.batch.batch_key, result.batch_key)
        self.assertEqual(item.movement_id, movement.pk)
        self.assertEqual(item.expense_review_id, result.expense_review_id)
        self.assertEqual(item.expense_review.capture_id, result.capture_id)
        self.assertEqual(item.event_key, result.event_key)
        # The event identity is the register-derived capture identity, never a name
        # a caller supplied.
        self.assertEqual(item.event_key, f"evt-expense-{result.capture_id}")
        self.assertEqual(item.economic_date, PRE_ANCHOR)
        self.assertEqual(item.currency, CURRENCY_USD)
        # The exact entries this confirmation posted - not copies, not the preview's.
        self.assertEqual(item.entry_id, PostingRecord.objects.get(
            event_key=result.event_key, revision=result.revision).entry_id)
        self.assertEqual(item.bridge_entry_id, result.bridge_entry_id)
        self.assertEqual(item.entry.entry_type, JOURNAL_ENTRY_NORMAL)
        self.assertEqual(item.bridge_entry.entry_type, JOURNAL_ENTRY_BRIDGE)
        self.assertEqual(self.entry_lines(item.entry_id), self.preview_lines(plan))
        self.assertEqual(self.entry_lines(item.bridge_entry_id), self.bridge_lines(plan))
        # The review and the batch each read their own counterpart back.
        self.assertEqual(item.expense_review.backfill_expense_item, item)
        self.assertEqual(list(item.batch.expense_items.all()), [item])
        self.assertEqual(list(item.batch.items.all()), [])
        self.assertEqual(
            list(HistoricalBatchItem.objects.filter(batch__account=self.bank)), [])

    def test_the_item_records_the_reviewed_gross_even_when_the_split_posts_a_draw(self):
        # The item row is keyed on what the owner reviewed, not on one journal line.
        self.checkpoint(self.card, balance=0)
        movement = self.movement(self.card, 10000, description="Copier rental")
        req = self.request(classification=EXPENSE_CLASS_MIXED, business_cents=6000,
                           personal_cents=4000, expense_ledger=self.category,
                           vendor="Copier rental")
        plan = self.preview(movement, req)
        result = self.confirm(movement, req, plan)
        item = HistoricalExpenseBatchItem.objects.get(batch__account=self.card)
        self.assertEqual(item.amount_cents, 10000)
        self.assertEqual(item.expense_review.business_cents, 6000)
        self.assertEqual(item.expense_review.personal_cents, 4000)
        self.assertEqual(item.economic_date, PRE_ANCHOR)
        self.assertEqual(item.entry_id, PostingRecord.objects.get(
            event_key=result.event_key, revision=result.revision).entry_id)
        self.assertIn(("3200", JOURNAL_DIRECTION_DEBIT, 4000),
                      self.entry_lines(item.entry_id))

    def test_no_confirmed_batch_of_this_account_exists_without_an_item_row(self):
        movement, req, plan, result = self.confirmed_cash_purchase()
        batches = list(HistoricalBackfillBatch.objects.filter(account=self.bank))
        self.assertEqual(len(batches), 1)
        for batch in batches:
            self.assertTrue(
                batch.items.exists() or batch.expense_items.exists(),
                f"batch {batch.batch_key} was confirmed with no durable item row")

    def test_a_late_failure_rolls_back_the_item_and_the_period_marks(self):
        self.checkpoint(self.bank)
        self.reconcile(self.bank, RECONCILIATION_RECONCILED)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        plan = self.preview(movement, req)
        before = self.counts()
        before_periods = [(row.pk, row.status, row.prior_review)
                          for row in StatementReconciliation.objects.all()]
        with mock.patch.object(hx.corrections, "_record_impact",
                               side_effect=RuntimeError("synthetic late failure")):
            with self.assertRaises(RuntimeError):
                self.confirm(movement, req, plan)
        self.assertEqual(self.counts(), before)
        self.assertEqual(HistoricalExpenseBatchItem.objects.count(), 0)
        self.assertEqual(self.impacts(), [])
        self.assertEqual([(row.pk, row.status, row.prior_review)
                          for row in StatementReconciliation.objects.all()],
                         before_periods)

    def test_confirmation_moves_an_affected_reconciled_period_to_needs_recheck(self):
        self.checkpoint(self.bank)
        affected = self.reconcile(self.bank, RECONCILIATION_RECONCILED)
        untouched = self.reconcile(self.bank, RECONCILIATION_RECONCILED,
                                   start=date(2026, 7, 1), end=date(2026, 7, 31))
        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        plan = self.preview(movement, req)
        self.assertTrue(plan.ok, plan.blocked)
        self.assertEqual({item["id"] for item in plan.reconciliations}, {affected.pk},
                         "the preview named the wrong reconciliation range")
        self.confirm(movement, req, plan)
        affected.refresh_from_db()
        untouched.refresh_from_db()
        # The range the event date and the bridge date land on now awaits a recheck.
        self.assertEqual(affected.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(affected.prior_review["status"], RECONCILIATION_RECONCILED)
        self.assertEqual(affected.prior_review["reviewed_by"], "synthetic owner")
        self.assertEqual(affected.prior_review["note"], "synthetic prior review")
        self.assertIsNone(affected.reviewed_at, "a Needs Recheck range keeps its old review stamp")
        # A range this posting does not touch is left exactly as it was reviewed.
        self.assertEqual(untouched.status, RECONCILIATION_RECONCILED)
        self.assertEqual(untouched.prior_review, {})

    def test_confirmation_records_one_period_impact_per_posting_it_produced(self):
        self.checkpoint(self.bank)
        self.reconcile(self.bank, RECONCILIATION_RECONCILED)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        plan = self.preview(movement, req)
        result = self.confirm(movement, req, plan)
        impacts = self.impacts()
        self.assertEqual(len(impacts), 2, "one impact for the event and one for its bridge")
        event_impact = next(i for i in impacts if i.event_key == result.event_key)
        bridge_impact = next(i for i in impacts if i.event_key == result.bridge_event_key)
        self.assertEqual(event_impact.revision, result.revision)
        self.assertEqual(event_impact.strategy, hx.IMPACT_STRATEGY)
        self.assertEqual(event_impact.actor, "synthetic owner")
        self.assertEqual(event_impact.date_from, PRE_ANCHOR)
        self.assertEqual(event_impact.date_to, PRE_ANCHOR)
        self.assertEqual(event_impact.account_codes, sorted(["5000", self.bank_code]))
        self.assertEqual(bridge_impact.revision, 1)
        self.assertEqual(bridge_impact.strategy, hx.BRIDGE_IMPACT_STRATEGY)
        self.assertEqual(bridge_impact.date_from, ANCHOR)
        self.assertEqual(bridge_impact.date_to, ANCHOR)
        self.assertEqual(bridge_impact.account_codes, sorted(["3000", self.bank_code]))
        self.assertEqual(event_impact.reason, bridge_impact.reason)

    def test_a_closing_day_item_records_the_decision_and_the_event_names_it(self):
        # The reviewed inclusion is durable evidence, not a fact a later reader infers:
        # the batch item stores the decision with the exact acknowledgement that carried it,
        # and the posting's own lineage names the checkpoint it was weighed against.
        movement, req, plan, result = self.confirmed_closing_day_purchase()
        item = HistoricalExpenseBatchItem.objects.get(
            batch_id=result.batch_id, movement=movement)
        self.assertTrue(item.reviewed_in_closing_balance)
        self.assertEqual(item.closing_balance_acknowledgement,
                         plan.closing_balance_acknowledgement)
        self.assertEqual(item.economic_date, ANCHOR)
        self.assertEqual(item.amount_cents, 79500)
        self.assertTrue(result.reviewed_in_closing_balance)
        self.assertEqual(
            {(ref["kind"], ref["ref"]) for ref in PostingRecord.objects.get(
                pk=result.posting_record_id).evidence_refs},
            {("csv_row", str(movement.original_row_id)),
             (hx.EVENT_SOURCE_KIND, plan.batch_key),
             (hx.CLOSING_BALANCE_EVIDENCE_KIND,
              f"checkpoint-revision-{plan.closing_balance_review['checkpoint_revision']}"
              f"@{ANCHOR.isoformat()}")})
        # The bridge names the event it offsets, exactly as any other backfill bridge does.
        self.assertEqual([(ref["kind"], ref["ref"]) for ref in PostingRecord.objects.get(
            event_key=result.bridge_event_key, revision=1).evidence_refs],
            [(cv.BRIDGE_LINK_KIND, result.event_key)])

    def test_a_pre_closing_day_item_records_no_closing_balance_decision(self):
        # A row dated strictly before the closing date was never asked the question, so it
        # records no answer: the marker and the acknowledgement stay empty, and the posting
        # carries no closing-balance evidence link.
        movement, req, plan, result = self.confirmed_cash_purchase()
        item = HistoricalExpenseBatchItem.objects.get(
            batch_id=result.batch_id, movement=movement)
        self.assertIsNone(plan.closing_balance_review)
        self.assertFalse(item.reviewed_in_closing_balance)
        self.assertEqual(item.closing_balance_acknowledgement, "")
        self.assertFalse(result.reviewed_in_closing_balance)
        self.assertNotIn(hx.CLOSING_BALANCE_EVIDENCE_KIND,
                         [ref["kind"] for ref in PostingRecord.objects.get(
                             pk=result.posting_record_id).evidence_refs])

    def test_a_closing_day_posting_marks_the_period_it_lands_on_with_both_impacts(self):
        # Event and bridge both stand on the closing date, so the reconciled range that
        # ends there moves to Needs Recheck and each posting records its own impact.
        self.checkpoint(self.bank)
        period = self.reconcile(self.bank, RECONCILIATION_RECONCILED)  # ends on ANCHOR
        movement, req, plan, result = self.confirmed_closing_day_purchase()
        period.refresh_from_db()
        self.assertEqual(period.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(period.prior_review["status"], RECONCILIATION_RECONCILED)
        self.assertEqual(period.prior_review["reviewed_by"], "synthetic owner")
        impacts = self.impacts()
        self.assertEqual(len(impacts), 2, "one impact for the event and one for its bridge")
        event_impact = next(i for i in impacts if i.event_key == result.event_key)
        bridge_impact = next(i for i in impacts if i.event_key == result.bridge_event_key)
        self.assertEqual(event_impact.strategy, hx.IMPACT_STRATEGY)
        self.assertEqual(bridge_impact.strategy, hx.BRIDGE_IMPACT_STRATEGY)
        for impact in (event_impact, bridge_impact):
            self.assertEqual(impact.date_from, ANCHOR)
            self.assertEqual(impact.date_to, ANCHOR)
        self.assertEqual(event_impact.account_codes, sorted(["5000", self.bank_code]))
        self.assertEqual(bridge_impact.account_codes, sorted(["3000", self.bank_code]))

    def test_a_replayed_confirmation_adds_no_item_no_impact_and_no_second_mark(self):
        self.checkpoint(self.bank)
        period = self.reconcile(self.bank, RECONCILIATION_RECONCILED)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        plan = self.preview(movement, req)
        request_id = uuid.uuid4()
        first = self.confirm(movement, req, plan, request_id=request_id)
        self.assertEqual(first.replayed, False)
        period.refresh_from_db()
        prior_review = period.prior_review
        middle = self.counts()
        middle_items = HistoricalExpenseBatchItem.objects.count()
        middle_impacts = len(self.impacts())
        replayed = self.confirm(movement, req, plan, request_id=request_id)
        self.assertTrue(replayed.replayed)
        self.assertEqual(self.counts(), middle)
        self.assertEqual(HistoricalExpenseBatchItem.objects.count(), middle_items)
        self.assertEqual(len(self.impacts()), middle_impacts)
        period.refresh_from_db()
        self.assertEqual(period.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(period.prior_review, prior_review,
                         "a replay rewrote the Needs Recheck review it found")

    def test_an_identical_confirmation_under_a_new_request_id_adds_no_item_or_impact(self):
        self.checkpoint(self.bank)
        self.reconcile(self.bank, RECONCILIATION_RECONCILED)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        plan = self.preview(movement, req)
        first = self.confirm(movement, req, plan)
        middle_items = HistoricalExpenseBatchItem.objects.count()
        middle_impacts = len(self.impacts())
        middle = self.counts()
        again = self.confirm(movement, req, plan)
        self.assertTrue(again.replayed)
        self.assertEqual(again.batch_key, first.batch_key)
        self.assertEqual(self.counts(), middle)
        self.assertEqual(HistoricalExpenseBatchItem.objects.count(), middle_items)
        self.assertEqual(len(self.impacts()), middle_impacts)

    # --- the in-transaction locked-period backstop --------------------------------

    def test_a_locked_range_found_inside_the_transaction_refuses_before_marking(self):
        # The preview stage already refuses a locked range; this is the same rule
        # inside the write, where a lock committed after the preview must still block.
        self.checkpoint(self.bank)
        reconciled = self.reconcile(self.bank, RECONCILIATION_RECONCILED)
        locked = self.reconcile(self.bank, RECONCILIATION_LOCKED)
        state = {"reconciliations": [{"id": reconciled.pk}, {"id": locked.pk}],
                 "lines": [{"code": "5000"}, {"code": self.bank_code}],
                 "bridge": {"lines": [{"code": "3000"}, {"code": self.bank_code}]}}
        event_result = SimpleNamespace(
            event_key="synthetic-historical-event", revision=1,
            bridge_event_key="synthetic-historical-event::bridge", bridge_entry_id=1)
        before = self.counts()
        with self.assertRaises(hx.HistoricalExpenseBlocked) as refused:
            hx._mark_affected_periods(state, event_result, capture_date=PRE_ANCHOR,
                                      anchor=ANCHOR, actor="synthetic owner",
                                      reason="synthetic")
        self.assertIn("rolled back", str(refused.exception))
        reconciled.refresh_from_db()
        self.assertEqual(reconciled.status, RECONCILIATION_RECONCILED,
                         "a blocked confirmation still marked a reconciled range")
        self.assertEqual(self.impacts(), [])
        self.assertEqual(self.counts(), before)

    def test_a_posting_with_no_bridge_records_only_the_event_impact(self):
        # record_backfill_batch posts a bridge only when the funding ledger net is
        # non-zero; the impact follows the posting that actually happened.
        self.checkpoint(self.bank)
        self.reconcile(self.bank, RECONCILIATION_RECONCILED)
        state = {"reconciliations": [{"id": StatementReconciliation.objects.get().pk}],
                 "lines": [{"code": "5000"}, {"code": self.bank_code}], "bridge": None}
        event_result = SimpleNamespace(
            event_key="synthetic-no-bridge-event", revision=1,
            bridge_event_key="synthetic-no-bridge-event::bridge", bridge_entry_id=None)
        before = self.counts()
        hx._mark_affected_periods(state, event_result, capture_date=PRE_ANCHOR,
                                  anchor=ANCHOR, actor="synthetic owner",
                                  reason="synthetic")
        impacts = self.impacts()
        self.assertEqual([i.event_key for i in impacts], ["synthetic-no-bridge-event"])
        self.assertEqual(impacts[0].strategy, hx.IMPACT_STRATEGY)
        self.assertEqual(StatementReconciliation.objects.get().status,
                         RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(self.counts(), before)


# ---------------------------------------------------------------------------
# Reanchoring past a reviewed closing-day posting (DEC-M6-ANCHOR-001)
# ---------------------------------------------------------------------------

class HistoricalExpenseClosingDayReanchorTests(HistoricalExpenseTestBase):
    """A reviewed closing-day posting stays behind a later checkpoint.

    A statement closing balance covers the statement through its closing date, and the next
    statement begins the day after it. So when the checkpoint moves forward, the closing-day
    event and its same-date bridge both stand behind the new anchor: they net to zero there,
    the bridge keeps the newly verified balance truthful, and the reanchor leaves that bridge
    in place instead of removing it (which would drop the expense out of the balance) or
    relocating it (which would date an offset the owner never verified)."""

    NEW_ANCHOR = date(2026, 9, 30)
    NEW_BALANCE = 120000

    def reanchor(self):
        return cv.reanchor(
            account=self.bank, new_anchor_date=self.NEW_ANCHOR,
            new_closing_balance_cents=self.NEW_BALANCE, reviewer="synthetic owner",
            reason="reanchor to a verified September 30 balance",
            source_ref={"kind": "statement", "ref": "stmt-m6004-reanchor"})

    def confirmed_closing_day_purchase(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, on=ANCHOR, description="Closing day")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category, capture_date=ANCHOR)
        plan = self.preview(movement, req)
        self.assertIsNotNone(plan.closing_balance_review)
        return movement, req, plan, self.confirm(movement, req, plan, closing_ack=True)

    def test_a_closing_day_bridge_stands_behind_the_later_checkpoint(self):
        movement, req, plan, result = self.confirmed_closing_day_purchase()
        bridge_entry = JournalEntry.objects.get(pk=result.bridge_entry_id)
        before = self.counts()

        self.reanchor()

        # Nothing reverses the bridge and nothing is relocated: it is still the only bridge
        # on this account, still dated on the closing day it was verified against.
        bridge_entry.refresh_from_db()
        self.assertEqual(bridge_entry.entry_type, JOURNAL_ENTRY_BRIDGE)
        self.assertEqual(bridge_entry.economic_date, ANCHOR)
        self.assertFalse(JournalEntry.objects.filter(
            reverses_id=bridge_entry.pk, entry_type=JOURNAL_ENTRY_REVERSAL).exists())
        # No reversal names this bridge as what it offsets: a relocated bridge would post a
        # reversal whose source refs carry the bridge link, so scan those refs in Python.
        self.assertFalse(any(
            cv.BRIDGE_LINK_KIND in [ref.get("kind") for ref in (entry.source_refs or [])]
            for entry in JournalEntry.objects.filter(entry_type=JOURNAL_ENTRY_REVERSAL)))
        self.assertEqual(JournalEntry.objects.filter(
            entry_type=JOURNAL_ENTRY_BRIDGE).count(), 1)
        # The new verified balance is reproduced exactly, and the closing-day expense stands
        # once, never reposted as forward activity.
        self.assertEqual(self.ledger_net(self.bank_code), self.NEW_BALANCE)
        self.assertEqual(self.ledger_net("5000"), 79500)
        opening = PostingRecord.objects.filter(
            event_key=cv._opening_event_key(self.bank)).order_by("revision")
        # The auditable path the reanchor takes (``ledger_cutover.reanchor`` ->
        # ``ledger_corrections.reverse_and_replace``): the verified August opening, its
        # explicit reversal, and the linked ``correction`` revision carrying the new
        # September balance at the next revision of the same opening event.
        self.assertEqual([record.revision for record in opening], [1, 2, 3])
        self.assertEqual(JournalEntry.objects.get(
            pk=opening[1].entry_id).entry_type, JOURNAL_ENTRY_REVERSAL)
        replacement = JournalEntry.objects.get(pk=opening[2].entry_id)
        self.assertEqual(replacement.entry_type, JOURNAL_ENTRY_CORRECTION)
        self.assertEqual(replacement.economic_date, self.NEW_ANCHOR)
        self.assertEqual(replacement.replaces_id, opening[0].entry_id)
        # The reviewed closing-day posting itself was never rewritten by the reanchor.
        self.assertEqual(PostingRecord.objects.filter(
            event_key=result.event_key).count(), 1)
        self.assertEqual(JournalEntry.objects.get(
            pk=PostingRecord.objects.get(pk=result.posting_record_id).entry_id
        ).economic_date, ANCHOR)
        # The batch item still records the reviewed inclusion it was confirmed with.
        item = HistoricalExpenseBatchItem.objects.get(
            batch_id=result.batch_id, movement=movement)
        self.assertTrue(item.reviewed_in_closing_balance)
        self.assertGreater(self.counts()["entries"], before["entries"],
                           "the reanchor posted nothing")

    def test_the_same_reanchor_repeated_posts_nothing_new_and_keeps_the_bridge(self):
        movement, req, plan, result = self.confirmed_closing_day_purchase()
        self.reanchor()
        before = self.counts()
        self.reanchor()
        self.assertEqual(self.counts(), before, "a repeated reanchor posted again")
        self.assertEqual(self.ledger_net(self.bank_code), self.NEW_BALANCE)
        self.assertEqual(self.ledger_net("5000"), 79500)
        self.assertEqual(JournalEntry.objects.filter(
            entry_type=JOURNAL_ENTRY_BRIDGE).count(), 1)
        self.assertFalse(JournalEntry.objects.filter(
            reverses_id=result.bridge_entry_id,
            entry_type=JOURNAL_ENTRY_REVERSAL).exists())


# ---------------------------------------------------------------------------
# Reanchoring to a verified closing date exactly equal to a pre-anchor expense
# (DEC-M6-ANCHOR-001): the bridge disposition seam refuses, and nothing posts
# ---------------------------------------------------------------------------

class HistoricalExpenseAnchorEqualExpenseDateReanchorTests(HistoricalExpenseTestBase):
    """A reviewed pre-anchor expense reanchored to a closing date equal to its own date.

    The expense stands before the original anchor (PRE_ANCHOR on 2026-08-15, behind the
    ANCHOR on 2026-08-31) with its balance-only bridge at the anchor keeping the verified
    checkpoint balance truthful. Reanchoring to a newly verified statement closing date
    exactly equal to the expense date (2026-08-15) cannot be decided from that date. A
    statement closing balance covers through its closing date (DEC-M6-ANCHOR-001), but this
    is a *different* verified statement, and nothing recorded says whether it already
    reflected the expense: removing the bridge would double-count the expense if the new
    statement included it, and leaving the bridge standing would hold the new verified
    balance short of a movement the ledger already shows. A date match alone establishes
    neither, so ``_bridge_dispositions`` refuses the exact-date case with ``CutoverError``
    before the reanchor writes anything. This test expects that refusal and checks that the
    account balance, the verified checkpoint, the reviewed event and the bridge all stay
    exactly as they were, until the owner records the inclusion explicitly."""

    NEW_ANCHOR = PRE_ANCHOR          # exactly equal to the expense's own economic date
    NEW_BALANCE = 120000             # the newly verified closing balance the owner read off

    def test_reanchor_to_the_expense_date_refuses_and_leaves_the_verified_book_standing(self):
        # A reviewed pre-anchor expense, dated strictly before the existing anchor.
        self.checkpoint(self.bank)                                   # ANCHOR 2026-08-31, 100000
        movement = self.movement(self.bank, -79500, on=PRE_ANCHOR, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category, capture_date=PRE_ANCHOR)
        plan = self.preview(movement, req)
        # A pre-anchor row is not a checkpoint-day row: no closing-balance decision is asked.
        self.assertIsNone(plan.closing_balance_review)
        result = self.confirm(movement, req, plan)                   # no closing_ack required here
        bridge_entry = JournalEntry.objects.get(pk=result.bridge_entry_id)
        self.assertEqual(bridge_entry.entry_type, JOURNAL_ENTRY_BRIDGE)
        self.assertEqual(bridge_entry.economic_date, ANCHOR)
        # With the bridge standing at the anchor, the verified 2026-08-31 balance is intact.
        self.assertEqual(self.ledger_net(self.bank_code), 100000)
        self.assertEqual(self.ledger_net("5000"), 79500)

        before = self.counts()
        before_periods = PeriodImpact.objects.count()
        opening_key = cv._opening_event_key(self.bank)
        checkpoint_before = next(
            anchor for anchor in cv.current_opening_anchors() if anchor["event_key"] == opening_key)
        self.assertEqual(
            (checkpoint_before["economic_date"], checkpoint_before["closing_balance_cents"],
             checkpoint_before["revision"]),
            (ANCHOR, 100000, 1), "the verified checkpoint this refusal has to leave alone")

        # The disposition seam refuses the exact-date case instead of resolving it. The event
        # (2026-08-15) is dated exactly on the new anchor date (2026-08-15), so it can be
        # neither a removal nor a relocation nor "left alone": a date match with a different
        # verified statement cannot establish that the statement already included the movement.
        bank_ledger = LedgerAccount.objects.get(code=self.bank_code)
        with self.assertRaises(cv.CutoverError) as disposition:
            cv._bridge_dispositions(bank_ledger, self.NEW_ANCHOR, "default")
        self.assertIn(str(self.NEW_ANCHOR), str(disposition.exception))

        # The preview promises nothing it cannot decide, and the command refuses with the same
        # refusal before any write.
        refused_preview = dict(
            account=self.bank, new_anchor_date=self.NEW_ANCHOR,
            new_closing_balance_cents=self.NEW_BALANCE, reviewer="synthetic owner",
            reason="reverify the statement closing exactly on the expense date",
            source_ref={"kind": "statement", "ref": "stmt-m6004-anchor-equal-date"})
        with self.assertRaises(cv.CutoverError):
            cv.opening_plan(**refused_preview)
        with self.assertRaises(cv.CutoverError) as command:
            cv.reanchor(**refused_preview)
        self.assertIn("Nothing was posted", str(command.exception))

        # Nothing was written: no entry, posting, line, batch row, claim or period impact.
        self.assertEqual(self.counts(), before, "the refused reanchor posted something")
        self.assertEqual(PeriodImpact.objects.count(), before_periods,
                         "the refused reanchor recorded a period impact")

        # The account balance is exactly what the verified checkpoint says it is: the bridge's
        # +79500 offset and the -79500 expense still net to the verified 2026-08-31 balance, and
        # the expense is still recorded exactly once.
        self.assertEqual(self.ledger_net(self.bank_code), 100000,
                         "the refused reanchor moved the account balance off its verified value")
        self.assertEqual(self.ledger_net("5000"), 79500)

        # The verified checkpoint still stands: same date it was read off, same balance, same
        # revision, same entry. The new 2026-08-15 balance was never recorded over it.
        checkpoint_after = next(
            anchor for anchor in cv.current_opening_anchors() if anchor["event_key"] == opening_key)
        self.assertEqual(
            (checkpoint_after["economic_date"], checkpoint_after["closing_balance_cents"],
             checkpoint_after["revision"], checkpoint_after["entry_id"]),
            (ANCHOR, 100000, 1, checkpoint_before["entry_id"]),
            "the refused reanchor changed the verified checkpoint")

        # Event rows: the reviewed expense posting still stands once, at its own economic date,
        # never rewritten or reposted.
        self.assertEqual(PostingRecord.objects.filter(event_key=result.event_key).count(), 1)
        event_entry = JournalEntry.objects.get(
            pk=PostingRecord.objects.get(pk=result.posting_record_id).entry_id)
        self.assertEqual(event_entry.economic_date, PRE_ANCHOR)

        # Bridge rows: the bridge is untouched - still the only bridge on this account, still
        # dated at the anchor it was verified against, with no reversal of it, no reversal
        # anywhere, and no fresh bridge standing at the new anchor date.
        bridge_entry.refresh_from_db()
        self.assertEqual(bridge_entry.entry_type, JOURNAL_ENTRY_BRIDGE)
        self.assertEqual(bridge_entry.economic_date, ANCHOR)
        self.assertEqual(JournalEntry.objects.filter(
            entry_type=JOURNAL_ENTRY_BRIDGE).count(), 1)
        self.assertFalse(JournalEntry.objects.filter(
            reverses_id=bridge_entry.pk, entry_type=JOURNAL_ENTRY_REVERSAL).exists())
        self.assertFalse(JournalEntry.objects.filter(
            entry_type=JOURNAL_ENTRY_REVERSAL).exists())


# ---------------------------------------------------------------------------
# The digests a confirmation stores are the exact payloads a pre-change approval
# stored: its recorded claim and batch keep recognizing their own replay
# ---------------------------------------------------------------------------

PRE_CHANGE_REASON = "This pre-anchor register row is the purchase I made."


def _pre_change_request_payload(movement_id, reviewed, *, request_uuid, actor, reason,
                                expected_signature, reviewed_candidates_ack=None) -> dict:
    """The exact dictionary this seam digested into a claim's ``request_digest`` before the
    closing-balance decision existed: no closing-balance key at all, the reviewed-candidates
    acknowledgement present whether or not it was supplied, and the reviewed facts in the shape
    ``_clean_request`` normalizes them into."""
    return {
        "route": hx.REVIEW_ROUTE_LABEL,
        "movement": movement_id, "request": str(request_uuid), "actor": actor,
        "reviewer": reviewed["reviewer"], "reason": reason,
        "preview_signature": expected_signature,
        "reviewed_candidates_ack": reviewed_candidates_ack,
        "classification": reviewed["classification"],
        "business_cents": reviewed["business_cents"],
        "personal_cents": reviewed["personal_cents"],
        "expense_ledger_id": reviewed["expense_ledger_id"],
        "capture_date": reviewed["capture_date"], "vendor": reviewed["vendor"],
        "description": reviewed["description"],
        "business_purpose": reviewed["business_purpose"],
    }


class HistoricalExpensePreChangeDigestTests(HistoricalExpenseTestBase):
    """Approvals recorded before the closing-balance decision was introduced.

    A stored claim answers its own replay from the ``request_digest`` written beside it, and a
    stored batch is recognized by the ``review_signature`` its preview digested. Both digests
    are positional in the payload they hash: a key added to every request, even as ``None``,
    silently changes the digest of every approval recorded before it existed, and the stored
    rows would then be refused as "already confirmed something else" instead of answered. These
    tests rebuild the pre-change payloads directly and hold the stored digests to them."""

    def stored_pre_anchor_approval(self):
        """One ordinary pre-anchor confirmation, with the payloads its digests came from."""
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=79500,
                           expense_ledger=self.category)
        reviewed = hx._clean_request(**req)
        _state, payload, signature, _key = hx._build_plan(movement, reviewed, refuse=False)
        plan = self.preview(movement, req)
        self.assertEqual(signature, plan.signature)
        request_id = uuid.uuid4()
        result = self.confirm(movement, req, plan, request_id=request_id,
                              reason=PRE_CHANGE_REASON)
        claim = StatementMovementResolution.objects.get(pk=result.resolution_id)
        batch = HistoricalBackfillBatch.objects.get(pk=result.batch_id)
        old_request = _pre_change_request_payload(
            movement.pk, reviewed, request_uuid=request_id,
            actor=sc._clean_actor("synthetic owner"), reason=PRE_CHANGE_REASON,
            expected_signature=plan.signature)
        return SimpleNamespace(movement=movement, req=req, plan=plan, request_id=request_id,
                               reviewed=reviewed, payload=payload, old_request=old_request,
                               result=result, claim=claim, batch=batch)

    def test_a_pre_change_request_digest_and_plan_signature_are_reproduced_exactly(self):
        book = self.stored_pre_anchor_approval()
        # The claim this confirmation stored carries the pre-change request digest unchanged.
        self.assertEqual(book.claim.request_digest, hx._digest(book.old_request),
                         "the stored request digest is no longer the payload a pre-change "
                         "approval recorded, so its exact replay would be refused")
        self.assertEqual(book.result.request_digest, book.claim.request_digest)
        # The incompatible shape: a payload that always carries closing_balance_ack, even as
        # None, changes the digest of every request that never carried an acknowledgement.
        self.assertNotEqual(hx._digest({**book.old_request, "closing_balance_ack": None}),
                            book.claim.request_digest)
        # The signature the batch row and the claim record is the pre-change plan payload too:
        # no closing_balance_review key at all for a row dated strictly before the closing date.
        self.assertNotIn("closing_balance_review", book.payload)
        self.assertEqual(book.batch.review_signature, book.plan.signature)
        self.assertEqual(book.claim.preview_digest, book.plan.signature)
        self.assertNotEqual(hx._digest({**book.payload, "closing_balance_review": None}),
                            book.plan.signature,
                            "an always-present key would leave the stored batch unrecognizable")
        # A row that does ask the closing-balance question still binds the answer to it: the
        # key is absent only where no decision was asked, never where one was.
        closing = self.movement(self.bank, -40000, on=ANCHOR, description="Closing day")
        closing_req = self.request(classification=EXPENSE_CLASS_BUSINESS,
                                   business_cents=40000, expense_ledger=self.category,
                                   capture_date=ANCHOR)
        _state, closing_payload, closing_signature, _key = hx._build_plan(
            closing, hx._clean_request(**closing_req), refuse=False)
        self.assertIn("closing_balance_review", closing_payload)
        self.assertEqual(closing_payload["closing_balance_review"]["anchor_date"],
                         ANCHOR.isoformat())
        self.assertNotEqual(closing_signature, book.plan.signature)

    def test_an_exact_replay_of_a_pre_change_approval_is_still_recognized(self):
        book = self.stored_pre_anchor_approval()
        # Read the stored claim as the earlier seam wrote it: its request digest is the rebuilt
        # pre-change payload, so the replay is proven against recorded history rather than
        # against what this code happens to compute today.
        book.claim.request_digest = hx._digest(book.old_request)
        book.claim.save(update_fields=["request_digest"])
        before = self.counts()
        before_impacts = PeriodImpact.objects.count()
        before_items = HistoricalExpenseBatchItem.objects.count()
        again = self.confirm(book.movement, book.req, book.plan, request_id=book.request_id,
                             reason=PRE_CHANGE_REASON)
        self.assertTrue(again.replayed)
        self.assertFalse(again.reviewed_in_closing_balance)
        self.assertEqual(again.request_digest, hx._digest(book.old_request))
        self.assertEqual(again.batch_id, book.result.batch_id)
        self.assertEqual(again.expense_review_id, book.result.expense_review_id)
        self.assertEqual(again.resolution_id, book.result.resolution_id)
        self.assertEqual(again.event_key, book.result.event_key)
        self.assertEqual(again.posting_record_id, book.result.posting_record_id)
        self.assertEqual(self.counts(), before, "the pre-change replay posted something new")
        self.assertEqual(HistoricalExpenseBatchItem.objects.count(), before_items)
        self.assertEqual(PeriodImpact.objects.count(), before_impacts,
                         "the replay recorded a second period consequence")
        # An identical confirmation under a new request id recognizes the stored batch by its
        # pre-change signature and posts nothing a second time.
        replay = self.confirm(book.movement, book.req, book.plan, request_id=uuid.uuid4(),
                              reason=PRE_CHANGE_REASON)
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.batch_id, book.result.batch_id)
        self.assertEqual(self.counts(), before, "the stored batch posted a second event")
        self.assertEqual(HistoricalExpenseBatchItem.objects.count(), before_items)
        self.assertEqual(PeriodImpact.objects.count(), before_impacts)
        # The same request id carrying an acknowledgement that approval never recorded means
        # something else, so it is refused rather than quietly answered.
        with self.assertRaises(hx.HistoricalExpenseReplayConflict):
            self.confirm(book.movement, book.req, book.plan, request_id=book.request_id,
                         reason=PRE_CHANGE_REASON, closing_ack="c" * 64)
        self.assertEqual(self.counts(), before)
        self.assertEqual(PeriodImpact.objects.count(), before_impacts)
