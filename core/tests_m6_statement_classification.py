"""M6-004 (first bounded slice): reviewed forward expense classification of an
unmatched register movement, tested through the real services.

Covered: a card charge and a cash purchase post the exact integer cents the register
row shows, credited to the funding account the movement itself names; a $100 60/40
split posts the accepted lines on a business card (the personal part is an Owner Draw)
and on a personal card (the business part credits Owner Contribution); wholly personal
use is an audited no-post on personal funding and an Owner Draw on business funding;
a card payment, a cash deposit, a pre-anchor date and a formally locked reconciliation
range are each refused with their blocking reason instead of guessed past, and a split
that does not match the row's own cents is refused before anything is read; a compatible
recorded event and a supported transfer pairing are reported in full and require the
owner's explicit reviewed-candidates acknowledgement bound to that exact preview —
without it nothing is posted, with it the new event posts as its own event, and a
candidate that appeared or changed since the acknowledgement is refused as stale rather
than dismissed; one movement's claim is written under its own ``classified`` kind with
its capture, its reviewed posting and its ``csv_row`` evidence links as one unit, so a
posting failure leaves no capture, no review, no claim and no evidence link; an exact
replay returns the recorded claim and links nothing a second time, a changed payload
under the same request id is refused, a reused request id is refused by the match and
transfer commands too, a second request for an already-claimed movement is refused, and
a preview that moved — a new source row or a new agreeing candidate — is refused. The
preview writes no chart rows either: on a book whose tracked accounts are not charted
yet it names the missing ``FA-...`` ledger link in ``blocked`` and leaves every chart
and account row untouched, and a confirmation against that book refuses with the same
reason before any capture, review, posting or claim exists — the M4-005 U5 boundary,
chart setup belongs to the reviewed commands only, extended to this read path.

Synthetic fixtures only: an isolated database, no owner books, no real statements.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import date
from unittest import mock

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase

from . import ledger, ledger_cutover, statement_imports
from . import statement_classification as sc
from . import statement_match, statement_transfers
from .expense_review import (
    ExpenseReviewError,
    confirm_expense_review,
    prepare_expense_review,
)
from .expenses import capture_expense, new_capture_token
from .models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    ACCOUNT_TYPE_OTHER,
    CURRENCY_USD,
    EXPENSE_CLASS_BUSINESS,
    EXPENSE_CLASS_MIXED,
    EXPENSE_CLASS_PERSONAL,
    JOURNAL_DIRECTION_CREDIT,
    JOURNAL_DIRECTION_DEBIT,
    LEDGER_CATEGORY_ASSET,
    LEDGER_ROLE_ASSET_CASH,
    MOVEMENT_SOURCE_ORIGINAL,
    MOVEMENT_SOURCE_OWNER_DUPLICATE,
    MOVEMENT_RESOLUTION_CLASSIFIED,
    MOVEMENT_RESOLUTION_EXISTING,
    MOVEMENT_RESOLUTION_TRANSFER,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_PERSONAL,
    POSTING_STATUS_NO_POST,
    POSTING_STATUS_POSTED,
    RECONCILIATION_LOCKED,
    RESOLUTION_SIDE_IN,
    RESOLUTION_SIDE_OUT,
    RESOLUTION_SIDE_SINGLE,
    ExpenseCapture,
    ExpenseReview,
    EvidenceLink,
    FinancialAccount,
    JournalLine,
    LedgerAccount,
    PostingRecord,
    StatementImport,
    StatementImportProfile,
    StatementImportRow,
    StatementMovement,
    StatementMovementResolution,
    StatementMovementSource,
    StatementReconciliation,
)
from .statement_classification import (
    CAPTURE_TOKEN_PREFIX,
    StatementClassificationCaptureConflict,
    StatementClassificationClaimConflict,
    StatementClassificationCompetingResolution,
    StatementClassificationMovementMissing,
    StatementClassificationNotExpense,
    StatementClassificationReplayConflict,
    StatementClassificationRequestError,
    StatementClassificationReviewBlocked,
    StatementClassificationReviewRequired,
    StatementClassificationStalePreview,
)
from .statement_match import StatementMatchReplayConflict, StatementMatchRequestError
from .statement_match_candidates import find_existing_candidates
from .statement_transfers import StatementTransferReplayConflict

MAPPING = {
    "date": "date", "description": "description", "amount": "amount",
    "date_format": "%Y-%m-%d", "delimiter": ",",
    "polarity": "positive_is_increase",
}
STATEMENT_DATE = date(2026, 11, 2)
PURCHASE_DATE = date(2026, 10, 12)
ANCHOR = date(2026, 8, 31)
PRE_ANCHOR_DATE = date(2026, 8, 15)
LOCKED_START = date(2026, 10, 1)
LOCKED_END = date(2026, 10, 31)
LOCKED_DAY = date(2026, 10, 20)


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
    """The service takes a movement id; the tests often hold the row itself."""
    return movement.pk if hasattr(movement, "pk") else movement


class ClassificationTestBase(TestCase):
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
        ledger.ensure_chart()
        self.category = LedgerAccount.objects.get(code="5000")
        self.draws = LedgerAccount.objects.get(code="3200")
        self.contributions = LedgerAccount.objects.get(code="3100")
        self.card_ledger = LedgerAccount.objects.get(code=f"FA-{self.card.pk}")
        self.bank_ledger = LedgerAccount.objects.get(code=f"FA-{self.bank.pk}")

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
                   reason="duplicate occurrence"):
        row = _stage_row(movement.account, movement.amount_cents,
                         movement.statement_date, "Synthetic duplicate row")
        StatementMovementSource.objects.create(
            movement=movement, source_row=row, kind=kind, actor="owner", reason=reason)
        return row

    def charge(self, account, amount_cents, *, on=PURCHASE_DATE, personal_cents=0):
        """A separately recorded, already-reviewed and posted purchase."""
        capture, _created = capture_expense(
            new_capture_token(), on, amount_cents, vendor="Synthetic supplier",
            business_purpose="Customer equipment", funding_account=account)
        facts = {
            "classification": "mixed" if personal_cents else "business",
            "funding_account_id": account.pk,
            "expense_ledger_id": self.category.pk,
            "business_cents": amount_cents - personal_cents,
            "personal_cents": personal_cents,
        }
        plan = prepare_expense_review(capture.pk, **facts)
        confirm_expense_review(capture.pk, **facts, actor="synthetic owner",
                               expected_digest=plan.digest)
        return capture

    def checkpoint(self, account, *, closing_on=ANCHOR, balance=100000):
        return ledger_cutover.record_opening_position(
            account=account, closing_balance_cents=balance, economic_date=closing_on,
            source_ref={"kind": "statement", "ref": f"stmt-m6004-{closing_on.isoformat()}"},
            reviewer="synthetic owner")

    def reconcile(self, account, status, *, start=LOCKED_START, end=LOCKED_END):
        return StatementReconciliation.objects.create(
            account=account, period_start=start, period_end=end, status=status,
            reviewed_by="synthetic owner", note="synthetic prior review")

    # --- the reviewed request ---------------------------------------------------
    def request(self, *, classification, business_cents, personal_cents=0,
                expense_ledger=None, capture_date=STATEMENT_DATE,
                vendor="Synthetic supplier", description="",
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
        }

    def preview(self, movement, req):
        return sc.prepare_classification_preview(_movement_id(movement), **req)

    def confirm(self, movement, req, preview, *, request_id=None,
                actor="synthetic owner", reason="This register row is the purchase I made.",
                ack=None):
        """``ack=True`` supplies the acknowledgement this preview issues for the
        candidates it lists; ``ack=False`` (or omitted) supplies none, which is what a
        caller who did not weigh the candidates would send. A string supplies that exact
        token, so a token from another preview or a malformed one can be tested directly.
        """
        acknowledgement = None
        if ack is True:
            acknowledgement = sc.candidates_acknowledgement(preview)
        elif ack not in (None, False):
            acknowledgement = ack
        return sc.confirm_classification(
            _movement_id(movement), **req, request_id=request_id or uuid.uuid4(),
            actor=actor, reason=reason, expected_digest=preview.digest,
            reviewed_candidates_ack=acknowledgement)

    # --- reads --------------------------------------------------------------------
    def posted_lines(self, posting_record_id):
        """The journal lines actually written for one posting, as reviewable facts."""
        record = PostingRecord.objects.get(pk=posting_record_id)
        return sorted((line.account.code, line.direction, line.amount_cents)
                      for line in JournalLine.objects.filter(entry_id=record.entry_id))

    def preview_lines(self, preview):
        return sorted((line["code"], line["direction"], line["amount_cents"])
                      for line in preview.lines)

    def assert_balanced(self, posting_record_id):
        entry_id = PostingRecord.objects.get(pk=posting_record_id).entry_id
        debits = sum(line.amount_cents for line in JournalLine.objects.filter(
            entry_id=entry_id, direction=JOURNAL_DIRECTION_DEBIT))
        credits = sum(line.amount_cents for line in JournalLine.objects.filter(
            entry_id=entry_id, direction=JOURNAL_DIRECTION_CREDIT))
        self.assertEqual(debits, credits)
        return debits

    def counts(self):
        return {
            "captures": ExpenseCapture.objects.count(),
            "reviews": ExpenseReview.objects.count(),
            "postings": PostingRecord.objects.count(),
            "lines": JournalLine.objects.count(),
            "claims": StatementMovementResolution.objects.count(),
            "evidence": EvidenceLink.objects.filter(kind="csv_row").count(),
            "movements": StatementMovement.objects.count(),
            "sources": StatementMovementSource.objects.count(),
        }

    def claim_rows(self, movement):
        return list(StatementMovementResolution.objects.filter(movement=movement))

    def evidence_refs(self, posting_record_id):
        """Only the statement-row evidence this slice attaches, sorted."""
        return sorted(
            (link.kind, link.ref) for link in EvidenceLink.objects.filter(
                posting_record_id=posting_record_id, kind="csv_row"))


# ---------------------------------------------------------------------------
# What one reviewed classification posts
# ---------------------------------------------------------------------------

class ForwardExpensePostingTests(ClassificationTestBase):
    def test_a_business_card_charge_posts_the_exact_cents_the_row_shows(self):
        movement = self.movement(self.card, 8925, description="Office supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=8925,
                           expense_ledger=self.category)
        preview = self.preview(movement, req)
        self.assertEqual(preview.movement_id, movement.pk)
        self.assertEqual(preview.signed_cents, 8925)
        self.assertEqual(preview.gross_cents, 8925)
        self.assertEqual(preview.currency, CURRENCY_USD)
        self.assertEqual(preview.capture_token, f"{CAPTURE_TOKEN_PREFIX}-{movement.pk}")
        self.assertEqual(preview.funding_ledger_code, f"FA-{self.card.pk}")
        self.assertEqual(preview.expense_ledger_code, "5000")
        self.assertEqual(preview.blocked, ())
        self.assertEqual(self.preview_lines(preview), [
            ("5000", JOURNAL_DIRECTION_DEBIT, 8925),
            (f"FA-{self.card.pk}", JOURNAL_DIRECTION_CREDIT, 8925)])
        self.assertEqual(len(preview.digest), 64)

        before = self.counts()
        result = self.confirm(movement, req, preview)

        # The posted journal is the previewed journal, in exact integer cents.
        self.assertEqual(self.posted_lines(result.posting_record_id), self.preview_lines(preview))
        self.assertEqual(self.assert_balanced(result.posting_record_id), 8925)
        record = PostingRecord.objects.get(pk=result.posting_record_id)
        self.assertEqual(record.event_key, f"evt-expense-{result.capture_id}")
        self.assertEqual(record.revision, 1)
        self.assertEqual(record.status, POSTING_STATUS_POSTED)

        review = ExpenseReview.objects.get(pk=result.expense_review_id)
        self.assertEqual(review.capture_amount_cents, 8925)
        self.assertEqual(review.classification, EXPENSE_CLASS_BUSINESS)
        self.assertEqual((review.business_cents, review.personal_cents), (8925, 0))
        self.assertEqual(review.funding_account_id, self.card.pk)
        self.assertFalse(review.no_business_posting)
        capture = ExpenseCapture.objects.get(pk=result.capture_id)
        self.assertEqual(capture.capture_token, f"{CAPTURE_TOKEN_PREFIX}-{movement.pk}")
        self.assertEqual(capture.amount_cents, 8925)
        self.assertEqual(capture.funding_account_id, self.card.pk)

        # One movement, one claim, naming the exact posting revision it settles. The kind
        # is the classification's own: this claim says a new event was recorded here, not
        # that the register row was matched to one already recorded.
        claims = self.claim_rows(movement)
        self.assertEqual(len(claims), 1)
        claim = claims[0]
        self.assertEqual(claim.kind, MOVEMENT_RESOLUTION_CLASSIFIED)
        self.assertEqual(claim.side, RESOLUTION_SIDE_SINGLE)
        self.assertEqual(claim.event_key, record.event_key)
        self.assertEqual(claim.revision, 1)
        self.assertEqual(claim.posting_id, record.pk)
        self.assertEqual(claim.actor, "synthetic owner")
        self.assertEqual(claim.preview_digest, preview.digest)
        self.assertEqual(claim.request_digest, result.request_digest)
        self.assertEqual(claim.facts_digest, result.facts_digest)

        # The register row itself is attached to that posting as csv_row evidence.
        self.assertEqual(self.evidence_refs(record.pk),
                         [("csv_row", str(movement.original_row_id))])
        after = self.counts()
        self.assertEqual(after["captures"], before["captures"] + 1)
        self.assertEqual(after["reviews"], before["reviews"] + 1)
        self.assertEqual(after["postings"], before["postings"] + 1)
        self.assertEqual(after["lines"], before["lines"] + 2)
        self.assertEqual(after["claims"], before["claims"] + 1)
        self.assertEqual(after["evidence"], before["evidence"] + 1)

    def test_a_cash_purchase_credits_the_cash_account_the_movement_names(self):
        movement = self.movement(self.bank, -4550, description="Hardware")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=4550,
                           expense_ledger=self.category)
        preview = self.preview(movement, req)
        self.assertEqual(preview.signed_cents, -4550)
        self.assertEqual(preview.gross_cents, 4550)
        self.assertEqual(preview.funding_ledger_code, f"FA-{self.bank.pk}")

        result = self.confirm(movement, req, preview)
        self.assertEqual(self.posted_lines(result.posting_record_id), [
            ("5000", JOURNAL_DIRECTION_DEBIT, 4550),
            (f"FA-{self.bank.pk}", JOURNAL_DIRECTION_CREDIT, 4550)])
        self.assertEqual(self.assert_balanced(result.posting_record_id), 4550)

    def test_a_mixed_charge_on_a_business_card_posts_the_reviewed_split_exactly(self):
        movement = self.movement(self.card, 10000, description="Internet service")
        req = self.request(classification=EXPENSE_CLASS_MIXED, business_cents=6000,
                           personal_cents=4000, expense_ledger=self.category)
        preview = self.preview(movement, req)
        self.assertEqual(self.preview_lines(preview), [
            ("3200", JOURNAL_DIRECTION_DEBIT, 4000),
            ("5000", JOURNAL_DIRECTION_DEBIT, 6000),
            (f"FA-{self.card.pk}", JOURNAL_DIRECTION_CREDIT, 10000)])

        result = self.confirm(movement, req, preview)
        self.assertEqual(self.posted_lines(result.posting_record_id), self.preview_lines(preview))
        self.assertEqual(self.assert_balanced(result.posting_record_id), 10000)
        review = ExpenseReview.objects.get(pk=result.expense_review_id)
        self.assertEqual((review.business_cents, review.personal_cents), (6000, 4000))
        self.assertFalse(review.no_business_posting)

    def test_a_mixed_charge_on_a_personal_card_credits_owner_contribution(self):
        movement = self.movement(self.personal_card, 10000, description="Internet service")
        req = self.request(classification=EXPENSE_CLASS_MIXED, business_cents=6000,
                           personal_cents=4000, expense_ledger=self.category)
        preview = self.preview(movement, req)
        # A personal account is never a business cash asset: only the business part
        # posts, credited as owner funding. The personal part stays recorded, not posted.
        self.assertEqual(self.preview_lines(preview), [
            ("3100", JOURNAL_DIRECTION_CREDIT, 6000),
            ("5000", JOURNAL_DIRECTION_DEBIT, 6000)])
        self.assertIsNone(preview.funding_ledger_code)

        result = self.confirm(movement, req, preview)
        self.assertEqual(self.posted_lines(result.posting_record_id), self.preview_lines(preview))
        self.assertEqual(self.assert_balanced(result.posting_record_id), 6000)
        review = ExpenseReview.objects.get(pk=result.expense_review_id)
        self.assertEqual((review.business_cents, review.personal_cents), (6000, 4000))
        self.assertEqual(review.funding_ownership, OWNERSHIP_PERSONAL)

    def test_wholly_personal_use_of_personal_funds_is_an_audited_no_post(self):
        movement = self.movement(self.personal_card, 7000, description="Family groceries")
        req = self.request(classification=EXPENSE_CLASS_PERSONAL, business_cents=0,
                           personal_cents=7000, business_purpose="Personal household purchase")
        preview = self.preview(movement, req)
        self.assertEqual(preview.lines, ())
        self.assertIsNone(preview.expense_ledger_code)
        self.assertEqual(preview.blocked, ())
        self.assertTrue(any("no journal lines" in note for note in preview.notes))

        before = self.counts()
        result = self.confirm(movement, req, preview)
        self.assertTrue(result.no_business_posting)
        record = PostingRecord.objects.get(pk=result.posting_record_id)
        self.assertEqual(record.status, POSTING_STATUS_NO_POST)
        self.assertEqual(JournalLine.objects.filter(entry_id=record.entry_id).count(), 0)

        review = ExpenseReview.objects.get(pk=result.expense_review_id)
        self.assertTrue(review.no_business_posting)
        self.assertIsNone(review.expense_ledger_id)
        self.assertEqual((review.business_cents, review.personal_cents), (0, 7000))

        claims = self.claim_rows(movement)
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[0].posting_id, record.pk)
        self.assertEqual(self.evidence_refs(record.pk),
                         [("csv_row", str(movement.original_row_id))])
        after = self.counts()
        self.assertEqual(after["lines"], before["lines"])
        self.assertEqual(after["postings"], before["postings"] + 1)
        self.assertEqual(after["claims"], before["claims"] + 1)

    def test_wholly_personal_use_of_business_funds_is_an_owner_draw(self):
        movement = self.movement(self.card, 7000, description="Family groceries")
        req = self.request(classification=EXPENSE_CLASS_PERSONAL, business_cents=0,
                           personal_cents=7000, business_purpose="Personal household purchase")
        preview = self.preview(movement, req)
        self.assertEqual(self.preview_lines(preview), [
            ("3200", JOURNAL_DIRECTION_DEBIT, 7000),
            (f"FA-{self.card.pk}", JOURNAL_DIRECTION_CREDIT, 7000)])

        result = self.confirm(movement, req, preview)
        self.assertEqual(self.posted_lines(result.posting_record_id), self.preview_lines(preview))
        self.assertFalse(result.no_business_posting)
        self.assertEqual(self.assert_balanced(result.posting_record_id), 7000)

    def test_the_preview_writes_nothing_and_repeats_itself(self):
        movement = self.movement(self.card, 12345)
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=12345,
                           expense_ledger=self.category)
        before = self.counts()
        first = self.preview(movement, req)
        second = self.preview(movement, req)
        self.assertEqual(first.digest, second.digest)
        self.assertEqual(first.as_dict(), second.as_dict())
        self.assertEqual(self.counts(), before)

    def test_every_accepted_occurrence_of_the_movement_is_attached(self):
        movement = self.movement(self.card, 3300, description="Postage")
        duplicate = self.occurrence(movement)
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=3300,
                           expense_ledger=self.category)
        preview = self.preview(movement, req)
        self.assertEqual([item["row"] for item in preview.source_rows],
                         [movement.original_row_id, duplicate.pk])

        result = self.confirm(movement, req, preview)
        self.assertEqual(self.evidence_refs(result.posting_record_id),
                         sorted([("csv_row", str(movement.original_row_id)),
                                 ("csv_row", str(duplicate.pk))]))
        self.assertEqual(result.attached_rows, (movement.original_row_id, duplicate.pk))
        # Evidence rows only: no second capture, posting or journal line.
        self.assertEqual(ExpenseCapture.objects.count(), 1)
        self.assertEqual(PostingRecord.objects.filter(
            event_key=result.event_key).count(), 1)
        self.assertEqual(JournalLine.objects.count(), 2)


# ---------------------------------------------------------------------------
# The purchase date is never assumed; a wholly personal purchase records an
# accurate purpose in the owner's place (regression for the applied correction)
# ---------------------------------------------------------------------------

class PurchaseDateAndPersonalPurposeTests(ClassificationTestBase):
    """Regression for the already-applied date / personal-purpose correction.

    The purchase date is the owner's to name: a preview without one is refused rather
    than quietly dated from the statement. A wholly personal purchase is not asked to
    invent a business purpose — the accepted capture records the fixed accurate label
    ``statement_classification.PERSONAL_PURPOSE_TEXT`` instead, on personal funding
    (the audited no-post) and on business funding (an owner draw) alike — while a
    business or mixed purchase still needs the owner's own purpose. An owner-supplied
    purpose or personal note is recorded exactly as written, never replaced.
    """

    def test_a_missing_purchase_date_is_refused_before_anything_is_read(self):
        movement = self.movement(self.card, 6000, description="Supplier")
        before = self.counts()
        for missing in (None, "", "   ", "not-a-date"):
            req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=6000,
                               expense_ledger=self.category, capture_date=missing)
            with self.subTest(msg=repr(missing)):
                with self.assertRaises(StatementClassificationRequestError) as refused:
                    self.preview(movement, req)
                self.assertIn("never assumed", str(refused.exception))
        self.assertEqual(self.counts(), before)

    def test_a_wholly_personal_purchase_with_no_purpose_records_the_accurate_label(self):
        # Personal funding: the audited no-business-posting decision.
        movement = self.movement(self.personal_card, 7000, description="Family groceries")
        req = self.request(classification=EXPENSE_CLASS_PERSONAL, business_cents=0,
                           personal_cents=7000, business_purpose="")
        preview = self.preview(movement, req)
        self.assertEqual(preview.business_purpose, sc.PERSONAL_PURPOSE_TEXT)
        self.assertEqual(preview.lines, ())
        self.assertTrue(any("never an invented business purpose" in note
                            for note in preview.notes))
        result = self.confirm(movement, req, preview)
        capture = ExpenseCapture.objects.get(pk=result.capture_id)
        self.assertEqual(capture.business_purpose, sc.PERSONAL_PURPOSE_TEXT)

    def test_a_wholly_personal_purchase_on_a_business_card_records_the_accurate_label(self):
        # Business funding: still an owner draw, with the same accurate recorded purpose.
        movement = self.movement(self.card, 5000, description="Personal groceries")
        req = self.request(classification=EXPENSE_CLASS_PERSONAL, business_cents=0,
                           personal_cents=5000, business_purpose="")
        preview = self.preview(movement, req)
        self.assertEqual(preview.business_purpose, sc.PERSONAL_PURPOSE_TEXT)
        self.assertEqual(self.preview_lines(preview), [
            ("3200", JOURNAL_DIRECTION_DEBIT, 5000),
            (f"FA-{self.card.pk}", JOURNAL_DIRECTION_CREDIT, 5000)])
        result = self.confirm(movement, req, preview)
        self.assertEqual(self.posted_lines(result.posting_record_id), self.preview_lines(preview))
        capture = ExpenseCapture.objects.get(pk=result.capture_id)
        self.assertEqual(capture.business_purpose, sc.PERSONAL_PURPOSE_TEXT)

    def test_a_replayed_wholly_personal_request_reuses_the_recorded_personal_purpose(self):
        movement = self.movement(self.card, 3000, description="Personal item")
        req = self.request(classification=EXPENSE_CLASS_PERSONAL, business_cents=0,
                           personal_cents=3000, business_purpose="")
        preview = self.preview(movement, req)
        request_id = uuid.uuid4()
        first = self.confirm(movement, req, preview, request_id=request_id)
        before = self.counts()
        again = self.confirm(movement, req, preview, request_id=request_id)
        self.assertTrue(again.replayed)
        self.assertEqual(again.capture_id, first.capture_id)
        self.assertEqual(again.posting_record_id, first.posting_record_id)
        self.assertEqual(self.counts(), before)
        self.assertEqual(ExpenseCapture.objects.count(), 1)
        capture = ExpenseCapture.objects.get(pk=first.capture_id)
        self.assertEqual(capture.business_purpose, sc.PERSONAL_PURPOSE_TEXT)

    def test_an_owner_supplied_personal_purpose_and_note_are_recorded_unchanged(self):
        movement = self.movement(self.personal_card, 4250, description="Row text")
        req = self.request(classification=EXPENSE_CLASS_PERSONAL, business_cents=0,
                           personal_cents=4250, vendor="Home shop",
                           description="Home office desk for personal use",
                           business_purpose="Personal home office desk")
        preview = self.preview(movement, req)
        # An owner-supplied purpose is kept exactly: no substitution, no substitution note.
        self.assertEqual(preview.business_purpose, "Personal home office desk")
        self.assertFalse(any("never an invented business purpose" in note
                             for note in preview.notes))
        result = self.confirm(movement, req, preview)
        capture = ExpenseCapture.objects.get(pk=result.capture_id)
        self.assertEqual(capture.business_purpose, "Personal home office desk")
        self.assertEqual(capture.description, "Home office desk for personal use")

    def test_a_business_or_mixed_purchase_with_no_purpose_is_refused(self):
        movement = self.movement(self.card, 10000, description="Supplier")
        before = self.counts()
        cases = [
            (EXPENSE_CLASS_BUSINESS,
             dict(business_cents=10000, expense_ledger=self.category)),
            (EXPENSE_CLASS_MIXED,
             dict(business_cents=6000, personal_cents=4000, expense_ledger=self.category)),
        ]
        for classification, kwargs in cases:
            req = self.request(classification=classification, business_purpose="", **kwargs)
            with self.subTest(msg=classification):
                with self.assertRaises(StatementClassificationRequestError) as refused:
                    self.preview(movement, req)
                self.assertIn("needs the business purpose the owner", str(refused.exception))
        self.assertEqual(self.counts(), before)


# ---------------------------------------------------------------------------
# What a classification refuses, with the reason named
# ---------------------------------------------------------------------------

class ClassificationRefusalTests(ClassificationTestBase):
    def test_a_card_payment_is_not_an_expense(self):
        movement = self.movement(self.card, -5000, description="Payment to card")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=5000,
                           expense_ledger=self.category)
        preview = self.preview(movement, req)
        self.assertEqual(len(preview.blocked), 1)
        self.assertIn("never a purchase", preview.blocked[0])
        before = self.counts()
        with self.assertRaises(StatementClassificationNotExpense) as refused:
            self.confirm(movement, req, preview)
        self.assertIn("lowers what", str(refused.exception))
        self.assertEqual(self.counts(), before)

    def test_a_cash_deposit_is_not_an_expense(self):
        movement = self.movement(self.bank, 20000, description="Deposit")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=20000,
                           expense_ledger=self.category)
        before = self.counts()
        with self.assertRaises(StatementClassificationNotExpense) as refused:
            self.confirm(movement, req, self.preview(movement, req))
        self.assertIn("money arriving", str(refused.exception))
        self.assertEqual(self.counts(), before)

    def test_a_movement_that_changes_no_balance_is_not_an_expense(self):
        movement = self.movement(self.card, 0, description="Reversal")
        before = self.counts()
        # A zero row carries no positive split, and a zero split is not a purchase: both
        # ways of asking for it are refused before any state is read or written.
        with self.assertRaises(StatementClassificationRequestError) as refused:
            self.preview(movement, self.request(
                classification=EXPENSE_CLASS_BUSINESS, business_cents=1,
                expense_ledger=self.category))
        self.assertIn("does not match the 0 cents", str(refused.exception))
        with self.assertRaises(StatementClassificationRequestError) as refused:
            self.preview(movement, self.request(
                classification=EXPENSE_CLASS_PERSONAL, business_cents=0, personal_cents=0))
        self.assertIn("changes no balance is not a purchase", str(refused.exception))
        self.assertEqual(self.counts(), before)

    def test_an_account_the_contract_does_not_fund_purchases_from_stays_in_review(self):
        loan = FinancialAccount.objects.create(
            name="Business equipment loan", account_type=ACCOUNT_TYPE_OTHER,
            ownership=OWNERSHIP_BUSINESS)
        movement = self.movement(loan, -5000, description="Lender charge")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=5000,
                           expense_ledger=self.category)
        preview = self.preview(movement, req)
        self.assertIn("Needs Review", preview.blocked[0])
        with self.assertRaises(StatementClassificationNotExpense):
            self.confirm(movement, req, preview)

    def test_a_split_that_does_not_match_the_row_is_refused(self):
        movement = self.movement(self.card, 10000)
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=9000,
                           expense_ledger=self.category)
        before = self.counts()
        with self.assertRaises(StatementClassificationRequestError) as refused:
            self.preview(movement, req)
        self.assertIn("does not match the 10000 cents", str(refused.exception))
        with self.assertRaises(StatementClassificationRequestError):
            self.confirm(movement, req, self.preview(
                movement, self.request(classification=EXPENSE_CLASS_BUSINESS,
                                       business_cents=10000, expense_ledger=self.category)))
        self.assertEqual(self.counts(), before)

    def test_classification_shape_and_category_are_checked_before_anything_is_read(self):
        movement = self.movement(self.card, 10000)
        cases = [
            self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=9000,
                         personal_cents=1000, expense_ledger=self.category),
            self.request(classification=EXPENSE_CLASS_PERSONAL, business_cents=1000,
                         personal_cents=9000),
            self.request(classification=EXPENSE_CLASS_MIXED, business_cents=10000,
                         personal_cents=0, expense_ledger=self.category),
            self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=10000,
                         expense_ledger=None),
            self.request(classification=EXPENSE_CLASS_PERSONAL, business_cents=0,
                         personal_cents=10000, expense_ledger=self.category),
            self.request(classification="guess", business_cents=10000,
                         expense_ledger=self.category),
            self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents="100",
                         expense_ledger=self.category),
            self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=-10000,
                         expense_ledger=self.category),
            self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=10000,
                         expense_ledger=self.category, vendor="", description=""),
            self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=10000,
                         expense_ledger=self.category, business_purpose="   "),
        ]
        for req in cases:
            with self.subTest(msg=f"{req['classification']}/{req['business_cents']}"):
                with self.assertRaises(StatementClassificationRequestError):
                    self.preview(movement, req)
        self.assertEqual(self.counts()["captures"], 0)
        self.assertEqual(self.counts()["claims"], 0)

    def test_a_category_the_accepted_chart_does_not_carry_for_expenses_is_refused(self):
        movement = self.movement(self.card, 4000)
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=4000,
                           expense_ledger=self.contributions)
        preview = self.preview(movement, req)
        self.assertEqual(preview.lines, ())
        self.assertTrue(any("not a business expense account" in item for item in preview.blocked))
        self.assertTrue(any("not a business expense account" in note for note in preview.notes))
        before = self.counts()
        with self.assertRaises(StatementClassificationReviewBlocked):
            self.confirm(movement, req, preview)
        self.assertEqual(self.counts(), before)

    def test_a_movement_inside_a_verified_opening_window_goes_to_the_reviewed_route(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -3000, on=PRE_ANCHOR_DATE,
                                 description="Old supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=3000,
                           expense_ledger=self.category, capture_date=PRE_ANCHOR_DATE)
        preview = self.preview(movement, req)
        self.assertTrue(any("historical batch" in item for item in preview.blocked))
        before = self.counts()
        with self.assertRaises(StatementClassificationReviewBlocked) as refused:
            self.confirm(movement, req, preview)
        self.assertIn("already-verified window", str(refused.exception))
        self.assertEqual(self.counts(), before)

        # The reused M5 guard refuses the same facts on its own path too: this slice
        # never bypasses it.
        capture, _created = capture_expense(
            new_capture_token(), PRE_ANCHOR_DATE, 3000, vendor="Old supplier",
            business_purpose="Customer equipment", funding_account=self.bank)
        facts = {"classification": EXPENSE_CLASS_BUSINESS, "funding_account_id": self.bank.pk,
                 "expense_ledger_id": self.category.pk, "business_cents": 3000,
                 "personal_cents": 0}
        with self.assertRaises(ExpenseReviewError):
            prepare_expense_review(capture.pk, **facts)

    def test_a_movement_inside_a_formally_locked_range_is_refused(self):
        self.reconcile(self.bank, RECONCILIATION_LOCKED)
        movement = self.movement(self.bank, -3000, on=LOCKED_DAY, description="Supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=3000,
                           expense_ledger=self.category, capture_date=LOCKED_DAY)
        preview = self.preview(movement, req)
        self.assertTrue(any("locked" in item for item in preview.blocked))
        before = self.counts()
        with self.assertRaises(StatementClassificationReviewBlocked) as refused:
            self.confirm(movement, req, preview)
        self.assertIn("locked", str(refused.exception))
        self.assertEqual(self.counts(), before)

    def test_a_compatible_recorded_event_requires_an_explicit_acknowledgement(self):
        capture = self.charge(self.card, 10000)
        movement = self.movement(self.card, 10000, on=PURCHASE_DATE)
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=10000,
                           expense_ledger=self.category, capture_date=PURCHASE_DATE)
        preview = self.preview(movement, req)
        compatible = [item for item in preview.candidates if item["compatible"]]
        self.assertEqual([item["event_key"] for item in compatible],
                         [capture.derived_event_key])
        # The candidate is reported in full, and it is what needs weighing: the row is
        # otherwise classifiable, so nothing sits in ``blocked``.
        self.assertEqual(preview.blocked, ())
        self.assertEqual(len(preview.review_required), 1)
        self.assertIn(capture.derived_event_key, preview.review_required[0])
        self.assertIn("one economic event posts once", preview.review_required[0])
        self.assertTrue(preview.candidates_acknowledgement)
        before = self.counts()
        with self.assertRaises(StatementClassificationReviewRequired) as refused:
            self.confirm(movement, req, preview)
        self.assertIn("does not acknowledge", str(refused.exception))
        self.assertIn(capture.derived_event_key, str(refused.exception))
        # The refusal is still the competing-resolution family: a caller that handled the
        # older name keeps handling it.
        self.assertIsInstance(refused.exception, StatementClassificationCompetingResolution)
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        self.assertEqual(PostingRecord.objects.count(), before["postings"])

    def test_a_weighed_candidate_still_leaves_the_new_event_its_own_event(self):
        # The owner looked at the recorded event, weighed it, and this register row is a
        # second purchase of the same amount: both post, as two distinct events, and the
        # acknowledgement that made it a decision is bound to the exact preview.
        capture = self.charge(self.card, 10000)
        movement = self.movement(self.card, 10000, on=PURCHASE_DATE)
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=10000,
                           expense_ledger=self.category, capture_date=PURCHASE_DATE)
        preview = self.preview(movement, req)
        self.assertTrue(preview.review_required)
        before = self.counts()
        result = self.confirm(movement, req, preview, ack=True)
        after = self.counts()
        self.assertEqual(after["captures"], before["captures"] + 1)
        self.assertEqual(after["reviews"], before["reviews"] + 1)
        self.assertEqual(after["postings"], before["postings"] + 1)
        self.assertEqual(after["claims"], before["claims"] + 1)
        self.assertNotEqual(result.event_key, capture.derived_event_key)
        self.assertEqual(result.preview_digest, preview.digest)
        claim = self.claim_rows(movement)[0]
        self.assertEqual(claim.kind, MOVEMENT_RESOLUTION_CLASSIFIED)
        self.assertEqual(claim.preview_digest, preview.digest)
        # The recorded event is still recorded, its own posting untouched.
        original = PostingRecord.objects.get(event_key=capture.derived_event_key)
        self.assertEqual(sorted(self.posted_lines(original.pk)),
                         sorted([(self.card_ledger.code, JOURNAL_DIRECTION_CREDIT, 10000),
                                 (self.category.code, JOURNAL_DIRECTION_DEBIT, 10000)]))
        # And the same candidate is still listed for a fresh preview of this movement:
        # acknowledging it once did not make it disappear from the record.
        again = self.preview(movement, req)
        self.assertTrue(any(item["event_key"] == capture.derived_event_key
                            for item in again.candidates if item["compatible"]))

    def test_a_supported_transfer_pairing_requires_an_explicit_acknowledgement(self):
        paying = self.movement(self.bank, -10000, description="Card payment from checking")
        settling = self.movement(self.card, -10000, description="Card payment received")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=10000,
                           expense_ledger=self.category)
        preview = self.preview(paying, req)
        self.assertEqual([item["movement_id"] for item in preview.transfer_candidates],
                         [settling.pk])
        self.assertEqual(preview.transfer_candidates[0]["side"], RESOLUTION_SIDE_IN)
        self.assertTrue(any("transfer" in item for item in preview.review_required))
        before = self.counts()
        with self.assertRaises(StatementClassificationReviewRequired) as refused:
            self.confirm(paying, req, preview)
        self.assertIn("not income or expense", str(refused.exception))
        self.assertIn(str(settling.pk), str(refused.exception))
        self.assertEqual(self.counts(), before)

    def test_a_weighed_transfer_pairing_does_not_post_a_transfer(self):
        # Acknowledging the pairing is not the same as accepting it: the pairing is still
        # there, unclaimed, and this movement is posted as the purchase the owner named.
        paying = self.movement(self.bank, -10000, description="Card payment from checking")
        settling = self.movement(self.card, -10000, description="Card payment received")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=10000,
                           expense_ledger=self.category)
        preview = self.preview(paying, req)
        result = self.confirm(paying, req, preview, ack=True)
        self.assertEqual(len(self.claim_rows(paying)), 1)
        self.assertEqual(self.claim_rows(paying)[0].kind, MOVEMENT_RESOLUTION_CLASSIFIED)
        self.assertEqual(self.claim_rows(paying)[0].side, RESOLUTION_SIDE_SINGLE)
        # Nothing was paired and nothing was settled: one posting, one claim, and the
        # other register movement is still unclaimed and still Needs Review.
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertEqual(StatementMovementResolution.objects.filter(
            kind=MOVEMENT_RESOLUTION_TRANSFER).count(), 0)
        self.assertEqual(len(self.claim_rows(settling)), 0)
        self.assertEqual(PostingRecord.objects.get(
            pk=result.posting_record_id).event_key, result.event_key)

    def test_unrelated_candidates_do_not_block_a_classification_they_cannot_answer(self):
        # An unreviewed capture of the same amount is a candidate with its own blocker:
        # it is reported, and it does not by itself refuse this classification.
        capture_expense(new_capture_token(), PURCHASE_DATE, 10000, vendor="Other supplier",
                        business_purpose="Customer equipment", funding_account=self.card)
        movement = self.movement(self.card, 10000, on=PURCHASE_DATE)
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=10000,
                           expense_ledger=self.category, capture_date=PURCHASE_DATE)
        preview = self.preview(movement, req)
        self.assertEqual(len(preview.candidates), 1)
        self.assertFalse(preview.candidates[0]["compatible"])
        self.assertEqual(preview.blocked, ())
        result = self.confirm(movement, req, preview)
        self.assertEqual(result.business_cents, 10000)
        self.assertEqual(ExpenseCapture.objects.count(), 2)

    def test_a_movement_that_does_not_exist_is_refused(self):
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=100,
                           expense_ledger=self.category)
        with self.assertRaises(StatementClassificationMovementMissing):
            self.preview(999999, req)


# ---------------------------------------------------------------------------
# Claims, replays, and one unit of work
# ---------------------------------------------------------------------------

class ClassificationClaimTests(ClassificationTestBase):
    def setUp(self):
        super().setUp()
        self.movement_row = self.movement(self.card, 10000, description="Office supplier")
        self.req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=10000,
                                expense_ledger=self.category)

    def test_an_exact_replay_returns_the_recorded_claim_and_writes_nothing_again(self):
        preview = self.preview(self.movement_row, self.req)
        request_id = uuid.uuid4()
        first = self.confirm(self.movement_row, self.req, preview, request_id=request_id)
        before = self.counts()
        evidence_before = EvidenceLink.objects.filter(kind="csv_row").count()

        again = self.confirm(self.movement_row, self.req, preview, request_id=request_id)
        self.assertTrue(again.replayed)
        self.assertEqual(again.resolution_id, first.resolution_id)
        self.assertEqual(again.event_key, first.event_key)
        self.assertEqual(again.posting_record_id, first.posting_record_id)
        self.assertEqual(again.capture_id, first.capture_id)
        self.assertEqual(again.evidence_refs, first.evidence_refs)
        self.assertEqual(again.attached_rows, ())
        self.assertEqual(self.counts(), before)
        self.assertEqual(EvidenceLink.objects.filter(kind="csv_row").count(), evidence_before)
        self.assertEqual(len(self.claim_rows(self.movement_row)), 1)
        self.assertEqual(StatementMovementResolution.objects.filter(
            request_id=request_id).count(), 1)

    def test_a_changed_payload_under_the_same_request_id_is_refused(self):
        preview = self.preview(self.movement_row, self.req)
        request_id = uuid.uuid4()
        self.confirm(self.movement_row, self.req, preview, request_id=request_id)
        before = self.counts()
        with self.assertRaises(StatementClassificationReplayConflict) as refused:
            self.confirm(self.movement_row, self.req, preview, request_id=request_id,
                         reason="A different reason for the same request id.")
        self.assertIn("cannot mean two different classifications", str(refused.exception))
        self.assertEqual(self.counts(), before)

    def test_a_second_request_for_an_already_claimed_movement_is_refused(self):
        preview = self.preview(self.movement_row, self.req)
        first = self.confirm(self.movement_row, self.req, preview)
        before = self.counts()
        # A preview of a movement that is already claimed names the claim covering it,
        # so the owner can review that claim instead of being offered a second event.
        claimed = self.preview(self.movement_row, self.req)
        self.assertEqual(claimed.claims["movement_claim"]["event_key"], first.event_key)
        self.assertEqual(claimed.claims["movement_claim"]["posting_record_id"],
                         first.posting_record_id)
        self.assertEqual(claimed.claims["event_claim"]["id"],
                         claimed.claims["movement_claim"]["id"])
        self.assertTrue(any("already resolved as" in item for item in claimed.blocked))
        with self.assertRaises(StatementClassificationClaimConflict) as refused:
            self.confirm(self.movement_row, self.req, claimed)
        self.assertIn("already resolved as", str(refused.exception))
        self.assertEqual(self.counts(), before)

    def test_a_second_row_of_the_same_amount_is_not_matched_to_the_first_claim(self):
        self.confirm(self.movement_row, self.req, self.preview(self.movement_row, self.req))
        other = self.movement(self.card, 10000, description="Second identical row")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=10000,
                           expense_ledger=self.category)
        preview = self.preview(other, req)
        # The first row's event is a candidate for this one, and it is not this row's own
        # posting: it has to be weighed before a second event is posted.
        self.assertEqual(len(preview.review_required), 1)
        before = self.counts()
        with self.assertRaises(StatementClassificationReviewRequired):
            self.confirm(other, req, preview)
        self.assertEqual(self.counts(), before)
        self.assertEqual(len(self.claim_rows(other)), 0)
        # Weighed and acknowledged, it posts as its own event: the first claim is not
        # reused, extended or matched to.
        result = self.confirm(other, req, preview, ack=True)
        first = self.claim_rows(self.movement_row)[0]
        self.assertNotEqual(result.event_key, first.event_key)
        self.assertEqual(len(self.claim_rows(other)), 1)
        self.assertEqual(self.claim_rows(other)[0].kind, MOVEMENT_RESOLUTION_CLASSIFIED)
        self.assertEqual(len(self.claim_rows(self.movement_row)), 1)

    def test_a_stale_preview_is_refused_when_a_source_row_arrives(self):
        preview = self.preview(self.movement_row, self.req)
        self.occurrence(self.movement_row)
        before = self.counts()
        with self.assertRaises(StatementClassificationStalePreview) as refused:
            self.confirm(self.movement_row, self.req, preview)
        self.assertIn("no longer previews as", str(refused.exception))
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)

    def test_a_new_agreeing_event_arriving_after_the_preview_refuses_the_confirm(self):
        preview = self.preview(self.movement_row, self.req)
        self.charge(self.card, 10000, on=PURCHASE_DATE)
        before = self.counts()
        # The recorded event is read again inside the confirm, and it is part of the
        # previewed fact set: a candidate that arrived after the preview makes the digest
        # the owner confirmed wrong, so the confirmation refuses rather than posting past
        # something the owner never saw.
        with self.assertRaises(StatementClassificationStalePreview) as refused:
            self.confirm(self.movement_row, self.req, preview)
        self.assertIn("no longer previews as", str(refused.exception))
        self.assertEqual(self.counts(), before)
        self.assertEqual(len(self.claim_rows(self.movement_row)), 0)

        # Reviewing the current preview is what the refusal asks for, and the new
        # candidate is not quietly dismissed on the way through either: it now needs the
        # owner's acknowledgement.
        current = self.preview(self.movement_row, self.req)
        self.assertNotEqual(current.digest, preview.digest)
        self.assertEqual(len(current.review_required), 1)
        with self.assertRaises(StatementClassificationReviewRequired):
            self.confirm(self.movement_row, self.req, current)
        self.assertEqual(self.counts(), before)
        # The acknowledgement belongs to the candidate state it was issued for: the older
        # preview's token is not valid for the candidates this one now lists.
        self.assertNotEqual(current.candidates_acknowledgement,
                            preview.candidates_acknowledgement)
        self.assertNotEqual(sc.candidates_acknowledgement(current),
                            sc.candidates_acknowledgement(preview))
        self.assertNotEqual(current.candidates_digest, preview.candidates_digest)

    def test_a_capture_saved_for_this_row_with_different_facts_is_refused(self):
        capture_expense(f"{CAPTURE_TOKEN_PREFIX}-{self.movement_row.pk}", PURCHASE_DATE, 5000,
                        vendor="A different shop", business_purpose="Something else",
                        funding_account=self.card)
        before = self.counts()
        with self.assertRaises(StatementClassificationCaptureConflict) as refused:
            self.preview(self.movement_row, self.req)
        self.assertIn("different facts", str(refused.exception))
        self.assertEqual(self.counts(), before)
        capture = ExpenseCapture.objects.get(
            capture_token=f"{CAPTURE_TOKEN_PREFIX}-{self.movement_row.pk}")
        self.assertEqual(capture.amount_cents, 5000)
        self.assertEqual(capture.vendor, "A different shop")

    def test_a_retried_confirm_after_a_lost_claim_reuses_the_recorded_posting(self):
        preview = self.preview(self.movement_row, self.req)
        first = self.confirm(self.movement_row, self.req, preview)
        # The claim was the write that failed: the capture, review and posting are
        # already committed. A retry reuses them instead of posting a second event.
        self.claim_rows(self.movement_row)[0].delete()
        before = self.counts()
        again = self.confirm(self.movement_row, self.req,
                             self.preview(self.movement_row, self.req))
        self.assertFalse(again.replayed)
        self.assertEqual(again.capture_id, first.capture_id)
        self.assertEqual(again.expense_review_id, first.expense_review_id)
        self.assertEqual(again.posting_record_id, first.posting_record_id)
        self.assertEqual(again.event_key, first.event_key)
        after = self.counts()
        # Only the missing claim is written again: no second capture, review, posting,
        # journal line or evidence link.
        for key in ("captures", "reviews", "postings", "lines", "evidence", "movements"):
            self.assertEqual(after[key], before[key], key)
        self.assertEqual(after["claims"], before["claims"] + 1)
        self.assertEqual(len(self.claim_rows(self.movement_row)), 1)
        self.assertEqual(self.evidence_refs(first.posting_record_id),
                         [("csv_row", str(self.movement_row.original_row_id))])

    def test_a_preview_after_a_partial_write_reports_its_own_posting_as_recoverable(self):
        preview = self.preview(self.movement_row, self.req)
        first = self.confirm(self.movement_row, self.req, preview)
        self.claim_rows(self.movement_row)[0].delete()
        recovered = self.preview(self.movement_row, self.req)
        self.assertEqual(recovered.blocked, ())
        # The only compatible candidate is this row's own posting: recovery needs no
        # acknowledgement, because there is no competition to weigh.
        self.assertEqual(recovered.review_required, ())
        self.assertIsNone(recovered.claims["movement_claim"])
        self.assertTrue(any("instead of posting a second one" in note
                            for note in recovered.notes))
        self.assertEqual(recovered.claims["existing_capture"], first.capture_id)
        self.assertEqual([item["event_key"] for item in recovered.candidates
                          if item["compatible"]], [first.event_key])

    def test_a_posting_failure_leaves_no_capture_review_claim_or_evidence(self):
        preview = self.preview(self.movement_row, self.req)
        before = self.counts()
        with mock.patch.object(sc.expense_review, "confirm_expense_review",
                               side_effect=ExpenseReviewError("synthetic posting failure")):
            with self.assertRaises(StatementClassificationReviewBlocked):
                self.confirm(self.movement_row, self.req, preview)
        self.assertEqual(self.counts(), before)
        self.assertEqual(ExpenseCapture.objects.count(), 0)
        self.assertEqual(PostingRecord.objects.count(), 0)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)

    def test_a_failed_evidence_link_rolls_the_whole_unit_back(self):
        preview = self.preview(self.movement_row, self.req)
        before = self.counts()
        with mock.patch.object(sc.posting, "link_evidence",
                               side_effect=RuntimeError("synthetic evidence failure")):
            with self.assertRaises(RuntimeError):
                self.confirm(self.movement_row, self.req, preview)
        self.assertEqual(self.counts(), before)
        self.assertEqual(ExpenseCapture.objects.count(), 0)
        self.assertEqual(ExpenseReview.objects.count(), 0)
        self.assertEqual(PostingRecord.objects.count(), 0)
        self.assertEqual(JournalLine.objects.count(), 0)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        self.assertEqual(EvidenceLink.objects.filter(kind="csv_row").count(), 0)

    def test_a_claim_written_twice_for_one_movement_is_refused_by_the_database(self):
        preview = self.preview(self.movement_row, self.req)
        result = self.confirm(self.movement_row, self.req, preview)
        claim = StatementMovementResolution.objects.get(pk=result.resolution_id)
        with self.assertRaises(IntegrityError), transaction.atomic():
            StatementMovementResolution.objects.create(
                movement=self.movement_row, kind=MOVEMENT_RESOLUTION_CLASSIFIED,
                side=RESOLUTION_SIDE_SINGLE, event_key=claim.event_key, revision=1,
                posting_id=claim.posting_id, request_id=uuid.uuid4(), actor="synthetic owner",
                reason="second claim", preview_digest=claim.preview_digest,
                request_digest=claim.request_digest, facts_digest=claim.facts_digest)
        self.assertEqual(len(self.claim_rows(self.movement_row)), 1)

    def test_a_classified_claim_must_claim_the_whole_movement(self):
        # The database enforces the kind/side pairing the classification writes: a new
        # classified event claims one movement whole, and it never borrows a transfer side.
        claim = StatementMovementResolution.objects.get(
            pk=self.confirm(self.movement_row, self.req,
                            self.preview(self.movement_row, self.req)).resolution_id)
        self.assertEqual(claim.kind, MOVEMENT_RESOLUTION_CLASSIFIED)
        self.assertEqual(claim.side, RESOLUTION_SIDE_SINGLE)
        for side in (RESOLUTION_SIDE_IN, RESOLUTION_SIDE_OUT):
            with self.assertRaises(IntegrityError), transaction.atomic():
                StatementMovementResolution.objects.create(
                    movement=self.movement_row, kind=MOVEMENT_RESOLUTION_CLASSIFIED,
                    side=side, event_key=claim.event_key, revision=1,
                    posting_id=claim.posting_id, request_id=uuid.uuid4(),
                    actor="synthetic owner", reason="wrong side",
                    preview_digest=claim.preview_digest,
                    request_digest=claim.request_digest, facts_digest=claim.facts_digest)
        self.assertEqual(len(self.claim_rows(self.movement_row)), 1)

    def test_a_reused_request_id_is_refused_by_the_match_command_too(self):
        # The classification wrote this request id under the classified kind. The existing
        # match command shares the claim table and the (request_id, side) uniqueness, and a
        # classified claim is not its replay: it refuses rather than handing back a claim
        # of a kind it does not write.
        request_id = uuid.uuid4()
        self.confirm(self.movement_row, self.req,
                     self.preview(self.movement_row, self.req), request_id=request_id)
        before = self.counts()
        with self.assertRaises(StatementMatchReplayConflict) as refused:
            statement_match.confirm_existing_match(
                self.movement_row.pk, MOVEMENT_RESOLUTION_EXISTING,
                self.movement_row.original_row_id, request_id=request_id,
                actor="synthetic owner", reason="trying the match command",
                expected_digest="0" * 64)
        self.assertIn("classified resolution", str(refused.exception))
        self.assertIn("its own request id", str(refused.exception))
        self.assertEqual(self.counts(), before)
        self.assertEqual(len(self.claim_rows(self.movement_row)), 1)

    def test_the_new_kind_is_not_accepted_by_the_match_command_as_a_kind(self):
        # A classified claim is written by the classification alone: the match command
        # refuses the kind before it can read or write anything.
        before = self.counts()
        with self.assertRaises(StatementMatchRequestError) as refused:
            statement_match.prepare_existing_match(
                self.movement_row.pk, MOVEMENT_RESOLUTION_CLASSIFIED,
                self.movement_row.original_row_id)
        self.assertIn(MOVEMENT_RESOLUTION_CLASSIFIED, str(refused.exception))
        self.assertEqual(self.counts(), before)
        self.assertEqual(len(self.claim_rows(self.movement_row)), 0)

    def test_a_reused_request_id_is_refused_by_the_transfer_command_too(self):
        request_id = uuid.uuid4()
        self.confirm(self.movement_row, self.req,
                     self.preview(self.movement_row, self.req), request_id=request_id)
        paying = self.movement(self.bank, -10000, description="Card payment from checking")
        settling = self.movement(self.card, -10000, description="Card payment received")
        before = self.counts()
        with self.assertRaises(StatementTransferReplayConflict) as refused:
            statement_transfers.confirm_transfer(
                paying.pk, settling.pk, settlement_date=PURCHASE_DATE, request_id=request_id,
                actor="synthetic owner", reason="trying the transfer command",
                expected_digest="0" * 64)
        self.assertIn("classified resolution", str(refused.exception))
        self.assertEqual(self.counts(), before)
        self.assertEqual(len(self.claim_rows(paying)), 0)
        self.assertEqual(len(self.claim_rows(settling)), 0)

    def test_the_same_movement_can_still_be_matched_instead_of_classified(self):
        # The acknowledgement is a choice the owner makes, not a forced outcome: the reviewed
        # existing-event match path is untouched, and a movement whose candidate needs weighing
        # can be matched to that candidate instead of posting a new event.
        capture = self.charge(self.card, 10000)
        movement = self.movement(self.card, 10000, on=PURCHASE_DATE)
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=10000,
                           expense_ledger=self.category, capture_date=PURCHASE_DATE)
        preview = self.preview(movement, req)
        self.assertEqual(len(preview.review_required), 1)
        candidate = next(item for item in find_existing_candidates(movement.pk)
                         if item.event_key == capture.derived_event_key and item.compatible)
        matched = statement_match.prepare_existing_match(
            movement.pk, MOVEMENT_RESOLUTION_EXISTING, candidate.source_id,
            source_kind=candidate.kind)
        result = statement_match.confirm_existing_match(
            movement.pk, MOVEMENT_RESOLUTION_EXISTING, candidate.source_id,
            source_kind=candidate.kind, request_id=uuid.uuid4(), actor="synthetic owner",
            reason="This register row is the purchase I already recorded.",
            expected_digest=matched.digest)
        self.assertEqual(result.kind, MOVEMENT_RESOLUTION_EXISTING)
        self.assertEqual(result.event_key, capture.derived_event_key)
        claims = self.claim_rows(movement)
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[0].kind, MOVEMENT_RESOLUTION_EXISTING)
        # Matched, so the classification path is closed for this movement and no second
        # event was posted beside the matched one.
        self.assertEqual(PostingRecord.objects.count(), 1)
        with self.assertRaises(StatementClassificationClaimConflict):
            self.confirm(movement, req, self.preview(movement, req), ack=True)
        self.assertEqual(len(self.claim_rows(movement)), 1)
        self.assertEqual(PostingRecord.objects.count(), 1)

    def test_claims_written_by_the_earlier_kinds_remain_valid_records(self):
        # The new side-binding check is about the new kind only. Both kinds written before
        # this slice — an existing-event match and a paired transfer — are written here under
        # the constraint that now exists in the schema, and each one is still a valid claim:
        # the migration that adds the check cannot invalidate rows it did not write.
        capture = self.charge(self.card, 10000)
        movement = self.movement(self.card, 10000, on=PURCHASE_DATE)
        candidate = next(item for item in find_existing_candidates(movement.pk)
                         if item.event_key == capture.derived_event_key and item.compatible)
        matched = statement_match.prepare_existing_match(
            movement.pk, MOVEMENT_RESOLUTION_EXISTING, candidate.source_id,
            source_kind=candidate.kind)
        statement_match.confirm_existing_match(
            movement.pk, MOVEMENT_RESOLUTION_EXISTING, candidate.source_id,
            source_kind=candidate.kind, request_id=uuid.uuid4(), actor="synthetic owner",
            reason="This register row is the purchase I already recorded.",
            expected_digest=matched.digest)

        paying = self.movement(self.bank, -10000, description="Card payment from checking")
        settling = self.movement(self.card, -10000, description="Card payment received")
        pairing = statement_transfers.prepare_transfer(
            paying.pk, settling.pk, settlement_date=PURCHASE_DATE)
        statement_transfers.confirm_transfer(
            paying.pk, settling.pk, settlement_date=PURCHASE_DATE, request_id=uuid.uuid4(),
            actor="synthetic owner", reason="The checking row settles the card row.",
            expected_digest=pairing.digest)

        kinds = sorted((row.kind, row.side)
                       for row in StatementMovementResolution.objects.all())
        self.assertEqual(kinds, [(MOVEMENT_RESOLUTION_EXISTING, RESOLUTION_SIDE_SINGLE),
                                 (MOVEMENT_RESOLUTION_TRANSFER, RESOLUTION_SIDE_IN),
                                 (MOVEMENT_RESOLUTION_TRANSFER, RESOLUTION_SIDE_OUT)])
        for row in StatementMovementResolution.objects.all():
            row.full_clean()
        # And the new kind is refused where a transfer side belongs: the check binds the
        # kind to its own side instead of trusting the caller.
        for side in (RESOLUTION_SIDE_IN, RESOLUTION_SIDE_OUT):
            with self.assertRaises(ValidationError):
                StatementMovementResolution(
                    movement=self.movement_row, kind=MOVEMENT_RESOLUTION_CLASSIFIED,
                    side=side, event_key="evt-synthetic-unclaimed-1", revision=1,
                    posting_id=PostingRecord.objects.first().pk, request_id=uuid.uuid4(),
                    actor="synthetic owner", reason="wrong side for a new event",
                    preview_digest="0" * 64, request_digest="0" * 64,
                    facts_digest="0" * 64).full_clean()

    def test_the_acknowledgement_is_part_of_what_the_request_id_means(self):
        # The recorded request digest covers the acknowledgement, so a replay is recognised
        # only when the acknowledgement agrees. The same request id cannot be answered once
        # as "candidates weighed" and once as "no acknowledgement given".
        preview = self.preview(self.movement_row, self.req)
        request_id = uuid.uuid4()
        first = self.confirm(self.movement_row, self.req, preview, request_id=request_id,
                             ack=True)
        before = self.counts()
        again = self.confirm(self.movement_row, self.req, preview, request_id=request_id,
                             ack=True)
        self.assertTrue(again.replayed)
        self.assertEqual(again.resolution_id, first.resolution_id)
        self.assertEqual(self.counts(), before)
        with self.assertRaises(StatementClassificationReplayConflict) as refused:
            self.confirm(self.movement_row, self.req, preview, request_id=request_id)
        self.assertIn("cannot mean two different classifications", str(refused.exception))
        self.assertEqual(self.counts(), before)
        self.assertEqual(len(self.claim_rows(self.movement_row)), 1)

    def test_an_acknowledgement_for_a_movement_with_no_candidates_is_refused_as_stale(self):
        # This row has nothing to weigh, and the confirmation does not need an
        # acknowledgement. A token that belongs to some other candidate state is still
        # refused: it would record a weighing the owner never did about these facts.
        preview = self.preview(self.movement_row, self.req)
        self.assertEqual(preview.review_required, ())
        before = self.counts()
        with self.assertRaises(StatementClassificationStalePreview) as refused:
            self.confirm(self.movement_row, self.req, preview, ack="0" * 64)
        self.assertIn("lists no competing candidate", str(refused.exception))
        self.assertEqual(self.counts(), before)
        # The token this preview actually issues is accepted, and so is sending none: the
        # preview's own token is a true statement about a candidate set that is empty.
        agreed = self.confirm(self.movement_row, self.req, preview, ack=True)
        self.assertFalse(agreed.replayed)
        self.assertEqual(self.counts()["claims"], before["claims"] + 1)

    def test_a_malformed_acknowledgement_is_refused_as_a_bad_request(self):
        capture = self.charge(self.card, 10000)
        movement = self.movement(self.card, 10000, on=PURCHASE_DATE)
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=10000,
                           expense_ledger=self.category, capture_date=PURCHASE_DATE)
        preview = self.preview(movement, req)
        before = self.counts()
        with self.assertRaises(StatementClassificationRequestError) as refused:
            self.confirm(movement, req, preview, ack="I looked at them")
        self.assertIn("reviewed_candidates_ack", str(refused.exception))
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)


class PreviewChartReadonlyTests(ClassificationTestBase):
    """M6-004 extended review: the classification preview writes no chart rows.

    The preview used to call ``ledger.ensure_chart()``, so previewing a movement on a
    book whose tracked accounts had not been charted yet created the ``FA-{pk}``
    ledger rows — and saved an existing unlinked one to attach its ``source_account``
    — on a read path: the same U5 defect M4-005 removed from the journal and the
    guided-opening pages (tests_m4_005_ui_readonly.py). Chart setup belongs to the
    reviewed commands only, and the preview reports what exists.

    These tests keep the synthetic book deliberately fresh: the FA-... rows are
    removed before the preview, every chart and account row is snapshotted by
    identity and value, and the preview must leave all of them untouched while naming
    the missing chart link in ``blocked``. The seeded preview must still derive the
    accepted lines without writing a chart row, and a confirmation against the
    uncharted book must refuse with the same reason before any capture, review,
    posting or claim exists.
    """

    def _chart_state(self):
        """Every chart and account row by identity and value.

        ``updated_at`` is deliberately excluded: what must not move is a row's
        identity and exactly the fields ``ensure_chart`` creates or relinks — both
        creating a missing ``FA-{pk}`` row and saving an existing one to attach its
        ``source_account`` change something captured here.
        """
        return {
            "ledger_accounts": sorted(
                (row.pk, row.code, row.label, row.category, row.role, row.currency,
                 row.parent_id, row.source_account_id, row.is_active,
                 row.posting_allowed)
                for row in LedgerAccount.objects.all()),
            "financial_accounts": sorted(
                (row.pk, row.name, row.account_type, row.ownership, row.currency,
                 row.is_active)
                for row in FinancialAccount.objects.all()),
        }

    def test_preview_on_an_uncharted_book_writes_no_chart_or_account_rows(self):
        LedgerAccount.objects.filter(code__startswith="FA-").delete()
        movement = self.movement(self.card, 8925, description="Office supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=8925,
                           expense_ledger=self.category)
        before = self._chart_state()
        before_counts = self.counts()
        self.assertEqual(LedgerAccount.objects.filter(
            source_account__isnull=False).count(), 0)  # genuinely uncharted

        preview = self.preview(movement, req)

        self.assertEqual(self._chart_state(), before)
        self.assertEqual(LedgerAccount.objects.filter(
            code__in=(f"FA-{self.card.pk}", f"FA-{self.bank.pk}")).count(), 0)
        self.assertTrue(any("no linked ledger account" in item
                            and f"FA-{self.card.pk}" in item
                            for item in preview.blocked),
                        "the preview must name the missing chart link as a blocking "
                        "reason instead of charting the account itself")
        self.assertIsNone(preview.funding_ledger_code)
        self.assertEqual(self.preview_lines(preview), [])
        self.assertEqual(self.counts(), before_counts)

    def test_preview_does_not_relink_an_existing_unlinked_chart_account(self):
        # ensure_chart also *saved* an existing FA-... row that lacked its
        # source_account link. A preview must not perform that link either: the row
        # it finds is used exactly as recorded, and linking stays a reviewed
        # command's act.
        LedgerAccount.objects.filter(code=f"FA-{self.bank.pk}").delete()
        LedgerAccount.objects.create(
            code=f"FA-{self.bank.pk}", label="Business checking",
            category=LEDGER_CATEGORY_ASSET, role=LEDGER_ROLE_ASSET_CASH,
            currency=CURRENCY_USD, posting_allowed=True)
        movement = self.movement(self.bank, -3000, description="Supplier invoice")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=3000,
                           expense_ledger=self.category)
        before = self._chart_state()
        preview = self.preview(movement, req)
        self.assertEqual(self._chart_state(), before)
        self.assertIsNone(
            LedgerAccount.objects.get(code=f"FA-{self.bank.pk}").source_account_id)
        # The preview still derives the accepted lines from the row it found: the
        # missing real-account link changes nothing about this purchase's facts.
        self.assertEqual(preview.blocked, ())
        self.assertEqual(preview.funding_ledger_code, f"FA-{self.bank.pk}")
        self.assertEqual(self.preview_lines(preview), [
            ("5000", JOURNAL_DIRECTION_DEBIT, 3000),
            (f"FA-{self.bank.pk}", JOURNAL_DIRECTION_CREDIT, 3000)])

    def test_confirm_against_an_uncharted_book_refuses_before_any_write(self):
        LedgerAccount.objects.filter(code__startswith="FA-").delete()
        movement = self.movement(self.card, 8925, description="Office supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=8925,
                           expense_ledger=self.category)
        preview = self.preview(movement, req)
        before = self._chart_state()
        before_counts = self.counts()
        with self.assertRaises(StatementClassificationReviewBlocked) as refused:
            self.confirm(movement, req, preview)
        self.assertIn(f"FA-{self.card.pk}", str(refused.exception))
        self.assertIn("no linked ledger account", str(refused.exception))
        self.assertEqual(self._chart_state(), before)
        self.assertEqual(self.counts(), before_counts)

    def test_the_seeded_preview_still_derives_the_accepted_lines_and_writes_nothing(self):
        movement = self.movement(self.card, 8925, description="Office supplier")
        req = self.request(classification=EXPENSE_CLASS_BUSINESS, business_cents=8925,
                           expense_ledger=self.category)
        before = self._chart_state()
        before_counts = self.counts()
        preview = self.preview(movement, req)
        self.assertEqual(preview.blocked, ())
        self.assertEqual(preview.funding_ledger_code, f"FA-{self.card.pk}")
        self.assertEqual(self.preview_lines(preview), [
            ("5000", JOURNAL_DIRECTION_DEBIT, 8925),
            (f"FA-{self.card.pk}", JOURNAL_DIRECTION_CREDIT, 8925)])
        self.assertEqual(self._chart_state(), before)
        self.assertEqual(self.counts(), before_counts)
        # Confirmation still runs through the accepted M5 review, and on a book whose
        # chart is complete it creates no chart row either: it posts exactly what the
        # read-only preview derived.
        result = self.confirm(movement, req, preview)
        self.assertEqual(self.posted_lines(result.posting_record_id),
                         self.preview_lines(preview))
        self.assertEqual(self._chart_state(), before)
