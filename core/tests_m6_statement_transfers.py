"""M6-003 (paired-transfer slice): pairing two register movements as one settlement.

Covered: a transfer between two tracked business accounts posts asset lines only,
with no income or expense account touched (rule 3); both accepted owner flows post
Owner Contribution and Owner Draw rather than revenue or expense (rule 4); a business
card payment posts one liability reduction from business cash or, from a personal
account, against Owner Contribution with no business cash line; a wholly personal
pairing records the accepted explicit no-business-posting decision with no journal
line at all; direction is read in each account's own convention, so a card payment
that lowers what is owed pairs while a card charge that raises it is refused; the
pairing is identical whichever order the two movements are named in, and one stable
settlement identity claims both register sides.

Refusals: unequal cents, two same-direction movements, a zero movement, one account,
a mixed-currency pair, a business account funding a personal card, and an
unclassified account or account type all go to a reviewed resolution instead of an
assumed mapping. A formally locked statement range, and a pairing that would post on
or inside a verified opening checkpoint, are refused toward the reviewed bridge or
correction path; a personal-side checkpoint is reported as a fact, never a blocker.
A movement already claimed — including as a matched expense — is never reused, one
statement row is evidence for one event, and a settlement date that differs from a
statement date is reported in the preview and bound into the digest.

Atomicity: a preview that moved is refused as stale; an exact replay returns the
recorded claim and writes nothing a second time; a changed payload under the same
request id is refused, as is a request id an existing-event match already used; a
failed evidence link rolls the posting and both claims back; a lost claim race is
recognised, retried against a fresh read, and bounded.

Reviewed periods: a confirmed pairing moves every reconciled statement range its
own statement date or the reviewed settlement date lands on to Needs Recheck with
the prior review retained, on both register sides whatever the journal moves, and
records one period impact for the settlement in the same unit of work; a range the
dates only span is left reviewed, a range already awaiting recheck keeps its
recorded prior review, and a refused period impact rolls the recheck, the posting,
both claims and every evidence link back.

Nothing here implements candidate matching, the UI, or M6-004 classification.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import date

from django.db import IntegrityError, OperationalError
from django.test import TestCase
from unittest import mock

from core import ledger, ledger_cutover as cv
from core import posting, statement_imports, statement_transfers as st
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    ACCOUNT_TYPE_OTHER,
    ACCOUNT_TYPE_SAVINGS,
    CURRENCY_USD,
    MOVEMENT_SOURCE_ORIGINAL,
    MOVEMENT_RESOLUTION_EXISTING,
    MOVEMENT_RESOLUTION_TRANSFER,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_OTHER,
    OWNERSHIP_PERSONAL,
    RECONCILIATION_LOCKED,
    RECONCILIATION_NEEDS_RECHECK,
    RECONCILIATION_RECONCILED,
    RESOLUTION_SIDE_IN,
    RESOLUTION_SIDE_OUT,
    RESOLUTION_SIDE_SINGLE,
    EvidenceLink,
    FinancialAccount,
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

MAPPING = {
    "date": "date", "description": "description", "amount": "amount",
    "date_format": "%Y-%m-%d", "delimiter": ",",
    "polarity": "positive_is_increase",
}
OUT_DATE = date(2026, 11, 2)
IN_DATE = date(2026, 11, 3)
SETTLEMENT = date(2026, 11, 3)
ANCHOR = date(2026, 8, 31)
CHECKPOINT_SOURCE = {"kind": "statement", "ref": "stmt-aug-2026"}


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


class TransferTestBase(TestCase):
    """One synthetic book: two business cash accounts, a business card, two personal
    accounts, an unclassified account, and the chart."""

    def setUp(self):
        self.bank = FinancialAccount.objects.create(
            name="Business checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_BUSINESS)
        self.savings = FinancialAccount.objects.create(
            name="Business savings", account_type=ACCOUNT_TYPE_SAVINGS,
            ownership=OWNERSHIP_BUSINESS)
        self.card = FinancialAccount.objects.create(
            name="Business card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership=OWNERSHIP_BUSINESS)
        self.home = FinancialAccount.objects.create(
            name="Personal checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_PERSONAL)
        self.home_savings = FinancialAccount.objects.create(
            name="Personal savings", account_type=ACCOUNT_TYPE_SAVINGS,
            ownership=OWNERSHIP_PERSONAL)
        self.personal_card = FinancialAccount.objects.create(
            name="Personal card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership=OWNERSHIP_PERSONAL)
        self.unclassified = FinancialAccount.objects.create(
            name="Unclassified account", account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_OTHER)
        self.misc = FinancialAccount.objects.create(
            name="Brokerage", account_type=ACCOUNT_TYPE_OTHER,
            ownership=OWNERSHIP_BUSINESS)
        ledger.ensure_chart()

    # --- fixtures ---------------------------------------------------------------
    def movement(self, account, amount_cents, *, on=OUT_DATE, description="Synthetic row",
                 currency=CURRENCY_USD):
        """One register movement: signed balance delta in the account's own convention."""
        row = _stage_row(account, amount_cents, on, description)
        movement = StatementMovement.objects.create(
            account=account, original_row=row, statement_date=on,
            amount_cents=amount_cents, currency=currency,
            description=description, actor="owner")
        StatementMovementSource.objects.create(
            movement=movement, source_row=row, kind=MOVEMENT_SOURCE_ORIGINAL,
            actor="owner", reason="synthetic original occurrence")
        return movement

    def occurrence(self, movement, *, on=IN_DATE, reason="duplicate occurrence"):
        row = _stage_row(movement.account, movement.amount_cents, on,
                         "Synthetic duplicate row")
        StatementMovementSource.objects.create(
            movement=movement, source_row=row, kind=MOVEMENT_SOURCE_ORIGINAL,
            actor="owner", reason=reason)
        return row

    def prepare(self, first, second, *, settlement=SETTLEMENT):
        return st.prepare_transfer(first.pk, second.pk, settlement_date=settlement)

    def confirm(self, first, second, *, settlement=SETTLEMENT, preview=None,
                reason="I moved this money myself on 2026-11-03.", request_id=None,
                digest=None):
        preview = preview or self.prepare(first, second, settlement=settlement)
        return st.confirm_transfer(
            first.pk, second.pk, settlement_date=settlement,
            request_id=request_id or uuid.uuid4(), actor="owner", reason=reason,
            expected_digest=digest or preview.digest)

    def open_checkpoint(self, account, *, on=ANCHOR, balance=100000):
        return cv.record_opening_position(
            account=account, closing_balance_cents=balance, economic_date=on,
            source_ref=dict(CHECKPOINT_SOURCE), reviewer="owner")

    def existing_claim(self, movement, *, request_id=None, event_key=None):
        """A movement already confirmed as its own event, through the claim model."""
        event_key = event_key or f"evt-existing-{movement.pk}"
        result = posting.post_event(
            event_key=event_key, revision=1, currency=CURRENCY_USD,
            economic_date=movement.statement_date, actor="owner",
            reason="synthetic event this movement already claims", lines=[],
            no_business_posting=True,
            source_refs=[{"kind": "reviewed_match", "ref": event_key}])
        return StatementMovementResolution.objects.create(
            movement=movement, kind=MOVEMENT_RESOLUTION_EXISTING, side=RESOLUTION_SIDE_SINGLE,
            event_key=event_key, revision=1,
            posting=PostingRecord.objects.get(pk=result.posting_record_id),
            request_id=request_id or uuid.uuid4(), actor="owner",
            reason="synthetic existing-event match", preview_digest="1" * 64,
            request_digest="2" * 64, facts_digest="3" * 64)

    # --- reads ------------------------------------------------------------------
    @staticmethod
    def lines(posting_record):
        """The exact journal lines a settlement posted, as (code, direction, cents)."""
        if posting_record.entry_id is None:
            return []
        return sorted((line.account.code, line.direction, line.amount_cents)
                      for line in JournalLine.objects.filter(entry_id=posting_record.entry_id))

    @staticmethod
    def codes(posting_record):
        return {code for code, _direction, _cents in TransferTestBase.lines(posting_record)}

    @staticmethod
    def posting(event_key):
        return PostingRecord.objects.get(event_key=event_key, revision=1)

    @staticmethod
    def resolutions(event_key):
        return {row.side: row for row in StatementMovementResolution.objects.filter(
            event_key=event_key)}

    @staticmethod
    def ledger_counts():
        """Everything a pairing writes, so a refusal or a replay can be proven inert."""
        return {
            "entries": JournalEntry.objects.count(),
            "lines": JournalLine.objects.count(),
            "postings": PostingRecord.objects.count(),
            "resolutions": StatementMovementResolution.objects.count(),
            "evidence": EvidenceLink.objects.count(),
            "movements": StatementMovement.objects.count(),
            "sources": StatementMovementSource.objects.count(),
        }


# ---------------------------------------------------------------------------
# A transfer between two tracked business accounts
# ---------------------------------------------------------------------------

class ReserveTransferTests(TransferTestBase):
    def test_business_to_business_posts_asset_lines_only(self):
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        before = self.ledger_counts()

        preview = self.prepare(out, inn)
        self.assertEqual(preview.mapping, st.MAPPING_RESERVE)
        self.assertEqual(preview.adapter, "ledger_mapping.post_reserve_transfer")
        self.assertFalse(preview.no_business_posting)
        self.assertEqual(preview.out_movement_id, out.pk)
        self.assertEqual(preview.in_movement_id, inn.pk)
        self.assertEqual(preview.gross_cents, 45000)
        self.assertEqual(preview.settlement_date, SETTLEMENT.isoformat())
        # Both original statement dates stay on the reviewed record beside it.
        self.assertEqual(preview.out_statement_date, OUT_DATE.isoformat())
        self.assertEqual(preview.in_statement_date, IN_DATE.isoformat())
        self.assertEqual(
            [dict(line) for line in preview.expected_lines],
            [{"code": f"FA-{self.savings.pk}", "direction": "debit", "amount_cents": 45000,
              "currency": "USD", "memo": "reserve in"},
             {"code": f"FA-{self.bank.pk}", "direction": "credit", "amount_cents": 45000,
              "currency": "USD", "memo": "reserve out"}])
        self.assertTrue(any("neither income nor an operating expense" in note
                            for note in preview.notes))

        result = self.confirm(out, inn, preview=preview)
        self.assertFalse(result.replayed)
        self.assertEqual(result.mapping, st.MAPPING_RESERVE)
        posting = self.posting(result.event_key)
        # Rule 3: an asset in and an asset out, and no income or expense account.
        self.assertEqual(self.lines(posting), [
            (f"FA-{self.bank.pk}", "credit", 45000),
            (f"FA-{self.savings.pk}", "debit", 45000)])
        self.assertEqual(self.codes(posting), {f"FA-{self.bank.pk}", f"FA-{self.savings.pk}"})
        self.assertEqual(posting.fact_snapshot["economic_date"], SETTLEMENT.isoformat())

        # Both register sides are kept, under one settlement identity.
        claims = self.resolutions(result.event_key)
        self.assertEqual(set(claims), {RESOLUTION_SIDE_OUT, RESOLUTION_SIDE_IN})
        self.assertEqual(claims[RESOLUTION_SIDE_OUT].movement_id, out.pk)
        self.assertEqual(claims[RESOLUTION_SIDE_IN].movement_id, inn.pk)
        for row in claims.values():
            self.assertEqual(row.kind, MOVEMENT_RESOLUTION_TRANSFER)
            self.assertEqual(row.posting_id, posting.pk)
            self.assertEqual(row.request_id, uuid.UUID(result.request_id))

        # Every accepted statement row of both movements is evidence for this posting.
        attached = {int(item["ref"]) for item in result.evidence_refs if item["kind"] == "csv_row"}
        self.assertEqual(attached, {out.original_row_id, inn.original_row_id})
        self.assertEqual(sorted(result.attached_rows),
                         sorted([out.original_row_id, inn.original_row_id]))

        counts = self.ledger_counts()
        self.assertEqual(counts["entries"], before["entries"] + 1)
        self.assertEqual(counts["lines"], before["lines"] + 2)
        self.assertEqual(counts["postings"], before["postings"] + 1)
        self.assertEqual(counts["resolutions"], before["resolutions"] + 2)
        self.assertEqual(counts["movements"], before["movements"])
        self.assertEqual(counts["sources"], before["sources"])

    def test_pairing_is_the_same_whichever_order_the_movements_are_named(self):
        out = self.movement(self.bank, -12000, on=OUT_DATE)
        inn = self.movement(self.savings, 12000, on=IN_DATE)
        forward = self.prepare(out, inn)
        reverse = self.prepare(inn, out)
        self.assertEqual(forward.digest, reverse.digest)
        self.assertEqual(forward.event_key, reverse.event_key)
        self.assertEqual(forward.out_movement_id, out.pk)
        self.assertEqual(reverse.out_movement_id, out.pk)

        # The same settlement identity, so a differently-ordered retry of one request
        # is recognised as the pairing it already confirmed.
        request_id = uuid.uuid4()
        first = self.confirm(out, inn, preview=forward, request_id=request_id)
        replay = st.confirm_transfer(
            inn.pk, out.pk, settlement_date=SETTLEMENT, request_id=request_id,
            actor="owner", reason="I moved this money myself on 2026-11-03.",
            expected_digest=reverse.digest)
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.posting_record_id, first.posting_record_id)
        self.assertEqual(self.resolutions(first.event_key).keys(),
                         {RESOLUTION_SIDE_OUT, RESOLUTION_SIDE_IN})
        self.assertEqual(StatementMovementResolution.objects.count(), 2)

    def test_a_pairing_needs_equal_amounts_on_both_register_sides(self):
        out = self.movement(self.bank, -45000)
        inn = self.movement(self.savings, 44999)
        with self.assertRaises(st.StatementTransferIncompatible) as refused:
            self.prepare(out, inn)
        self.assertIn("equal on both register sides", str(refused.exception))
        self.assertEqual(self.ledger_counts()["postings"], 0)

    def test_two_movements_of_one_account_are_not_a_transfer(self):
        first = self.movement(self.bank, -45000, on=OUT_DATE, description="withdrawal")
        second = self.movement(self.bank, 45000, on=IN_DATE, description="deposit")
        with self.assertRaises(st.StatementTransferIncompatible) as refused:
            self.prepare(first, second)
        self.assertIn("two distinct tracked accounts", str(refused.exception))

    def test_two_same_direction_movements_are_two_events_not_one_settlement(self):
        withdrawal = self.movement(self.bank, -45000, on=OUT_DATE)
        other = self.movement(self.savings, -45000, on=IN_DATE)
        with self.assertRaises(st.StatementTransferIncompatible) as refused:
            self.prepare(withdrawal, other)
        self.assertIn("two withdrawals", str(refused.exception))

        deposit = self.movement(self.bank, 45000, on=OUT_DATE)
        other_deposit = self.movement(self.savings, 45000, on=IN_DATE)
        with self.assertRaises(st.StatementTransferIncompatible) as also:
            self.prepare(deposit, other_deposit)
        self.assertIn("two deposits", str(also.exception))

    def test_a_verified_zero_movement_is_never_one_side_of_a_settlement(self):
        zero = self.movement(self.bank, 0, on=OUT_DATE)
        deposit = self.movement(self.savings, 0, on=IN_DATE)
        with self.assertRaises(st.StatementTransferIncompatible) as refused:
            self.prepare(zero, deposit)
        self.assertIn("zero balance change", str(refused.exception))

    def test_one_settlement_never_mixes_currencies(self):
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE, currency="EUR")
        with self.assertRaises(st.StatementTransferIncompatible) as refused:
            self.prepare(out, inn)
        self.assertIn("no conversion rate is invented", str(refused.exception))

    def test_an_account_this_contract_does_not_map_goes_to_a_reviewed_resolution(self):
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        brokerage = self.movement(self.misc, 45000, on=IN_DATE)
        with self.assertRaises(st.StatementTransferBlocked) as refused:
            self.prepare(out, brokerage)
        self.assertIn("reviewed resolution", str(refused.exception))

        unclassified = self.movement(self.unclassified, 45000, on=IN_DATE)
        with self.assertRaises(st.StatementTransferBlocked) as also:
            self.prepare(out, unclassified)
        self.assertIn("reviewed resolution", str(also.exception))


# ---------------------------------------------------------------------------
# The two accepted owner flows
# ---------------------------------------------------------------------------

class OwnerFlowTests(TransferTestBase):
    def test_business_money_into_a_personal_account_is_an_owner_draw(self):
        out = self.movement(self.bank, -70000, on=OUT_DATE)
        inn = self.movement(self.home, 70000, on=IN_DATE)
        preview = self.prepare(out, inn)
        self.assertEqual(preview.mapping, st.MAPPING_DRAW)
        self.assertEqual(preview.adapter, "ledger_mapping.post_owner_draw")
        self.assertTrue(any("owner draw, not an expense" in note for note in preview.notes))

        result = self.confirm(out, inn, preview=preview)
        posting = self.posting(result.event_key)
        self.assertEqual(self.lines(posting), [
            ("3200", "debit", 70000),
            (f"FA-{self.bank.pk}", "credit", 70000)])
        # A personal account has no business ledger balance, and none is invented.
        self.assertFalse(LedgerAccount.objects.filter(source_account=self.home).exists())
        self.assertEqual(self.codes(posting), {"3200", f"FA-{self.bank.pk}"})

    def test_personal_money_into_a_business_account_is_an_owner_contribution(self):
        out = self.movement(self.home, -30000, on=OUT_DATE)
        inn = self.movement(self.bank, 30000, on=IN_DATE)
        preview = self.prepare(out, inn)
        self.assertEqual(preview.mapping, st.MAPPING_CONTRIBUTION)
        self.assertTrue(any("owner contribution, not revenue" in note for note in preview.notes))

        result = self.confirm(out, inn, preview=preview)
        posting = self.posting(result.event_key)
        self.assertEqual(self.lines(posting), sorted([
            (f"FA-{self.bank.pk}", "debit", 30000),
            ("3100", "credit", 30000)]))
        self.assertEqual(self.codes(posting), {f"FA-{self.bank.pk}", "3100"})

    def test_neither_owner_flow_touches_income_or_expense_accounts(self):
        draw_out = self.movement(self.bank, -70000, on=OUT_DATE)
        draw_in = self.movement(self.home, 70000, on=IN_DATE)
        self.confirm(draw_out, draw_in)
        contribution_out = self.movement(self.home, -30000, on=OUT_DATE)
        contribution_in = self.movement(self.savings, 30000, on=IN_DATE)
        self.confirm(contribution_out, contribution_in)

        touched = {line.account.code for line in JournalLine.objects.all()}
        self.assertEqual(touched, {
            "3100", "3200", f"FA-{self.bank.pk}", f"FA-{self.savings.pk}"})
        self.assertTrue(cv.trial_balance()["balanced"])


# ---------------------------------------------------------------------------
# Paying the business card liability
# ---------------------------------------------------------------------------

class CardSettlementTests(TransferTestBase):
    def test_a_card_payment_from_business_cash_reduces_the_liability_once(self):
        out = self.movement(self.bank, -25000, on=OUT_DATE)
        inn = self.movement(self.card, -25000, on=IN_DATE)
        preview = self.prepare(out, inn)
        self.assertEqual(preview.mapping, st.MAPPING_CARD_SETTLEMENT)
        self.assertEqual(preview.adapter, "ledger_mapping.post_card_settlement")
        # The card movement lowers what the card owes, so it is the receiving side:
        # two negative original amounts, opposing only after the projection.
        self.assertEqual(preview.out_movement_id, out.pk)
        self.assertEqual(preview.in_movement_id, inn.pk)
        self.assertTrue(any("it is not a second expense" in note for note in preview.notes))

        result = self.confirm(out, inn, preview=preview)
        posting = self.posting(result.event_key)
        self.assertEqual(self.lines(posting), sorted([
            (f"FA-{self.card.pk}", "debit", 25000),
            (f"FA-{self.bank.pk}", "credit", 25000)]))
        self.assertEqual(self.codes(posting), {f"FA-{self.card.pk}", f"FA-{self.bank.pk}"})

    def test_a_card_payment_from_a_personal_account_credits_owner_contribution(self):
        out = self.movement(self.home, -25000, on=OUT_DATE)
        inn = self.movement(self.card, -25000, on=IN_DATE)
        preview = self.prepare(out, inn)
        self.assertEqual(preview.mapping, st.MAPPING_CARD_SETTLEMENT)
        self.assertTrue(any("Owner Contribution" in note for note in preview.notes))

        result = self.confirm(out, inn, preview=preview)
        posting = self.posting(result.event_key)
        # Business purpose is independent of payment source (rule 4): the liability
        # is paid down, and no business cash asset moves.
        self.assertEqual(self.lines(posting), sorted([
            (f"FA-{self.card.pk}", "debit", 25000),
            ("3100", "credit", 25000)]))
        self.assertNotIn(f"FA-{self.bank.pk}", self.codes(posting))

    def test_a_card_charge_that_raises_what_is_owed_is_never_a_sending_side(self):
        charge = self.movement(self.card, 25000, on=OUT_DATE)
        deposit = self.movement(self.bank, 25000, on=IN_DATE)
        with self.assertRaises(st.StatementTransferIncompatible) as refused:
            self.prepare(charge, deposit)
        self.assertIn("never the sending side of a transfer", str(refused.exception))
        self.assertIn("reviewed expense path", str(refused.exception))

        # A matched expense is not repurposed: the charge pairs through the expense
        # path, and only a movement that lowers the card balance settles it.
        payment = self.movement(self.card, -25000, on=IN_DATE)
        withdrawal = self.movement(self.bank, -25000, on=OUT_DATE)
        preview = self.prepare(withdrawal, payment)
        self.assertEqual(preview.mapping, st.MAPPING_CARD_SETTLEMENT)

    def test_two_card_movements_are_not_one_settlement(self):
        first = self.movement(self.card, -25000, on=OUT_DATE)
        second = self.movement(self.personal_card, -25000, on=IN_DATE)
        with self.assertRaises(st.StatementTransferIncompatible) as refused:
            self.prepare(first, second)
        self.assertIn("do not oppose each other", str(refused.exception))

    def test_business_money_into_a_personal_card_is_refused_for_review(self):
        out = self.movement(self.bank, -25000, on=OUT_DATE)
        # A movement that lowers what the personal card owes: the direction is a valid
        # settlement side, but the business purpose of the money is what cannot be assumed.
        inn = self.movement(self.personal_card, -25000, on=IN_DATE)
        with self.assertRaises(st.StatementTransferBlocked) as refused:
            self.prepare(out, inn)
        self.assertIn("uncertain business purpose", str(refused.exception))
        self.assertIn("exact split", str(refused.exception))
        before = self.ledger_counts()
        with self.assertRaises(st.StatementTransferBlocked):
            st.confirm_transfer(out.pk, inn.pk, settlement_date=SETTLEMENT,
                                request_id=uuid.uuid4(), actor="owner",
                                reason="I moved this money myself on 2026-11-03.",
                                expected_digest="0" * 64)
        self.assertEqual(self.ledger_counts()["postings"], before["postings"])


# ---------------------------------------------------------------------------
# A wholly personal pairing: the accepted explicit no-post decision
# ---------------------------------------------------------------------------

class PersonalNoPostTests(TransferTestBase):
    def test_two_personal_accounts_pair_with_no_journal_line_at_all(self):
        out = self.movement(self.home, -9000, on=OUT_DATE)
        inn = self.movement(self.home_savings, 9000, on=IN_DATE)
        before = self.ledger_counts()
        preview = self.prepare(out, inn)
        self.assertEqual(preview.mapping, st.MAPPING_PERSONAL_NO_POST)
        self.assertTrue(preview.no_business_posting)
        self.assertEqual(list(preview.expected_lines), [])
        self.assertTrue(any("no-business-posting decision" in note for note in preview.notes))

        result = self.confirm(out, inn, preview=preview)
        posting = self.posting(result.event_key)
        self.assertIsNone(posting.entry_id)
        self.assertEqual(posting.status, "no_post")
        self.assertEqual(self.lines(posting), [])
        counts = self.ledger_counts()
        self.assertEqual(counts["entries"], before["entries"])
        self.assertEqual(counts["lines"], before["lines"])
        self.assertEqual(counts["postings"], before["postings"] + 1)
        self.assertEqual(counts["resolutions"], before["resolutions"] + 2)

        # Both register sides are still claimed, and both statement rows are evidence.
        claims = self.resolutions(result.event_key)
        self.assertEqual({row.movement_id for row in claims.values()}, {out.pk, inn.pk})
        self.assertEqual({int(item["ref"]) for item in result.evidence_refs
                          if item["kind"] == "csv_row"},
                         {out.original_row_id, inn.original_row_id})
        self.assertTrue(cv.trial_balance()["balanced"])

    def test_a_personal_card_payment_from_a_personal_account_posts_nothing(self):
        out = self.movement(self.home, -4000, on=OUT_DATE)
        inn = self.movement(self.personal_card, -4000, on=IN_DATE)
        before = self.ledger_counts()
        result = self.confirm(out, inn)
        self.assertTrue(result.no_business_posting)
        self.assertEqual(self.ledger_counts()["lines"], before["lines"])
        self.assertEqual(self.ledger_counts()["entries"], before["entries"])
        self.assertEqual(self.posting(result.event_key).entry_id, None)


# ---------------------------------------------------------------------------
# Locked ranges, verified checkpoints, and the reviewed settlement date
# ---------------------------------------------------------------------------

class PeriodAndCheckpointTests(TransferTestBase):
    def test_a_formally_locked_statement_range_is_never_paired_through(self):
        StatementReconciliation.objects.create(
            account=self.bank, period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 5), status=RECONCILIATION_LOCKED,
            reviewed_by="owner", note="synthetic locked range")
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        with self.assertRaises(st.StatementTransferBlocked) as refused:
            self.prepare(out, inn)
        self.assertIn("locked statement reconciliation", str(refused.exception))
        self.assertIn("reviewed correction path", str(refused.exception))
        self.assertEqual(self.ledger_counts()["postings"], 0)

    def test_a_locked_range_covering_only_the_settlement_date_is_refused_too(self):
        StatementReconciliation.objects.create(
            account=self.savings, period_start=SETTLEMENT,
            period_end=date(2026, 11, 20), status=RECONCILIATION_LOCKED,
            reviewed_by="owner", note="synthetic locked range")
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        with self.assertRaises(st.StatementTransferBlocked) as refused:
            self.prepare(out, inn)
        self.assertIn("settlement date", str(refused.exception))

    def test_a_reconciled_range_is_a_reviewed_fact_not_a_blocker(self):
        StatementReconciliation.objects.create(
            account=self.bank, period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 5), status=RECONCILIATION_RECONCILED,
            reviewed_by="owner", note="synthetic reconciled range")
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        preview = self.prepare(out, inn)
        self.assertEqual(len(preview.periods), 1)
        self.assertEqual(preview.periods[0]["status"], RECONCILIATION_RECONCILED)
        result = self.confirm(out, inn, preview=preview)
        self.assertEqual(self.posting(result.event_key).status, "posted")

    def test_history_inside_a_verified_opening_checkpoint_needs_the_bridge_path(self):
        self.open_checkpoint(self.bank)
        before = self.ledger_counts()
        out = self.movement(self.bank, -45000, on=date(2026, 8, 15))
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        with self.assertRaises(st.StatementTransferBlocked) as refused:
            self.prepare(out, inn)
        self.assertIn("verified opening checkpoint", str(refused.exception))
        self.assertIn("reviewed bridge path", str(refused.exception))
        self.assertEqual(self.ledger_counts()["postings"], before["postings"])

    def test_a_settlement_date_inside_a_verified_window_is_refused_by_itself(self):
        self.open_checkpoint(self.savings)
        before = self.ledger_counts()
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        with self.assertRaises(st.StatementTransferBlocked) as refused:
            self.prepare(out, inn, settlement=date(2026, 8, 20))
        self.assertIn("settlement date 2026-08-20", str(refused.exception))
        self.assertEqual(self.ledger_counts()["postings"], before["postings"])

    def test_a_settlement_date_on_or_before_the_sending_checkpoint_is_refused(self):
        # The posting date is checkpoint-guarded on the sending account too, not
        # only on the receiving side: a settlement landing inside the verified
        # opening window needs the reviewed bridge path.
        self.open_checkpoint(self.bank)
        before = self.ledger_counts()
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        with self.assertRaises(st.StatementTransferBlocked) as refused:
            self.prepare(out, inn, settlement=date(2026, 8, 20))
        self.assertIn("settlement date 2026-08-20", str(refused.exception))
        self.assertIn("Business checking", str(refused.exception))
        self.assertIn("verified opening checkpoint", str(refused.exception))
        self.assertEqual(self.ledger_counts()["postings"], before["postings"])

    def test_a_settlement_date_inside_the_sending_account_lock_is_refused_too(self):
        # The existing locked-range tests cover the receiving account; the posting
        # date lands on both accounts, so the sending account's lock guards it too.
        StatementReconciliation.objects.create(
            account=self.bank, period_start=SETTLEMENT,
            period_end=date(2026, 11, 20), status=RECONCILIATION_LOCKED,
            reviewed_by="owner", note="synthetic locked range")
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        with self.assertRaises(st.StatementTransferBlocked) as refused:
            self.prepare(out, inn)
        self.assertIn("settlement date 2026-11-03", str(refused.exception))
        self.assertIn("Business checking", str(refused.exception))
        self.assertEqual(self.ledger_counts()["postings"], 0)

    def test_a_lock_on_the_personal_side_blocks_a_business_side_pairing_too(self):
        # Locks guard both accounts whatever the journal moves: this draw posts no
        # line on the personal account, yet its locked statement period is still
        # never paired through.
        StatementReconciliation.objects.create(
            account=self.home, period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 5), status=RECONCILIATION_LOCKED,
            reviewed_by="owner", note="synthetic locked range")
        out = self.movement(self.bank, -70000, on=OUT_DATE)
        inn = self.movement(self.home, 70000, on=IN_DATE)
        with self.assertRaises(st.StatementTransferBlocked) as refused:
            self.prepare(out, inn)
        self.assertIn("Personal checking", str(refused.exception))
        self.assertIn("locked statement reconciliation", str(refused.exception))
        self.assertEqual(self.ledger_counts()["postings"], 0)

    def test_the_other_side_statement_date_is_never_blocked_by_the_opposite_lock(self):
        # A lock belongs to its own account's statement period. The bank row's date
        # sits inside the savings account's locked range only by calendar; the
        # savings row and the posting both land outside it, so the pairing proceeds
        # and the locked range is not reported for the savings side.
        StatementReconciliation.objects.create(
            account=self.savings, period_start=OUT_DATE, period_end=OUT_DATE,
            status=RECONCILIATION_LOCKED, reviewed_by="owner",
            note="synthetic locked range")
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=date(2026, 11, 10))
        preview = self.prepare(out, inn, settlement=date(2026, 11, 10))
        self.assertEqual(preview.periods, ())
        result = self.confirm(out, inn, settlement=date(2026, 11, 10), preview=preview)
        self.assertEqual(self.posting(result.event_key).status, "posted")

    def test_a_pairing_after_the_checkpoint_is_allowed_and_reports_it(self):
        self.open_checkpoint(self.bank)
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        preview = self.prepare(out, inn)
        checkpoint = preview.checkpoints[str(self.bank.pk)]
        self.assertEqual(checkpoint["closing_date"], ANCHOR.isoformat())
        self.assertTrue(checkpoint["is_checkpoint"])
        self.assertTrue(any("verified opening checkpoint" in note for note in preview.notes))
        result = self.confirm(out, inn, preview=preview)
        self.assertEqual(self.posting(result.event_key).status, "posted")

    def test_only_an_account_the_journal_moves_is_checkpoint_guarded(self):
        # The personal side has its own register checkpoint, and this settlement moves
        # no personal ledger balance: it is reported as a fact, never a blocker.
        self.open_checkpoint(self.home, on=date(2026, 9, 30), balance=5000)
        out = self.movement(self.bank, -70000, on=OUT_DATE)
        inn = self.movement(self.home, 70000, on=date(2026, 9, 15))
        preview = self.prepare(out, inn)
        self.assertEqual(preview.mapping, st.MAPPING_DRAW)
        self.assertEqual(preview.checkpoints[str(self.home.pk)]["closing_date"],
                        date(2026, 9, 30).isoformat())
        result = self.confirm(out, inn, preview=preview)
        self.assertEqual(self.codes(self.posting(result.event_key)),
                         {"3200", f"FA-{self.bank.pk}"})

    def test_a_settlement_date_is_reviewed_and_never_inferred_from_a_statement_date(self):
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        settlement = date(2026, 11, 5)
        preview = self.prepare(out, inn, settlement=settlement)
        self.assertEqual(preview.settlement_date, settlement.isoformat())
        self.assertEqual(preview.out_statement_date, OUT_DATE.isoformat())
        self.assertEqual(preview.in_statement_date, IN_DATE.isoformat())
        self.assertEqual(len(preview.date_review), 2)
        self.assertTrue(any("no tolerance is assumed" in note for note in preview.notes))

        # The settlement date is reviewed in the preview and bound into the digest;
        # the reason is the owner's own words, with no required date wording.
        result = self.confirm(out, inn, settlement=settlement, preview=preview,
                              reason="I moved this money myself.")
        self.assertEqual(self.posting(result.event_key).fact_snapshot["economic_date"],
                         settlement.isoformat())
        claims = self.resolutions(result.event_key)
        self.assertEqual(claims[RESOLUTION_SIDE_OUT].movement_id, out.pk)

    def test_a_pairing_needs_its_own_reviewed_settlement_date(self):
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        with self.assertRaises(st.StatementTransferRequestError) as refused:
            st.confirm_transfer(out.pk, inn.pk, settlement_date="not a date",
                                request_id=uuid.uuid4(), actor="owner", reason="x",
                                expected_digest="0" * 64)
        self.assertIn("settlement date", str(refused.exception))
        self.assertEqual(self.ledger_counts()["postings"], 0)


# ---------------------------------------------------------------------------
# Reviewed periods: a settlement lands on ranges the owner already reconciled
# ---------------------------------------------------------------------------

class ReconciledRangeConsequenceTests(TransferTestBase):
    """What a confirmed pairing does to statement ranges already marked reviewed."""

    def reconcile(self, account, start, end, *, status=RECONCILIATION_RECONCILED,
                  note="synthetic reviewed range", prior_review=None, reviewed_at=None):
        return StatementReconciliation.objects.create(
            account=account, period_start=start, period_end=end, status=status,
            reviewed_by="owner", reviewed_at=reviewed_at, note=note,
            prior_review=dict(prior_review or {}))

    @staticmethod
    def impacts(event_key):
        return list(PeriodImpact.objects.filter(event_key=event_key, revision=1))

    def test_each_landing_date_rechecks_the_range_it_lands_on_not_the_whole_span(self):
        # The out statement date lands on the bank range, the separately reviewed
        # settlement date lands on the savings range, and a third reconciled range
        # overlaps the calendar span between those dates while containing none of
        # the dates this settlement actually lands on: only what is landed on moves.
        landed_out = self.reconcile(self.bank, date(2026, 11, 2), date(2026, 11, 2))
        landed_settlement = self.reconcile(self.savings, date(2026, 11, 8), date(2026, 11, 12))
        span_only = self.reconcile(self.savings, date(2026, 11, 4), date(2026, 11, 6))
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        settlement = date(2026, 11, 10)
        preview = self.prepare(out, inn, settlement=settlement)
        self.assertEqual(len(preview.periods), 3)
        self.assertTrue(any("Needs Recheck" in note
                            and "Business checking 2026-11-02..2026-11-02" in note
                            and "Business savings 2026-11-08..2026-11-12" in note
                            and "2026-11-04..2026-11-06" not in note
                            for note in preview.notes))
        result = self.confirm(out, inn, settlement=settlement, preview=preview)

        landed_out.refresh_from_db()
        landed_settlement.refresh_from_db()
        span_only.refresh_from_db()
        self.assertEqual(landed_out.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(landed_settlement.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(span_only.status, RECONCILIATION_RECONCILED)
        self.assertEqual(span_only.prior_review, {})
        self.assertEqual(landed_out.prior_review, {
            "status": RECONCILIATION_RECONCILED, "reviewed_by": "owner",
            "reviewed_at": None, "note": "synthetic reviewed range"})

        impacts = self.impacts(result.event_key)
        self.assertEqual(len(impacts), 1)
        impact = impacts[0]
        self.assertEqual(impact.strategy, "statement_transfer")
        self.assertEqual(impact.actor, "owner")
        self.assertEqual(impact.reason, "I moved this money myself on 2026-11-03.")
        self.assertEqual(impact.account_codes,
                         sorted([f"FA-{self.bank.pk}", f"FA-{self.savings.pk}"]))
        self.assertEqual(impact.date_from, OUT_DATE)
        self.assertEqual(impact.date_to, settlement)

    def test_a_personal_no_post_pairing_still_rechecks_and_records_its_impact(self):
        # The journal moves nothing here, yet both register sides still sit inside
        # their accounts' reviewed periods: the consequence follows the register,
        # not the journal lines.
        home_range = self.reconcile(self.home, date(2026, 11, 1), date(2026, 11, 5))
        savings_range = self.reconcile(self.home_savings, date(2026, 11, 1), date(2026, 11, 5))
        out = self.movement(self.home, -9000, on=OUT_DATE)
        inn = self.movement(self.home_savings, 9000, on=IN_DATE)
        before = self.ledger_counts()
        result = self.confirm(out, inn)
        self.assertTrue(result.no_business_posting)
        self.assertEqual(self.posting(result.event_key).status, "no_post")
        counts = self.ledger_counts()
        self.assertEqual(counts["entries"], before["entries"])
        self.assertEqual(counts["lines"], before["lines"])

        home_range.refresh_from_db()
        savings_range.refresh_from_db()
        self.assertEqual(home_range.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(savings_range.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(home_range.prior_review["note"], "synthetic reviewed range")
        impacts = self.impacts(result.event_key)
        self.assertEqual(len(impacts), 1)
        self.assertEqual(impacts[0].account_codes,
                         sorted([f"FA-{self.home.pk}", f"FA-{self.home_savings.pk}"]))
        self.assertEqual(impacts[0].date_from, OUT_DATE)
        self.assertEqual(impacts[0].date_to, SETTLEMENT)

    def test_a_range_already_awaiting_recheck_keeps_its_recorded_prior_review(self):
        # A prior review is copied once, when a reconciled range moves. A range that
        # already awaits recheck is not rewritten, and its earlier review copy stands.
        prior = {"status": RECONCILIATION_RECONCILED, "reviewed_by": "owner",
                 "reviewed_at": None, "note": "the review that already awaits recheck"}
        awaiting = self.reconcile(self.bank, date(2026, 11, 1), date(2026, 11, 5),
                                  status=RECONCILIATION_NEEDS_RECHECK,
                                  note="already awaiting recheck", prior_review=prior)
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        result = self.confirm(out, inn)
        awaiting.refresh_from_db()
        self.assertEqual(awaiting.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(awaiting.prior_review, prior)
        impacts = self.impacts(result.event_key)
        self.assertEqual(len(impacts), 1)
        self.assertEqual(impacts[0].strategy, "statement_transfer")

    def test_a_refused_period_impact_rolls_the_recheck_and_the_whole_unit_back(self):
        # The recheck mark and the impact are part of the same unit of work as the
        # posting, both claims and every evidence link: a failure after the recheck
        # mark leaves none of it behind.
        reviewed = self.reconcile(self.bank, date(2026, 11, 1), date(2026, 11, 5))
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        preview = self.prepare(out, inn)
        before = self.ledger_counts()

        with mock.patch("core.ledger_corrections._record_impact",
                        side_effect=RuntimeError("period impact refused")):
            with self.assertRaises(RuntimeError):
                self.confirm(out, inn, preview=preview)

        reviewed.refresh_from_db()
        self.assertEqual(reviewed.status, RECONCILIATION_RECONCILED)
        self.assertEqual(reviewed.prior_review, {})
        self.assertEqual(PeriodImpact.objects.count(), 0)
        self.assertEqual(self.ledger_counts(), before)
        self.assertEqual(PostingRecord.objects.filter(event_key=preview.event_key).count(), 0)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        self.assertEqual(EvidenceLink.objects.filter(kind="csv_row").count(), 0)
        # Nothing was consumed: the pairing still previews exactly as it did.
        self.assertEqual(self.prepare(out, inn).digest, preview.digest)

    def test_a_replay_adds_no_second_impact_and_never_rewrites_the_prior_review(self):
        reviewed = self.reconcile(self.bank, date(2026, 11, 1), date(2026, 11, 5))
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        preview = self.prepare(out, inn)
        request_id = uuid.uuid4()
        first = self.confirm(out, inn, preview=preview, request_id=request_id)
        reviewed.refresh_from_db()
        settled_prior_review = dict(reviewed.prior_review)
        settled = self.ledger_counts()

        replay = self.confirm(out, inn, preview=preview, request_id=request_id)
        self.assertTrue(replay.replayed)
        reviewed.refresh_from_db()
        self.assertEqual(reviewed.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(reviewed.prior_review, settled_prior_review)
        self.assertEqual(PeriodImpact.objects.count(), 1)
        self.assertEqual(self.impacts(first.event_key), self.impacts(replay.event_key))
        self.assertEqual(self.ledger_counts(), settled)

    def test_a_refused_locked_pairing_records_no_impact_and_changes_nothing(self):
        # The existing lock refusal stands: a locked range is never mutated and the
        # refused pairing leaves no period impact behind.
        locked = self.reconcile(self.bank, date(2026, 11, 1), date(2026, 11, 5),
                                status=RECONCILIATION_LOCKED, note="synthetic locked range")
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        with self.assertRaises(st.StatementTransferBlocked):
            self.prepare(out, inn)
        locked.refresh_from_db()
        self.assertEqual(locked.status, RECONCILIATION_LOCKED)
        self.assertEqual(PeriodImpact.objects.count(), 0)
        self.assertEqual(self.ledger_counts()["postings"], 0)


# ---------------------------------------------------------------------------
# Claims: a movement is paired once, and never reused for something else
# ---------------------------------------------------------------------------

class ClaimAndReuseTests(TransferTestBase):
    def test_a_movement_already_paired_is_never_paired_again(self):
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        first = self.confirm(out, inn)
        event_key = first.event_key

        # A fresh request trying to pair one claimed movement elsewhere is refused:
        # the recorded claim stands, and nothing is rewritten.
        elsewhere = self.movement(self.card, -45000, on=IN_DATE)
        with self.assertRaises(st.StatementTransferClaimConflict) as refused:
            self.prepare(out, elsewhere)
        self.assertIn("already resolved as", str(refused.exception))
        self.assertIn(event_key, str(refused.exception))
        with self.assertRaises(st.StatementTransferClaimConflict) as also:
            self.confirm(out, elsewhere, request_id=uuid.uuid4())
        self.assertIn("never repurposed as a transfer", str(also.exception))
        self.assertEqual(self.resolutions(event_key).keys(),
                         {RESOLUTION_SIDE_OUT, RESOLUTION_SIDE_IN})
        self.assertEqual(StatementMovementResolution.objects.count(), 2)

    def test_a_matched_expense_is_never_recounted_as_a_transfer(self):
        charge = self.movement(self.card, -45000, on=OUT_DATE)
        self.existing_claim(charge)
        payment = self.movement(self.bank, -45000, on=IN_DATE)
        with self.assertRaises(st.StatementTransferClaimConflict) as refused:
            self.prepare(payment, charge)
        self.assertIn("matched expense is never repurposed as a transfer",
                      str(refused.exception))
        self.assertEqual(self.ledger_counts()["lines"], 0)

    def test_statement_row_evidence_of_another_event_is_a_review_conflict(self):
        out = self.movement(self.bank, -45000, on=OUT_DATE, description="row a")
        inn = self.movement(self.savings, 45000, on=IN_DATE, description="row b")
        # This row is already evidence for another event, through the accepted link.
        other = posting.post_event(
            event_key="evt-somewhere-else", revision=1, currency=CURRENCY_USD,
            economic_date=IN_DATE, actor="owner", reason="synthetic other event",
            lines=[], no_business_posting=True,
            source_refs=[{"kind": "reviewed_transfer", "ref": "evt-somewhere-else"}])
        posting.link_evidence("evt-somewhere-else", 1,
                              {"kind": "csv_row", "ref": str(inn.original_row_id)})

        with self.assertRaises(st.StatementTransferClaimConflict) as refused:
            self.prepare(out, inn)
        self.assertIn("already links these movements to another event", str(refused.exception))
        self.assertIn(f"row {inn.original_row_id} of evt-somewhere-else", str(refused.exception))
        self.assertEqual(self.ledger_counts()["postings"], 1)
        # The foreign link is preserved as evidence: a conflict is reviewed, not erased.
        self.assertEqual(EvidenceLink.objects.filter(
            posting_record_id=other.posting_record_id, kind="csv_row").count(), 1)

    def test_one_settlement_side_belongs_to_one_register_movement(self):
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        stranger = self.movement(self.savings, 1, on=IN_DATE, description="other row")
        # The stable settlement identity is derived from the two movements, in any
        # naming order; this is that identity for this pair.
        lo, hi = sorted([out.pk, inn.pk])
        event_key = f"evt-transfer-{lo}-{hi}"
        claim = self.existing_claim(stranger, event_key=f"evt-holder-{stranger.pk}")
        claim.event_key = event_key
        claim.side = RESOLUTION_SIDE_OUT
        claim.kind = MOVEMENT_RESOLUTION_TRANSFER
        claim.save()

        with self.assertRaises(st.StatementTransferClaimConflict) as refused:
            self.prepare(out, inn)
        self.assertIn("already claimed by movement", str(refused.exception))
        self.assertIn(str(stranger.pk), str(refused.exception))
        self.assertEqual(self.ledger_counts()["postings"], 1)


# ---------------------------------------------------------------------------
# Staleness, replay, and one request id meaning one thing
# ---------------------------------------------------------------------------

class ReplayAndStalenessTests(TransferTestBase):
    def test_a_preview_that_moved_is_refused_as_stale(self):
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        preview = self.prepare(out, inn)
        extra = self.occurrence(out, reason="the same transfer in a second export")

        with self.assertRaises(st.StatementTransferStalePreview) as refused:
            self.confirm(out, inn, preview=preview)
        self.assertIn("no longer preview as the pairing", str(refused.exception))
        self.assertEqual(self.ledger_counts()["postings"], 0)
        self.assertEqual(self.ledger_counts()["resolutions"], 0)

        fresh = self.prepare(out, inn)
        self.assertNotEqual(fresh.digest, preview.digest)
        result = self.confirm(out, inn, preview=fresh)
        self.assertEqual(sorted(result.attached_rows),
                         sorted([out.original_row_id, extra.pk, inn.original_row_id]))

    def test_an_exact_replay_returns_the_recorded_claim_and_writes_nothing_again(self):
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        preview = self.prepare(out, inn)
        request_id = uuid.uuid4()

        first = self.confirm(out, inn, preview=preview, request_id=request_id)
        settled = self.ledger_counts()
        replay = self.confirm(out, inn, preview=preview, request_id=request_id)
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.posting_record_id, first.posting_record_id)
        self.assertEqual(replay.event_key, first.event_key)
        self.assertEqual(replay.request_digest, first.request_digest)
        self.assertEqual(replay.mapping, st.MAPPING_RESERVE)
        self.assertEqual(replay.gross_cents, 45000)
        self.assertEqual(replay.settlement_date, SETTLEMENT.isoformat())
        self.assertEqual({item["resolution_id"] for item in replay.resolutions},
                         {item["resolution_id"] for item in first.resolutions})
        self.assertEqual(replay.attached_rows, ())
        self.assertEqual(self.ledger_counts(), settled)

        again = self.confirm(out, inn, preview=preview, request_id=request_id)
        self.assertTrue(again.replayed)
        self.assertEqual(self.ledger_counts(), settled)

    def test_a_changed_payload_under_the_same_request_id_is_refused(self):
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        preview = self.prepare(out, inn)
        request_id = uuid.uuid4()
        first = self.confirm(out, inn, preview=preview, request_id=request_id,
                             reason="I moved this money myself on 2026-11-03.")
        with self.assertRaises(st.StatementTransferReplayConflict) as refused:
            self.confirm(out, inn, preview=preview, request_id=request_id,
                         reason="Actually it was the other savings account.")
        self.assertIn("already confirmed something else", str(refused.exception))
        self.assertEqual(self.ledger_counts()["postings"], 1)
        self.assertEqual(self.ledger_counts()["resolutions"], 2)
        self.assertEqual(self.posting(first.event_key).fact_snapshot["economic_date"],
                         SETTLEMENT.isoformat())

    def test_one_request_id_cannot_mean_both_a_match_and_a_transfer(self):
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        request_id = uuid.uuid4()
        # The same request id already confirmed an existing-event match for one of
        # these movements. The transfer command checks every claim of this request,
        # not only its own kind, so the collision is refused rather than quietly
        # sharing one request id.
        self.existing_claim(out, request_id=request_id)
        # The replay lookup runs before the register is re-read, so the collision is
        # recognised from the recorded claim of this request id, whatever the pairing
        # would otherwise preview as.
        with self.assertRaises(st.StatementTransferReplayConflict) as refused:
            st.confirm_transfer(out.pk, inn.pk, settlement_date=SETTLEMENT,
                                request_id=request_id, actor="owner",
                                reason="I moved this money myself on 2026-11-03.",
                                expected_digest="0" * 64)
        self.assertIn("cannot mean both a match and a paired transfer", str(refused.exception))
        self.assertEqual(self.ledger_counts()["postings"], 1)
        self.assertEqual(self.ledger_counts()["resolutions"], 1)

    def test_a_digest_is_what_binds_a_confirmation_to_the_reviewed_pairing(self):
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        with self.assertRaises(st.StatementTransferRequestError) as refused:
            st.confirm_transfer(out.pk, inn.pk, settlement_date=SETTLEMENT,
                                request_id=uuid.uuid4(), actor="owner",
                                reason="I moved this money myself on 2026-11-03.",
                                expected_digest="not-a-digest")
        self.assertIn("64-character SHA-256 digest", str(refused.exception))
        preview = self.prepare(out, inn)
        with self.assertRaises(st.StatementTransferStalePreview):
            st.confirm_transfer(out.pk, inn.pk, settlement_date=SETTLEMENT,
                                request_id=uuid.uuid4(), actor="owner",
                                reason="I moved this money myself on 2026-11-03.",
                                expected_digest="0" * 64)
        self.assertEqual(self.ledger_counts()["postings"], 0)
        self.assertEqual(preview.digest, self.prepare(inn, out).digest)


# ---------------------------------------------------------------------------
# Atomicity: one unit of work, or none of it
# ---------------------------------------------------------------------------

class AtomicityAndRaceTests(TransferTestBase):
    MOVEMENT_CLAIM_ERROR = ("UNIQUE constraint failed: "
                            "ledger_statement_movement_resolution.movement_id")

    def test_a_failed_evidence_link_rolls_the_posting_and_both_claims_back(self):
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        preview = self.prepare(out, inn)
        before = self.ledger_counts()

        def refuse(event_key, revision, source_ref, using="default"):
            raise OperationalError("protected document storage refused the link")

        with mock.patch("core.posting.link_evidence", side_effect=refuse):
            with self.assertRaises(OperationalError):
                self.confirm(out, inn, preview=preview)

        self.assertEqual(self.ledger_counts(), before)
        self.assertEqual(PostingRecord.objects.filter(
            event_key=preview.event_key).count(), 0)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        self.assertEqual(EvidenceLink.objects.filter(kind="csv_row").count(), 0)
        # Nothing was consumed: the pairing is still reviewable as it was.
        self.assertEqual(self.prepare(out, inn).digest, preview.digest)

    def test_a_lost_claim_race_is_retried_against_a_fresh_read(self):
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        preview = self.prepare(out, inn)
        before = self.ledger_counts()
        real_create = StatementMovementResolution.objects.create
        attempts = []

        def collide_once(**kwargs):
            attempts.append(kwargs["side"])
            if len(attempts) == 1:
                raise IntegrityError(self.MOVEMENT_CLAIM_ERROR)
            return real_create(**kwargs)

        with mock.patch.object(StatementMovementResolution.objects, "create",
                               side_effect=collide_once):
            result = self.confirm(out, inn, preview=preview)

        self.assertEqual(attempts, [RESOLUTION_SIDE_OUT, RESOLUTION_SIDE_OUT,
                                    RESOLUTION_SIDE_IN])
        self.assertFalse(result.replayed)
        counts = self.ledger_counts()
        self.assertEqual(counts["postings"], before["postings"] + 1)
        self.assertEqual(counts["resolutions"], before["resolutions"] + 2)
        self.assertEqual(counts["lines"], before["lines"] + 2)
        self.assertEqual(self.resolutions(result.event_key).keys(),
                         {RESOLUTION_SIDE_OUT, RESOLUTION_SIDE_IN})

    def test_a_race_that_keeps_refusing_is_reported_as_a_race_with_no_residue(self):
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        preview = self.prepare(out, inn)
        before = self.ledger_counts()

        def always_collide(**kwargs):
            raise IntegrityError(self.MOVEMENT_CLAIM_ERROR)

        with mock.patch.object(StatementMovementResolution.objects, "create",
                               side_effect=always_collide):
            with self.assertRaises(st.StatementTransferRace) as refused:
                self.confirm(out, inn, preview=preview)
        self.assertIn("refused 3 times by concurrent writes", str(refused.exception))
        self.assertIn("nothing was written", str(refused.exception))
        self.assertEqual(self.ledger_counts(), before)
        self.assertEqual(PostingRecord.objects.filter(
            event_key=preview.event_key).count(), 0)

    def test_an_unrelated_integrity_failure_is_never_dressed_up_as_a_race(self):
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        preview = self.prepare(out, inn)
        before = self.ledger_counts()

        def defect(**kwargs):
            raise IntegrityError("NOT NULL constraint failed: "
                                 "ledger_statement_movement_resolution.reason")

        with mock.patch.object(StatementMovementResolution.objects, "create",
                               side_effect=defect):
            with self.assertRaises(IntegrityError):
                self.confirm(out, inn, preview=preview)
        self.assertEqual(self.ledger_counts(), before)

    def test_a_competing_pairing_of_the_same_movements_claims_once(self):
        out = self.movement(self.bank, -45000, on=OUT_DATE)
        inn = self.movement(self.savings, 45000, on=IN_DATE)
        preview = self.prepare(out, inn)
        first = self.confirm(out, inn, preview=preview, request_id=uuid.uuid4())

        # A second, differently-worded request for the same two movements is refused
        # by the recorded claims: one settlement, one pair of claims.
        with self.assertRaises(st.StatementTransferClaimConflict):
            self.confirm(out, inn, preview=preview, request_id=uuid.uuid4())
        self.assertEqual(StatementMovementResolution.objects.count(), 2)
        self.assertEqual(PostingRecord.objects.filter(
            event_key=first.event_key).count(), 1)
        self.assertEqual(len(self.lines(self.posting(first.event_key))), 2)
