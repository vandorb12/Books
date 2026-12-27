"""M6-004 correction slice: reviewed corrections of already-posted historical
expense items, tested through the real services.

Covers: a split correction previews read-only and then posts the exact reversal of
the revision that stood, the exact replacement lines at the item's own economic
date, and a recomputed opening bridge that leaves the verified anchor balance
exactly what it was; a category correction moves the charge between expense
categories the same way; a business-to-mixed correction adds the owner-draw line
without moving the anchor; a wholly-personal correction on business funding keeps
the charge on the funding account as a reviewed owner draw; the durable batch item,
its expense review and its original posting stay exactly as they were while the
correction row, the revision chain and the evidence lineage record what changed; an
exact replay of a confirmed request (and an identical confirmation under a new
request id) returns the recorded correction and posts nothing new, while a reused
identity carrying different facts conflicts; that replay identity includes the
reviewer, so the same request id and the same rest of the payload submitted by a
different reviewer is refused as a different reviewed decision while the same
reviewer's retry still replays, and an explicitly supplied reviewed_on that differs
from the recorded one is refused while a retry that omits it replays the date the
first confirmation generated even on a later day; a stale preview is refused against
the moved chain and the next correction builds from the recorded corrected basis; a
formally locked period refuses and a reconciled period moves to Needs Recheck with
its prior review retained; a reanchored anchor is refused by name; a bridge failure
mid-correction leaves no partial correction row, no half-corrected event and no
partial bridge; recorded vendor refunds cap the corrected split and pin the category
while they stand; already-billed client purchasing refuses a split change and stands
untouched; funding and date changes are not offered at all; and a recorded
correction row is immutable.

Synthetic fixtures only: no real books, no real statement rows, no network.
"""

from __future__ import annotations

import inspect
import uuid
from datetime import date, timedelta
from unittest import mock

from django.db import transaction
from django.db.models import ProtectedError
from django.db.utils import OperationalError
from django.test import TestCase

from . import historical_expense_corrections as hxcorr
from . import ledger_corrections as corrections
from . import ledger_cutover as cv
from .expense_refunds import confirm_expense_refund, prepare_expense_refund
from .expense_reimbursements import link_expense_to_purchase
from .finalize import finalize_invoice
from .invoices import create_draft
from .models import (
    ACCOUNT_TYPE_CREDIT_CARD,
    EXPENSE_CLASS_BUSINESS,
    EXPENSE_CLASS_MIXED,
    EXPENSE_CLASS_PERSONAL,
    Business,
    Client,
    EvidenceLink,
    ExpenseRefund,
    ExpenseReview,
    HistoricalBackfillBatch,
    HistoricalExpenseBatchItem,
    HistoricalExpenseCorrection,
    HistoricalExpenseCorrectionImmutableError,
    JOURNAL_ENTRY_BRIDGE,
    JOURNAL_ENTRY_CORRECTION,
    JOURNAL_ENTRY_NORMAL,
    JOURNAL_ENTRY_REVERSAL,
    LedgerAccount,
    PeriodImpact,
    PostingRecord,
    RECONCILIATION_LOCKED,
    RECONCILIATION_NEEDS_RECHECK,
    RECONCILIATION_RECONCILED,
)
from .purchases import allocate_purchases_to_draft
from .tests_m6_historical_expense import (
    ANCHOR,
    FORWARD_DATE,
    LOCKED_END,
    LOCKED_START,
    PRE_ANCHOR,
    HistoricalExpenseTestBase,
)

REASON = "I reviewed the statement row again: the split was wrong."
_UNSET = object()


def frozen_date(today: date):
    """A ``datetime.date`` stand-in whose ``today()`` reports ``today``.

    Patched into the seam to make a retry look like it happened on a later day, so
    the date a confirmation *generated* can be separated from a date a caller
    *asserts*.
    """
    return type("FrozenDate", (date,), {"today": classmethod(lambda cls: today)})


class HistoricalExpenseCorrectionTestBase(HistoricalExpenseTestBase):
    """The reviewed-expense fixtures plus the correction seam's own helpers."""

    def posted_item(self, account, amount_cents, *, business_cents, personal_cents=0,
                    on=PRE_ANCHOR, ledger=_UNSET, description="Old supplier"):
        """A confirmed historical expense batch item, posted through the real seam.

        Register polarity is the register's own: a charge on a card is positive,
        a purchase from a cash account is negative. A card anchors at a verified
        zero balance, as the accepted M6-004 fixtures do.
        """
        on_card = account.account_type == ACCOUNT_TYPE_CREDIT_CARD
        self.checkpoint(account, balance=0 if on_card else 100000)
        movement = self.movement(
            account, amount_cents if on_card else -amount_cents, on=on,
            description=description)
        req = self.request(
            classification=EXPENSE_CLASS_MIXED if personal_cents else EXPENSE_CLASS_BUSINESS,
            business_cents=business_cents, personal_cents=personal_cents,
            expense_ledger=self.category if ledger is _UNSET else ledger,
            capture_date=on, vendor=description)
        preview = self.preview(movement, req)
        self.assertTrue(preview.ok, preview.blocked)
        self.confirm(movement, req, preview)
        return HistoricalExpenseBatchItem.objects.get(movement=movement)

    # --- the correction seam ------------------------------------------------------
    def prepare(self, item, *, classification, business_cents, personal_cents,
                ledger=_UNSET, reason=REASON, request_id=None):
        ledger_obj = self.category if ledger is _UNSET else ledger
        return hxcorr.prepare_historical_expense_correction(
            item.pk if hasattr(item, "pk") else item, request_id=request_id or uuid.uuid4(),
            classification=classification, business_cents=business_cents,
            personal_cents=personal_cents,
            expense_ledger_id=ledger_obj.pk if ledger_obj is not None else None,
            reason=reason)

    def confirm_correction(self, item, plan, *, request_id=None, reviewer="synthetic owner",
                           reason=None, reviewed_on=_UNSET):
        return hxcorr.confirm_historical_expense_correction(
            item.pk, request_id=request_id or plan.request_id,
            classification=plan.classification, business_cents=plan.business_cents,
            personal_cents=plan.personal_cents,
            expense_ledger_id=plan.expense_ledger.pk if plan.expense_ledger is not None else None,
            reviewer=reviewer, reason=reason or plan.reason,
            expected_digest=plan.digest,
            **({} if reviewed_on is _UNSET else {"reviewed_on": reviewed_on}))

    # --- reads --------------------------------------------------------------------
    def built_lines(self, lines):
        """PostingLine objects or plan dicts -> {(code, direction, amount_cents)}."""
        def account_id(line):
            return line.account_id if hasattr(line, "account_id") else line["account_id"]

        def direction(line):
            return line.direction if hasattr(line, "direction") else line["direction"]

        def cents(line):
            return line.amount_cents if hasattr(line, "amount_cents") else line["amount_cents"]

        codes = {la.pk: la.code for la in LedgerAccount.objects.filter(
            pk__in={account_id(line) for line in lines})}
        return {(codes[account_id(line)], direction(line), cents(line)) for line in lines}

    def bridge_snapshot(self, bridge):
        if bridge is None:
            return None
        return sorted((line["code"], line["direction"], line["amount_cents"])
                      for line in bridge["lines"])

    def chain(self, event_key):
        return list(PostingRecord.objects.filter(event_key=event_key)
                    .order_by("revision")
                    .values_list("revision", "entry__entry_type"))

    def current_entry(self, event_key):
        record = (PostingRecord.objects.filter(event_key=event_key)
                  .select_related("entry").order_by("-revision").first())
        return record.entry

    def correction_count(self):
        return HistoricalExpenseCorrection.objects.count()


# ---------------------------------------------------------------------------
# What one reviewed historical expense correction posts
# ---------------------------------------------------------------------------

class HistoricalExpenseCorrectionPostingTests(HistoricalExpenseCorrectionTestBase):
    """Exact old/new journal and bridge lines, and the preserved anchor."""

    def test_split_correction_previews_read_only_then_posts_the_exact_chain(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        card_code = self.card_code
        original_entry_id = item.entry_id
        original_bridge_entry_id = item.bridge_entry_id
        original_lines = self.entry_lines(item.entry_id)
        original_bridge_lines = self.entry_lines(item.bridge_entry_id)
        anchor_net_before = self.ledger_net("3000")

        plan = self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                            business_cents=7000, personal_cents=3000)
        before = self.counts()
        self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                     business_cents=7000, personal_cents=3000)
        self.assertEqual(self.counts(), before, "the preview wrote something")

        # The preview names the exact reversal of the revision that stood and the
        # exact replacement the confirmation will post.
        self.assertEqual(
            self.built_lines(plan.reversal_lines),
            {("5000", "credit", 6000), ("3200", "credit", 4000),
             (card_code, "debit", 10000)})
        self.assertEqual(
            self.built_lines(plan.replacement_lines),
            {("5000", "debit", 7000), ("3200", "debit", 3000),
             (card_code, "credit", 10000)})
        # The bridge net is unchanged, so the previewed bridge *is* the executed one.
        self.assertEqual(self.bridge_snapshot(plan.bridge_before),
                         [("3000", "credit", 10000), (card_code, "debit", 10000)])
        self.assertEqual(self.bridge_snapshot(plan.bridge_after),
                         self.bridge_snapshot(plan.bridge_before))
        self.assertEqual(plan.economic_date, item.economic_date)
        self.assertEqual(plan.checkpoint["closing_date"], ANCHOR.isoformat())
        self.assertEqual(plan.checkpoint["closing_balance_cents"], 0)
        self.assertFalse(plan.needs_recheck)
        self.assertEqual(plan.amount_cents, 10000)

        recorded = self.confirm_correction(item, plan)

        # The durable correction row: what stood, what was reviewed, what posted.
        self.assertEqual(recorded.previous_revision, 1)
        self.assertEqual(recorded.revision, 3)
        self.assertEqual(recorded.event_key, item.event_key)
        self.assertEqual(recorded.previous_classification, EXPENSE_CLASS_MIXED)
        self.assertEqual(recorded.classification, EXPENSE_CLASS_MIXED)
        self.assertEqual((recorded.previous_business_cents, recorded.previous_personal_cents),
                         (6000, 4000))
        self.assertEqual((recorded.business_cents, recorded.personal_cents), (7000, 3000))
        self.assertEqual(recorded.amount_cents, 10000)
        self.assertEqual(recorded.economic_date, PRE_ANCHOR)
        self.assertEqual(recorded.expense_ledger_id, self.category.pk)
        self.assertEqual(recorded.previous_expense_ledger_id, self.category.pk)
        self.assertEqual(recorded.batch_id, item.batch_id)
        self.assertEqual(recorded.expense_review_id, item.expense_review_id)
        self.assertEqual(recorded.funding_account_id, self.card.pk)
        self.assertEqual(recorded.target_posting.revision, 1)
        self.assertEqual(recorded.posting_record.revision, 3)
        self.assertEqual(recorded.entry_id, self.current_entry(item.event_key).pk)
        self.assertEqual(recorded.correction_signature, plan.digest)

        # Exact revision chain: original, reversal, replacement — at the item's own
        # economic date, never a caller's date.
        self.assertEqual(self.chain(item.event_key),
                         [(1, JOURNAL_ENTRY_NORMAL), (2, JOURNAL_ENTRY_REVERSAL),
                          (3, JOURNAL_ENTRY_CORRECTION)])
        replacement = self.current_entry(item.event_key)
        self.assertEqual(replacement.economic_date, PRE_ANCHOR)
        self.assertEqual(self.entry_lines(replacement.pk),
                         sorted(self.built_lines(plan.replacement_lines)))
        self.assert_balanced(replacement.pk)

        # The bridge chain is corrected too, at the anchor date, and the verified
        # anchor balance is exactly what the checkpoint verified.
        bridge_key = cv._bridge_event_key(item.event_key)
        self.assertEqual(self.chain(bridge_key),
                         [(1, JOURNAL_ENTRY_BRIDGE), (2, JOURNAL_ENTRY_REVERSAL),
                          (3, JOURNAL_ENTRY_CORRECTION)])
        new_bridge = self.current_entry(bridge_key)
        self.assertEqual(new_bridge.economic_date, ANCHOR)
        self.assertEqual(self.entry_lines(new_bridge.pk),
                         [("3000", "credit", 10000), (card_code, "debit", 10000)])
        self.assertEqual(self.ledger_net(card_code), 0)
        self.assertEqual(self.ledger_net("3000"), anchor_net_before)
        self.assertEqual(self.ledger_net("5000"), 7000)
        self.assertEqual(self.ledger_net("3200"), 3000)
        self.assertEqual(recorded.bridge_entry_id, new_bridge.pk)

        # The durable item and its original review stand exactly as reviewed.
        item.refresh_from_db()
        self.assertEqual(item.entry_id, original_entry_id)
        self.assertEqual(item.bridge_entry_id, original_bridge_entry_id)
        self.assertEqual(self.entry_lines(item.entry_id), original_lines)
        self.assertEqual(self.entry_lines(item.bridge_entry_id), original_bridge_lines)
        review = ExpenseReview.objects.get(pk=item.expense_review_id)
        self.assertEqual((review.business_cents, review.personal_cents), (6000, 4000))

        # The replacement revision carries the lineage forward: the register rows,
        # the reviewed batch, and this correction's own request.
        batch = HistoricalBackfillBatch.objects.get(pk=item.batch_id)
        links = {(link.kind, link.ref) for link in EvidenceLink.objects.filter(
            posting_record__event_key=item.event_key, posting_record__revision=3)}
        for source_row_id in item.movement.sources.values_list("source_row_id", flat=True):
            self.assertIn(("csv_row", str(source_row_id)), links)
        self.assertIn(("historical_expense_review", batch.batch_key), links)
        self.assertIn(("historical_expense_correction", str(plan.request_id)), links)

        # The preserved auditable facts name the exact old and new lines.
        facts = recorded.reviewed_facts
        self.assertEqual([list(row) for row in facts["superseded"]["lines"]],
                         [list(row) for row in original_lines])
        self.assertEqual([list(row) for row in facts["corrected_decision"]["lines"]],
                         [list(row) for row in sorted(self.built_lines(plan.replacement_lines))])
        self.assertEqual([list(row) for row in facts["reversal_lines"]],
                         [list(row) for row in sorted(self.built_lines(plan.reversal_lines))])
        self.assertTrue(facts["anchor"]["preserved_by_bridge"])
        self.assertEqual(facts["anchor"]["current_checkpoint"]["closing_balance_cents"], 0)
        self.assertEqual(facts["funding"]["unchanged"], True)

    def test_category_correction_moves_the_charge_to_another_expense_category(self):
        item = self.posted_item(self.bank, 79500, business_cents=79500)
        fees = LedgerAccount.objects.get(code="5100")

        plan = self.prepare(item, classification=EXPENSE_CLASS_BUSINESS,
                            business_cents=79500, personal_cents=0, ledger=fees,
                            reason="The charge was a processing fee, not a supply.")
        self.assertEqual(
            self.built_lines(plan.replacement_lines),
            {("5100", "debit", 79500), (self.bank_code, "credit", 79500)})

        recorded = self.confirm_correction(item, plan)

        self.assertEqual(recorded.expense_ledger_id, fees.pk)
        self.assertEqual(recorded.previous_expense_ledger_id, self.category.pk)
        replacement = self.current_entry(item.event_key)
        self.assertEqual(self.entry_lines(replacement.pk),
                         sorted([("5100", "debit", 79500), (self.bank_code, "credit", 79500)]))
        # The verified anchor balance is exactly what the checkpoint verified, and
        # the charge now sits in the reviewed category.
        self.assertEqual(self.ledger_net(self.bank_code), 100000)
        self.assertEqual(self.ledger_net("5000"), 0)
        self.assertEqual(self.ledger_net("5100"), 79500)
        # The original posting chain still stands under the correction chain.
        self.assertEqual(self.chain(item.event_key),
                         [(1, JOURNAL_ENTRY_NORMAL), (2, JOURNAL_ENTRY_REVERSAL),
                          (3, JOURNAL_ENTRY_CORRECTION)])
        self.assertEqual(self.entry_lines(item.entry_id),
                         sorted([("5000", "debit", 79500), (self.bank_code, "credit", 79500)]))
        self.assertEqual(recorded.reviewed_facts["corrected_decision"]["expense_ledger"]["code"],
                         "5100")

    def test_business_to_mixed_correction_adds_the_owner_draw_without_moving_anchor(self):
        item = self.posted_item(self.bank, 10000, business_cents=10000)
        plan = self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                            business_cents=6000, personal_cents=4000)
        self.assertEqual(
            self.built_lines(plan.replacement_lines),
            {("5000", "debit", 6000), ("3200", "debit", 4000),
             (self.bank_code, "credit", 10000)})
        self.assertEqual(self.bridge_snapshot(plan.bridge_after),
                         self.bridge_snapshot(plan.bridge_before))

        recorded = self.confirm_correction(item, plan)
        self.assertEqual(recorded.previous_classification, EXPENSE_CLASS_BUSINESS)
        self.assertEqual(recorded.classification, EXPENSE_CLASS_MIXED)
        self.assertEqual(self.ledger_net(self.bank_code), 100000)
        self.assertEqual(self.ledger_net("3200"), 4000)
        self.assert_balanced(recorded.entry_id)

    def test_wholly_personal_correction_on_business_funding_keeps_the_draw_bridge(self):
        # A business-funded charge corrected to wholly personal use: the charge
        # still credits the funding account and the whole amount becomes a reviewed
        # owner draw — the anchor stays intact and the expense category empties.
        item = self.posted_item(self.bank, 79500, business_cents=79500)
        plan = self.prepare(item, classification=EXPENSE_CLASS_PERSONAL,
                            business_cents=0, personal_cents=79500, ledger=None)
        self.assertEqual(
            self.built_lines(plan.replacement_lines),
            {("3200", "debit", 79500), (self.bank_code, "credit", 79500)})

        recorded = self.confirm_correction(item, plan)
        self.assertIsNone(recorded.expense_ledger_id)
        self.assertEqual(recorded.previous_expense_ledger_id, self.category.pk)
        self.assertEqual(self.ledger_net(self.bank_code), 100000)
        self.assertEqual(self.ledger_net("5000"), 0)
        self.assertEqual(self.ledger_net("3200"), 79500)
        self.assertEqual(self.entry_lines(recorded.entry_id),
                         [("3200", "debit", 79500), (self.bank_code, "credit", 79500)])


# ---------------------------------------------------------------------------
# Replay, staleness and identity
# ---------------------------------------------------------------------------

class HistoricalExpenseCorrectionReplayTests(HistoricalExpenseCorrectionTestBase):
    """Replays post nothing new; stale or conflicting identities are refused."""

    def test_exact_replay_returns_the_recorded_correction_and_posts_nothing_new(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        plan = self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                            business_cents=7000, personal_cents=3000)
        recorded = self.confirm_correction(item, plan)
        after = self.counts()

        again = self.confirm_correction(item, plan)
        self.assertEqual(again.pk, recorded.pk)
        self.assertEqual(self.counts(), after, "the replay posted or recorded something")

        # An identical confirmation under a new request id recognizes the stored
        # correction through its confirmed signature.
        third = self.confirm_correction(item, plan, request_id=uuid.uuid4())
        self.assertEqual(third.pk, recorded.pk)
        self.assertEqual(self.counts(), after)
        self.assertEqual(self.chain(item.event_key),
                         [(1, JOURNAL_ENTRY_NORMAL), (2, JOURNAL_ENTRY_REVERSAL),
                          (3, JOURNAL_ENTRY_CORRECTION)])
        self.assertEqual(self.correction_count(), 1)
        self.assertEqual(self.ledger_net(self.card_code), 0)

    def test_reused_identity_with_different_facts_conflicts(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        plan = self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                            business_cents=7000, personal_cents=3000)
        recorded = self.confirm_correction(item, plan)
        after = self.counts()

        with self.assertRaises(hxcorr.HistoricalExpenseCorrectionConflict):
            self.confirm_correction(item, plan, reason="A different reason on the same request id.")
        self.assertEqual(self.counts(), after)
        self.assertEqual(self.correction_count(), 1)
        self.assertEqual(HistoricalExpenseCorrection.objects.get().pk, recorded.pk)

        # The same request id cannot correct a second item either.
        other = self.posted_item(self.bank, 4000, business_cents=4000)
        with self.assertRaisesRegex(hxcorr.HistoricalExpenseCorrectionConflict,
                                    "different historical expense item"):
            hxcorr.confirm_historical_expense_correction(
                other.pk, request_id=plan.request_id, classification=EXPENSE_CLASS_MIXED,
                business_cents=2000, personal_cents=2000, expense_ledger_id=self.category.pk,
                reviewer="synthetic owner", reason=REASON, expected_digest=plan.digest)
        self.assertEqual(self.correction_count(), 1)

    def test_a_different_reviewer_cannot_replay_a_recorded_confirmation(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        plan = self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                            business_cents=7000, personal_cents=3000)
        recorded = self.confirm_correction(item, plan)
        after = self.counts()

        # The same request id and the same rest of the payload, but a different
        # reviewer: that states a different reviewed decision, so it is refused
        # rather than silently treated as the recorded confirmation.
        with self.assertRaisesRegex(hxcorr.HistoricalExpenseCorrectionConflict,
                                    "different reviewer"):
            self.confirm_correction(item, plan, reviewer="a second synthetic reviewer")

        # A fresh request id is not a way around it either. The confirmed signature
        # still finds the recorded row, and that row names who reviewed it.
        with self.assertRaisesRegex(hxcorr.HistoricalExpenseCorrectionConflict,
                                    "different reviewer"):
            self.confirm_correction(item, plan, request_id=uuid.uuid4(),
                                    reviewer="a second synthetic reviewer")

        self.assertEqual(self.counts(), after, "a refused reviewer replay changed the books")
        self.assertEqual(self.correction_count(), 1)
        self.assertEqual(HistoricalExpenseCorrection.objects.get().pk, recorded.pk)
        self.assertEqual(self.chain(item.event_key),
                         [(1, JOURNAL_ENTRY_NORMAL), (2, JOURNAL_ENTRY_REVERSAL),
                          (3, JOURNAL_ENTRY_CORRECTION)])

        # The same reviewer still replays, and stray whitespace names that reviewer
        # rather than a new one.
        again = self.confirm_correction(item, plan, reviewer="  synthetic   owner ")
        self.assertEqual(again.pk, recorded.pk)
        self.assertEqual(self.confirm_correction(item, plan, request_id=uuid.uuid4(),
                                                 reviewer=" synthetic owner").pk, recorded.pk)
        self.assertEqual(self.counts(), after)
        self.assertEqual(self.correction_count(), 1)

    def test_an_asserted_reviewed_on_that_differs_from_the_recorded_one_conflicts(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        plan = self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                            business_cents=7000, personal_cents=3000)
        recorded_on = date(2026, 11, 20)
        recorded = self.confirm_correction(item, plan, reviewed_on=recorded_on)
        self.assertEqual(recorded.reviewed_on, recorded_on)
        after = self.counts()

        # Same reviewer, same facts, a different asserted reviewed date: the
        # submission states a different reviewed decision, on either lookup path.
        for attempt in ({"reviewed_on": date(2026, 11, 21)},
                        {"request_id": uuid.uuid4(), "reviewed_on": date(2026, 11, 21)}):
            with self.assertRaisesRegex(hxcorr.HistoricalExpenseCorrectionConflict,
                                        "reviewed on 2026-11-20"):
                self.confirm_correction(item, plan, **attempt)

        self.assertEqual(self.counts(), after, "a refused reviewed_on replay changed the books")
        self.assertEqual(self.correction_count(), 1)
        row = HistoricalExpenseCorrection.objects.get()
        self.assertEqual(row.pk, recorded.pk)
        self.assertEqual(row.reviewed_on, recorded_on)

        # Asserting the recorded date, or asserting no date at all, replays it.
        self.assertEqual(self.confirm_correction(item, plan,
                                                 reviewed_on=recorded_on).pk, recorded.pk)
        self.assertEqual(self.confirm_correction(item, plan).pk, recorded.pk)
        self.assertEqual(self.confirm_correction(item, plan, request_id=uuid.uuid4()).pk,
                         recorded.pk)
        self.assertEqual(self.counts(), after)
        self.assertEqual(self.correction_count(), 1)

    def test_a_retry_that_omits_reviewed_on_replays_the_date_first_recorded(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        plan = self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                            business_cents=7000, personal_cents=3000)
        recorded = self.confirm_correction(item, plan)
        first_day = recorded.reviewed_on
        self.assertEqual(first_day, date.today())
        after = self.counts()

        # A retry on a later day that still omits reviewed_on replays the recorded
        # correction, with the date its first confirmation generated.
        later = first_day + timedelta(days=9)
        with mock.patch.object(hxcorr, "date", frozen_date(later)):
            again = self.confirm_correction(item, plan)
            third = self.confirm_correction(item, plan, request_id=uuid.uuid4())
        self.assertEqual(again.pk, recorded.pk)
        self.assertEqual(third.pk, recorded.pk)
        self.assertEqual(self.counts(), after, "a cross-day replay posted or recorded something")
        row = HistoricalExpenseCorrection.objects.get()
        self.assertEqual(row.pk, recorded.pk)
        self.assertEqual(row.reviewed_on, first_day, "the replay rewrote the reviewed date")
        self.assertEqual(self.correction_count(), 1)

        # Asserting that later day is a different reviewed decision, not a replay.
        with self.assertRaisesRegex(hxcorr.HistoricalExpenseCorrectionConflict,
                                    "reviewed on"):
            self.confirm_correction(item, plan, reviewed_on=later)
        self.assertEqual(self.correction_count(), 1)
        self.assertEqual(HistoricalExpenseCorrection.objects.get().reviewed_on, first_day)
        self.assertEqual(self.counts(), after)

    def test_stale_preview_is_refused_and_the_next_correction_uses_the_recorded_basis(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        stale = self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                             business_cents=8000, personal_cents=2000)

        first_plan = self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                                  business_cents=7000, personal_cents=3000)
        first = self.confirm_correction(item, first_plan)
        after_first = self.counts()

        # The preview issued before the first correction no longer matches the chain
        # that stands: it is refused, and nothing is changed.
        with self.assertRaises(hxcorr.HistoricalExpenseCorrectionStale):
            self.confirm_correction(item, stale)
        self.assertEqual(self.counts(), after_first)
        self.assertEqual(self.correction_count(), 1)
        self.assertEqual(self.chain(item.event_key),
                         [(1, JOURNAL_ENTRY_NORMAL), (2, JOURNAL_ENTRY_REVERSAL),
                          (3, JOURNAL_ENTRY_CORRECTION)])

        # A fresh preview against the chain that now stands succeeds, and the
        # recorded corrected split becomes the new recorded basis.
        second_plan = self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                                   business_cents=8000, personal_cents=2000)
        second = self.confirm_correction(item, second_plan)
        self.assertEqual(second.previous_revision, first.revision)
        self.assertEqual((second.previous_business_cents, second.previous_personal_cents),
                         (7000, 3000))
        self.assertEqual((second.business_cents, second.personal_cents), (8000, 2000))
        self.assertEqual(self.chain(item.event_key),
                         [(1, JOURNAL_ENTRY_NORMAL), (2, JOURNAL_ENTRY_REVERSAL),
                          (3, JOURNAL_ENTRY_CORRECTION), (4, JOURNAL_ENTRY_REVERSAL),
                          (5, JOURNAL_ENTRY_CORRECTION)])
        self.assertEqual(self.ledger_net(self.card_code), 0)
        self.assertEqual(self.ledger_net("5000"), 8000)
        self.assertEqual(self.ledger_net("3200"), 2000)
        self.assertEqual(self.correction_count(), 2)

    def test_nothing_to_correct_is_refused(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        with self.assertRaisesRegex(hxcorr.HistoricalExpenseCorrectionError,
                                    "Nothing to correct"):
            self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                         business_cents=6000, personal_cents=4000)
        self.assertEqual(self.correction_count(), 0)
        self.assertEqual(self.chain(item.event_key), [(1, JOURNAL_ENTRY_NORMAL)])

    def test_funding_and_date_changes_are_not_offered_at_all(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        params = inspect.signature(hxcorr.confirm_historical_expense_correction).parameters
        for forbidden in ("funding_account_id", "capture_date", "economic_date", "event_key",
                          "revision", "replacement_lines", "lines", "account_id"):
            self.assertNotIn(forbidden, params)
        plan = self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                            business_cents=7000, personal_cents=3000)
        self.assertEqual(plan.funding_account.pk, item.batch.account_id)
        self.assertEqual(plan.economic_date, item.economic_date)
        self.assertEqual(plan.batch_anchor["closing_balance_cents"], 0)
        self.assertEqual(plan.batch_anchor["anchor_date"], ANCHOR.isoformat())

        # A split that does not add up to the recorded gross is refused by name.
        with self.assertRaisesRegex(hxcorr.HistoricalExpenseCorrectionError, "does not match"):
            self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                         business_cents=7000, personal_cents=2000)
        # A business part with no expense category is refused by name.
        with self.assertRaisesRegex(hxcorr.HistoricalExpenseCorrectionError,
                                    "requires an expense ledger"):
            self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                         business_cents=7000, personal_cents=3000, ledger=None)
        # A non-expense category is refused, and so is a missing one.
        with self.assertRaisesRegex(hxcorr.HistoricalExpenseCorrectionError,
                                    "not an expense category"):
            self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                         business_cents=7000, personal_cents=3000, ledger=self.draws)
        self.assertEqual(self.correction_count(), 0)
        self.assertEqual(self.chain(item.event_key), [(1, JOURNAL_ENTRY_NORMAL)])

    def test_an_unknown_item_or_request_identity_is_refused_without_writing(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        plan = self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                            business_cents=7000, personal_cents=3000)
        before = self.counts()
        with self.assertRaisesRegex(hxcorr.HistoricalExpenseCorrectionUnresolved,
                                    "does not exist"):
            self.prepare(HistoricalExpenseBatchItem.objects.order_by("-pk").first().pk + 4242,
                         classification=EXPENSE_CLASS_MIXED,
                         business_cents=7000, personal_cents=3000)
        with self.assertRaisesRegex(hxcorr.HistoricalExpenseCorrectionUnresolved,
                                    "not a valid UUID"):
            hxcorr.confirm_historical_expense_correction(
                item.pk, request_id="not-a-uuid", classification=EXPENSE_CLASS_MIXED,
                business_cents=7000, personal_cents=3000, expense_ledger_id=self.category.pk,
                reviewer="synthetic owner", reason=REASON, expected_digest=plan.digest)
        with self.assertRaisesRegex(hxcorr.HistoricalExpenseCorrectionUnresolved,
                                    "64-character hex digest"):
            hxcorr.confirm_historical_expense_correction(
                item.pk, request_id=uuid.uuid4(), classification=EXPENSE_CLASS_MIXED,
                business_cents=7000, personal_cents=3000, expense_ledger_id=self.category.pk,
                reviewer="synthetic owner", reason=REASON, expected_digest="nope")
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.correction_count(), 0)


# ---------------------------------------------------------------------------
# Periods, anchors and rollback
# ---------------------------------------------------------------------------

class HistoricalExpenseCorrectionBoundaryTests(HistoricalExpenseCorrectionTestBase):
    """Locked periods, moved anchors and a failed bridge leave nothing partial."""

    def test_locked_period_refuses_and_reconciled_period_moves_to_needs_recheck(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        period = self.reconcile(self.card, RECONCILIATION_LOCKED,
                                start=LOCKED_START, end=LOCKED_END)
        with self.assertRaisesRegex(hxcorr.HistoricalExpenseCorrectionBlocked,
                                    "formally locked"):
            self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                         business_cents=7000, personal_cents=3000)
        # A confirmation cannot get around the preview guard either.
        with self.assertRaisesRegex(hxcorr.HistoricalExpenseCorrectionBlocked,
                                    "formally locked"):
            hxcorr.confirm_historical_expense_correction(
                item.pk, request_id=uuid.uuid4(), classification=EXPENSE_CLASS_MIXED,
                business_cents=7000, personal_cents=3000, expense_ledger_id=self.category.pk,
                reviewer="synthetic owner", reason=REASON, expected_digest="0" * 64)
        self.assertEqual(self.correction_count(), 0)
        self.assertEqual(self.chain(item.event_key), [(1, JOURNAL_ENTRY_NORMAL)])
        period.refresh_from_db()
        self.assertEqual(period.status, RECONCILIATION_LOCKED)

        period.status = RECONCILIATION_RECONCILED
        period.save()
        plan = self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                            business_cents=7000, personal_cents=3000)
        self.assertTrue(plan.needs_recheck)
        self.assertTrue(any(row.status == RECONCILIATION_RECONCILED for row in plan.reconciliations))
        self.assertTrue(plan.digest)

        self.confirm_correction(item, plan)
        period.refresh_from_db()
        self.assertEqual(period.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(period.prior_review["status"], RECONCILIATION_RECONCILED)
        self.assertEqual(period.prior_review["reviewed_by"], "synthetic owner")
        self.assertEqual(self.ledger_net(self.card_code), 0)

    def test_reanchored_anchor_is_refused_by_name(self):
        item = self.posted_item(self.bank, 79500, business_cents=79500)
        cv.reanchor(
            account=self.bank, new_anchor_date=date(2026, 9, 30),
            new_closing_balance_cents=120000, reviewer="synthetic owner",
            reason="A newer verified statement replaces the old anchor.",
            source_ref={"kind": "statement", "ref": "synthetic-reanchor-2026-09-30"})
        before = self.counts()
        with self.assertRaisesRegex(hxcorr.HistoricalExpenseCorrectionBlocked,
                                    "opening anchor of Business checking has moved"):
            self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                         business_cents=47500, personal_cents=32000)
        self.assertEqual(self.correction_count(), 0)
        self.assertEqual(self.counts(), before, "the refused correction wrote something")
        self.assertEqual(self.chain(item.event_key), [(1, JOURNAL_ENTRY_NORMAL)])

    def test_failed_bridge_correction_rolls_back_the_whole_unit(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        plan = self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                            business_cents=7000, personal_cents=3000)
        bridge_key = cv._bridge_event_key(item.event_key)
        before = self.counts()
        original_event_chain = self.chain(item.event_key)
        original_bridge_chain = self.chain(bridge_key)
        real = corrections.reverse_and_replace

        def bridge_fails(event_key, **kwargs):
            if event_key == bridge_key:
                raise OperationalError("database table is locked")
            return real(event_key, **kwargs)

        with mock.patch.object(corrections, "reverse_and_replace", side_effect=bridge_fails):
            with self.assertRaises(hxcorr.HistoricalExpenseCorrectionConflict):
                self.confirm_correction(item, plan)

        # Nothing partial survived: no correction row, no half-corrected event, no
        # partial bridge, no evidence link, no period mark.
        self.assertEqual(self.correction_count(), 0)
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.chain(item.event_key), original_event_chain)
        self.assertEqual(self.chain(bridge_key), original_bridge_chain)
        self.assertEqual(PeriodImpact.objects.filter(event_key=item.event_key).count(), 0)
        self.assertEqual(self.ledger_net(self.card_code), 0)
        self.assertEqual(self.ledger_net("5000"), 6000)

    def test_period_impact_is_recorded_for_the_corrected_revisions(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        plan = self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                            business_cents=7000, personal_cents=3000)
        recorded = self.confirm_correction(item, plan)

        impacts = list(PeriodImpact.objects.filter(
            event_key=item.event_key, revision=recorded.revision))
        self.assertEqual(len(impacts), 1)
        self.assertEqual(impacts[0].strategy, "reverse_and_replace")
        self.assertEqual(impacts[0].date_from, PRE_ANCHOR)
        self.assertLessEqual(impacts[0].date_to, ANCHOR)
        self.assertIn("5000", impacts[0].account_codes)
        # The bridge revision carries its own period impact at the anchor date.
        bridge_impact = PeriodImpact.objects.get(
            event_key=cv._bridge_event_key(item.event_key), revision=recorded.revision)
        self.assertEqual(bridge_impact.date_from, ANCHOR)


# ---------------------------------------------------------------------------
# Prior history guards: recorded refunds and issued billing
# ---------------------------------------------------------------------------

class HistoricalExpenseCorrectionPriorHistoryTests(HistoricalExpenseCorrectionTestBase):
    """Refunds and billing are authoritative prior history, never adjusted."""

    def refund(self, item, *, business_cents, personal_cents):
        facts = {
            "request_id": uuid.uuid4(), "destination_account_id": self.card.pk,
            "received_on": FORWARD_DATE,
            "amount_cents": business_cents + personal_cents,
            "business_cents": business_cents, "personal_cents": personal_cents,
            "reason": "Vendor credited part of the order",
        }
        capture = item.expense_review.capture
        return confirm_expense_refund(
            capture.pk, **facts, actor="synthetic owner",
            expected_digest=prepare_expense_refund(capture.pk, **facts).digest)

    def test_recorded_refunds_limit_the_corrected_split_and_pin_the_category(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        refund = self.refund(item, business_cents=3000, personal_cents=2000)
        refund_entry_lines = self.entry_lines(refund.posting_record.entry_id)
        bridge_key = cv._bridge_event_key(item.event_key)
        before = self.counts()

        # A split below the recorded refund cents would leave the refund unsupported.
        with self.assertRaisesRegex(hxcorr.HistoricalExpenseCorrectionBlocked,
                                    "recorded business"):
            self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                         business_cents=2000, personal_cents=8000)
        # A category change while a business refund stands would move the charge away
        # from the category the refund was credited against.
        fees = LedgerAccount.objects.get(code="5100")
        with self.assertRaisesRegex(hxcorr.HistoricalExpenseCorrectionBlocked,
                                    "recorded vendor refunds credited"):
            self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                         business_cents=6000, personal_cents=4000, ledger=fees)
        self.assertEqual(self.correction_count(), 0)
        self.assertEqual(self.counts(), before, "the refused corrections wrote something")
        self.assertEqual(self.chain(item.event_key), [(1, JOURNAL_ENTRY_NORMAL)])

        # A split correction that stays above the recorded refunds, in the category
        # they were credited to, still previews and confirms.
        plan = self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                            business_cents=5000, personal_cents=5000)
        self.assertEqual(plan.refunded_cents, (5000, 3000, 2000))
        self.assertEqual(plan.remaining_cents, (5000, 3000, 2000))
        recorded = self.confirm_correction(item, plan)
        self.assertEqual((recorded.business_cents, recorded.personal_cents), (5000, 5000))
        self.assertEqual(recorded.reviewed_facts["refunded_cents"], [5000, 3000, 2000])

        # The recorded refund, its own posting and the item's bridge are untouched.
        refund.refresh_from_db()
        self.assertEqual(self.entry_lines(refund.posting_record.entry_id), refund_entry_lines)
        self.assertEqual(ExpenseRefund.objects.count(), 1)
        self.assertEqual(self.chain(bridge_key),
                         [(1, JOURNAL_ENTRY_BRIDGE), (2, JOURNAL_ENTRY_REVERSAL),
                          (3, JOURNAL_ENTRY_CORRECTION)])
        # The expense category now carries the corrected business part minus the
        # recorded refund's own credit: 5000 corrected - 3000 refunded.
        self.assertEqual(self.ledger_net("5000"), 2000)

    def test_billed_recoverable_refuses_a_split_change_and_stands_untouched(self):
        Business.objects.create(name="Synthetic IT")
        client = Client.objects.create(name="Synthetic customer")
        item = self.posted_item(self.card, 10000, business_cents=10000,
                                description="Client-bought part")
        capture = item.expense_review.capture
        purchase = link_expense_to_purchase(capture.pk, client_id=client.pk)
        invoice = create_draft(client)
        allocate_purchases_to_draft(invoice, [purchase])
        finalize_invoice(invoice, date(2026, 12, 1))

        with self.assertRaisesRegex(hxcorr.HistoricalExpenseCorrectionBlocked,
                                    "issued billing"):
            self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                         business_cents=8000, personal_cents=2000)
        # The confirmation re-derives the same refusal; no partial write happens.
        with self.assertRaisesRegex(hxcorr.HistoricalExpenseCorrectionBlocked,
                                    "issued billing"):
            hxcorr.confirm_historical_expense_correction(
                item.pk, request_id=uuid.uuid4(), classification=EXPENSE_CLASS_MIXED,
                business_cents=8000, personal_cents=2000, expense_ledger_id=self.category.pk,
                reviewer="synthetic owner", reason=REASON, expected_digest="0" * 64)
        self.assertEqual(self.correction_count(), 0)
        self.assertEqual(self.chain(item.event_key), [(1, JOURNAL_ENTRY_NORMAL)])

        # The billing itself is untouched.
        invoice.refresh_from_db()
        purchase.refresh_from_db()
        self.assertEqual(invoice.status, "finalized")
        self.assertEqual(purchase.allocations.count(), 1)

    def test_a_split_that_leaves_the_billed_part_untouched_is_not_a_conflict(self):
        Business.objects.create(name="Synthetic IT")
        client = Client.objects.create(name="Synthetic customer")
        item = self.posted_item(self.card, 10000, business_cents=10000,
                                description="Client-bought part")
        capture = item.expense_review.capture
        purchase = link_expense_to_purchase(capture.pk, client_id=client.pk)
        invoice = create_draft(client)
        allocate_purchases_to_draft(invoice, [purchase])
        fees = LedgerAccount.objects.get(code="5100")

        # The business part the billing recovers on is unchanged, so a category-only
        # correction previews; the recorded billing is named as unchanged context.
        plan = self.prepare(item, classification=EXPENSE_CLASS_BUSINESS,
                            business_cents=10000, personal_cents=0, ledger=fees)
        self.assertIsNone(plan.billing_conflict)
        recorded = self.confirm_correction(item, plan)
        self.assertEqual(recorded.expense_ledger_id, fees.pk)
        invoice.refresh_from_db()
        purchase.refresh_from_db()
        self.assertEqual(invoice.status, "draft")
        self.assertEqual(purchase.allocations.count(), 1)
        self.assertEqual(self.ledger_net("5100"), 10000)
        self.assertEqual(self.ledger_net(self.card_code), 0)


# ---------------------------------------------------------------------------
# The durable correction row is immutable
# ---------------------------------------------------------------------------

class HistoricalExpenseCorrectionImmutabilityTests(HistoricalExpenseCorrectionTestBase):
    def test_recorded_correction_cannot_be_edited_or_deleted(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        plan = self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                            business_cents=7000, personal_cents=3000)
        recorded = self.confirm_correction(item, plan)

        with self.assertRaises(HistoricalExpenseCorrectionImmutableError):
            recorded.business_cents = 9999
            recorded.save()
        with self.assertRaises(HistoricalExpenseCorrectionImmutableError):
            recorded.personal_cents = 1
            recorded.save()
        with self.assertRaises(HistoricalExpenseCorrectionImmutableError):
            recorded.reviewed_facts = {"rewritten": True}
            recorded.save()
        with self.assertRaises(HistoricalExpenseCorrectionImmutableError):
            recorded.reason = "rewritten after the fact"
            recorded.save()
        with self.assertRaises(HistoricalExpenseCorrectionImmutableError):
            recorded.delete()
        # The posting link was filled once, from the revision-0 placeholder; a
        # second fill is refused.
        with self.assertRaises(HistoricalExpenseCorrectionImmutableError):
            recorded.revision = 99
            recorded.save(update_fields=["revision"])
        with self.assertRaises(HistoricalExpenseCorrectionImmutableError):
            recorded.entry = None
            recorded.save(update_fields=["entry"])

        # A bulk queryset delete is blocked too, and the recorded row survives. The
        # refused delete is wrapped in its own savepoint, because the collector's
        # failure breaks the transaction it ran in.
        with self.assertRaises(HistoricalExpenseCorrectionImmutableError):
            with transaction.atomic():
                HistoricalExpenseCorrection.objects.filter(pk=recorded.pk).delete()
        self.assertEqual(HistoricalExpenseCorrection.objects.count(), 1)

        # The durable item and its review are untouched by any of this.
        item.refresh_from_db()
        self.assertEqual(item.entry_id, recorded.target_posting.entry_id)
        self.assertEqual(self.chain(item.event_key),
                         [(1, JOURNAL_ENTRY_NORMAL), (2, JOURNAL_ENTRY_REVERSAL),
                          (3, JOURNAL_ENTRY_CORRECTION)])

    def test_the_durable_item_cannot_be_deleted_under_a_recorded_correction(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        plan = self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                            business_cents=7000, personal_cents=3000)
        self.confirm_correction(item, plan)
        with self.assertRaises(ProtectedError):
            HistoricalExpenseBatchItem.objects.get(pk=item.pk).delete()
        self.assertEqual(HistoricalExpenseBatchItem.objects.count(), 1)
        self.assertEqual(HistoricalExpenseCorrection.objects.count(), 1)
