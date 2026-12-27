"""M7-002: the ledger report suite, tested against the shared synthetic book.

Controlling contracts: ``M7_002_TICKET.md`` (acceptance examples and boundary),
``M0_ACCOUNTING_CONTRACT.md`` §Report contracts to test and §Corrections and
closed periods, ``M0_REPORTS.md`` (the standard suite, common controls,
drilldown), ``M7_ROADMAP.md`` M7-002 (trial balance and general ledger as the
check on the other three; opening balances, date boundaries, balanced reversals,
period movement versus ending balance; card settlement, reserve transfers and
owner flows separate from operating cash; personally funded business activity
and books with no tracked business cash account), and the identities proven in
``M6_M7_HANDOFF.md``.

The fixture is the M7-001 shared synthetic book — four registers with verified
2026-03-31 opening checkpoints, April activity posted through the accepted
M4/M5 services, April reconciled through the accepted M6 confirmation — plus
the May register movements this ticket names, each posted through the accepted
M4-003 posting adapters:

* 2026-05-20 a $250 business-card settlement paid from business checking;
* 2026-05-22 a $200 transfer from business checking to a tax-reserve savings
  account (a second tracked business cash account);
* 2026-05-25 a $150 owner draw out of business checking;
* 2026-05-27 a $400 owner contribution into business checking;
* 2026-05-02 the walkthrough correction of the mixed personal-card charge
  ($60/$40 -> $70/$30), then a reconfirmed personal-card April.

Ticket acceptance numbers: April receipts $250; net business expense $310 in
April and $320 across April–May after the correction. Business checking ends
May at $1050 from a $1000 reviewed opening, the card liability returns to its
$200 opening position, the reserve holds $200, and assets ($1250) equal
liabilities ($200) plus equity ($1050) including cumulative earnings of -$70.

Covered here:
* trial balance: opening balances derived from posted lines before the window,
  period movement equal to the shared selection, ending balances equal to
  opening plus movement, and debits equal credits proved at every level;
* account activity (general ledger): the carried-in balance, a running balance
  built from the posted lines in order, entry/source links, and a corrected
  period shown as its whole reversal/replacement chain;
* cash-basis P&L: the contracted income/expense totals, each excluded group
  named with its amount, monthly results over the same filters, and a linked
  refund reducing an expense account rather than being netted away;
* financial position: assets = liabilities + equity including cumulative
  current earnings, personal balances excluded, in range and as-of modes;
* cash movement: each tracked cash account reconciles from its classified
  movements, card settlement and internal transfers and owner flows are
  separate from operating cash, personally funded/received business events name
  their source account, and a book with no tracked business cash says so;
* separation and refusal: a Partial coverage label never changes an amount, a
  hand-written coverage label or a hand-assembled request is refused, and every
  report page is authenticated, GET-only, and drills to the journal it read;
* mixed cash lines: one $120 receipt reviewed as $100 service revenue and $20
  client credit allocates exact cents to the operating-receipt and
  client-credit buckets, and its linked reversal/replacement chain takes those
  same cents back out of the same buckets while each account still reconciles;
* the two coverage scopes apart: the selected-window judgment and the
  cumulative-history judgment over the span the carried-in balances are built
  from, including a reviewed historical backfill before the verified opening
  checkpoint and an earlier personally funded business expense, and an
  opening-only window that shows its reviewed balance without claiming either
  "no balance" or verified earlier history;
* scope-carrying links: every report navigation and account drilldown link on
  an authenticated report page carries that page's own ``start``/``end`` or
  ``as_of``, so a drilled-to report reads the window the total came from.

Boundary: no operational aging or receivables view, no period close or signoff
(M7-003), no export package or file reverification (M7-004), no archive or
posting change, and no institution-compatibility claim
(M6_PRIVATE_PROFILE_CHECK.md pending).
"""

from __future__ import annotations

import datetime
import uuid

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from core import ledger
from core import ledger_corrections as corr
from core import ledger_cutover
from core import ledger_mapping as lm
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    ACCOUNT_TYPE_SAVINGS,
    CURRENCY_USD,
    JOURNAL_DIRECTION_CREDIT,
    JOURNAL_DIRECTION_DEBIT,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_PERSONAL,
    Client,
    FinancialAccount,
    JournalEntry,
    LedgerAccount,
)
from core.report_coverage import COVERAGE_COMPLETE, COVERAGE_PARTIAL, report_coverage
from core.report_ledger import (
    BUCKET_CARD_SETTLEMENT,
    BUCKET_CLIENT_CREDIT,
    BUCKET_INTERNAL_TRANSFER,
    BUCKET_OPENING,
    BUCKET_OPERATING_PAYMENT,
    BUCKET_OPERATING_RECEIPT,
    BUCKET_OWNER_FLOW,
    CARD_CHARGE,
    COVERAGE_SCOPE_CUMULATIVE,
    FUNDED_CARD_SETTLEMENT,
    FUNDED_EXPENSE,
    RECEIVED_PAYMENT,
    ReportLedgerAccountMissing,
    ReportLedgerInputError,
    account_activity,
    cash_movement,
    cumulative_coverage,
    financial_position,
    ledger_trial_balance,
    profit_and_loss,
)
from core.report_scope import build_report_request
from core.statement_coverage import GAP_BEFORE_CHECKPOINT
from core.statement_reconciliation_evidence import capture_statement_evidence

from .tests_m6_statement_match import MatchTestBase
from .tests_m7_001 import (
    APRIL_END,
    APRIL_START,
    ANCHOR,
    CARD_CHARGE_DATE,
    CHARGE_DATE,
    CORRECTION_DATE,
    MAY_END,
    MAY_START,
    PDF,
    RECEIPT_DATE,
    REASON,
    REVIEWER,
    ReportBookTestBase,
)

SETTLEMENT_DATE = datetime.date(2026, 5, 20)
NO_CASH_SETTLEMENT_DATE = datetime.date(2026, 4, 20)
TRANSFER_DATE = datetime.date(2026, 5, 22)
DRAW_DATE = datetime.date(2026, 5, 25)
CONTRIBUTION_DATE = datetime.date(2026, 5, 27)
JUNE_END = datetime.date(2026, 6, 30)

# The ticket's acceptance amounts, in integer cents.
APRIL_RECEIPTS = 25000
APRIL_NET_EXPENSE = 31000
APRIL_MAY_NET_EXPENSE = 32000
OPENING_BANK = 100000
OPENING_CARD = 20000
OPENING_PERSONAL_BANK = 50000
OPENING_PERSONAL_CARD = 10000
SETTLEMENT_CENTS = 25000
TRANSFER_CENTS = 20000
DRAW_CENTS = 15000
CONTRIBUTION_CENTS = 40000

# A receipt the owner reviewed as two things at once (M0_ACCOUNTING_CONTRACT
# rows 28-33), and the reviewed re-split that supersedes it.
MIXED_RECEIPT_DATE = datetime.date(2026, 5, 8)
MIXED_RESPLIT_DATE = datetime.date(2026, 5, 18)
MIXED_TOTAL = 12000
MIXED_SERVICE = 10000
MIXED_CREDIT = 2000
RESPLIT_SERVICE = 9000
RESPLIT_CREDIT = 3000


def bank_code(book):
    return f"FA-{book.bank.pk}"


def card_code(book):
    return f"FA-{book.card.pk}"


def reserve_code(book):
    return f"FA-{book.reserve.pk}"


# ---------------------------------------------------------------------------
# The shared book, extended with the register movements this ticket names.
# ---------------------------------------------------------------------------


class LedgerBookTestBase(ReportBookTestBase):
    """The M7-001 book plus a tax-reserve register, the four May register
    movements, the walkthrough correction and May reconciliations."""

    def setUp(self):
        super().setUp()
        self.reserve = FinancialAccount.objects.create(
            name="Tax reserve savings", account_type=ACCOUNT_TYPE_SAVINGS,
            ownership=OWNERSHIP_BUSINESS, currency=CURRENCY_USD)
        ledger_cutover.record_opening_position(
            account=self.reserve, closing_balance_cents=0, economic_date=ANCHOR,
            source_ref={"kind": "statement", "ref": f"synthetic-m7-anchor-{self.reserve.pk}"},
            reviewer=REVIEWER)
        self.pdfs[self.reserve.pk] = capture_statement_evidence(
            self.reserve.pk, PDF, f"synthetic-m7-{self.reserve.pk}.pdf", "synthetic-owner")
        self.openings[self.reserve] = 0
        self.periods[self.reserve.pk] = self.confirm_period(
            self.reserve, APRIL_START, APRIL_END, close=0)

        self.posted_movements = self.post_may_movements()
        self.corrected = self.correct_personal_charge()
        # The correction moves the personal card's reconciled April to Needs
        # Recheck; reconfirming it is the accepted M6-005 recheck, and it is
        # what lets the April-May report read Complete.
        self.reconfirm_period(self.personal_card, APRIL_START, APRIL_END,
                              close=OPENING_PERSONAL_CARD)
        for account, cents in self.openings.items():
            self.periods[account.pk] = self.confirm_period(
                account, MAY_START, MAY_END, close=cents)

    def post_may_movements(self):
        """The four register movements, each posted once through its accepted
        M4-003 posting adapter (rule 3: none of them is income or expense)."""
        posted = {}
        posted["settlement"] = lm.post_card_settlement(
            event_key="evt-synthetic-settlement-1", settlement_date=SETTLEMENT_DATE,
            card_account=self.card, from_account=self.bank,
            amount_cents=SETTLEMENT_CENTS, actor="synthetic owner",
            reason="Owner paid the business card from business checking.")
        posted["transfer"] = lm.post_reserve_transfer(
            event_key="evt-synthetic-reserve-1", transfer_date=TRANSFER_DATE,
            from_account=self.bank, to_account=self.reserve,
            amount_cents=TRANSFER_CENTS, actor="synthetic owner",
            reason="Owner moved tax reserve money between business accounts.")
        posted["draw"] = lm.post_owner_draw(
            event_key="evt-synthetic-draw-1", transfer_date=DRAW_DATE,
            business_account=self.bank, amount_cents=DRAW_CENTS,
            actor="synthetic owner", reason="Owner took money out of the business.")
        posted["contribution"] = lm.post_owner_contribution(
            event_key="evt-synthetic-contribution-1",
            transfer_date=CONTRIBUTION_DATE, business_account=self.bank,
            amount_cents=CONTRIBUTION_CENTS, actor="synthetic owner",
            reason="Owner funded the business from personal money.")
        return posted

    # --- reads ---------------------------------------------------------------
    def april(self):
        return self.request(start=APRIL_START, end=APRIL_END)

    def april_may(self):
        return self.request(start=APRIL_START, end=MAY_END)

    def as_of(self, day):
        return self.request(as_of=day)

    def trial(self, request=None):
        return ledger_trial_balance(request or self.april_may())

    def pnl(self, request=None):
        return profit_and_loss(request or self.april_may())

    def position(self, request=None):
        return financial_position(request or self.april_may())

    def cash(self, request=None):
        return cash_movement(request or self.april_may())

    def detail(self, code, request=None):
        return account_activity(request or self.april_may(), code)

    @staticmethod
    def row(report, code):
        return next(row for row in report["accounts"] if row["code"] == code)

    @staticmethod
    def bucket(report, name):
        return next(row for row in report["bucket_totals"] if row["bucket"] == name)

    @staticmethod
    def account_bucket(report, code, name):
        account = next(row for row in report["accounts"] if row["code"] == code)
        for row in account["buckets"]:
            if row["bucket"] == name:
                return row
        return None


# ---------------------------------------------------------------------------
# Trial balance: opening, movement, ending, and the control totals.
# ---------------------------------------------------------------------------


class TrialBalanceTests(LedgerBookTestBase):
    def test_every_band_proves_debits_equal_credits(self):
        report = self.trial()
        for band in ("opening_totals", "period_totals", "ending_totals"):
            self.assertTrue(report[band]["balanced"], band)
        self.assertEqual(report["opening_totals"]["debit_cents"],
                         report["opening_totals"]["credit_cents"])
        # Opening: Dr FA-bank 100000 + Dr 3000 20000 = Cr 3000 100000 + Cr FA-card 20000.
        self.assertEqual(report["opening_totals"]["debit_cents"], 120000)
        self.assertEqual(report["ending_totals"]["debit_cents"],
                         report["opening_totals"]["debit_cents"]
                         + report["period_totals"]["debit_cents"])

    def test_opening_balances_come_from_posted_lines_before_the_window(self):
        report = self.trial()
        bank = self.row(report, bank_code(self))
        card = self.row(report, card_code(self))
        opening_equity = self.row(report, "3000")
        self.assertEqual(bank["opening_balance_cents"], OPENING_BANK)
        self.assertEqual(card["opening_balance_cents"], OPENING_CARD)
        self.assertEqual(opening_equity["opening_balance_cents"],
                         OPENING_BANK - OPENING_CARD)
        # An opening balance is named to the entries that produced it.
        self.assertTrue(bank["opening_entry_ids"])
        self.assertTrue(bank["balance_only_entry_ids"])
        # Nothing had been earned or spent before the window.
        self.assertEqual(self.row(report, "4000")["opening_balance_cents"], 0)
        self.assertEqual(self.row(report, "5000")["opening_balance_cents"], 0)

    def test_ending_balance_equals_opening_plus_period_movement_for_every_account(self):
        report = self.trial()
        for row in report["accounts"]:
            self.assertEqual(
                row["ending_balance_cents"],
                row["opening_balance_cents"] + row["movement_balance_cents"],
                row["code"])
        bank = self.row(report, bank_code(self))
        self.assertEqual(bank["period_movement_cents"],
                         APRIL_RECEIPTS - SETTLEMENT_CENTS - TRANSFER_CENTS
                         - DRAW_CENTS + CONTRIBUTION_CENTS)
        self.assertEqual(bank["ending_balance_cents"], 105000)
        # A credit-normal account shows its movement in its own direction: the
        # contribution side grew owner contributions by $470 of credit.
        contributions = self.row(report, "3100")
        self.assertEqual(contributions["movement_balance_cents"], 47000)
        self.assertEqual(contributions["ending_balance_cents"], 47000)
        self.assertEqual(self.row(report, reserve_code(self))["ending_balance_cents"],
                         TRANSFER_CENTS)

    def test_period_movement_is_exactly_the_shared_selection(self):
        request = self.april_may()
        expected: dict = {}
        for line in self.lines(request):
            signed = (line.amount_cents if line.direction == JOURNAL_DIRECTION_DEBIT
                      else -line.amount_cents)
            expected[line.account.code] = expected.get(line.account.code, 0) + signed
        report = self.trial(request)
        for code, net in expected.items():
            self.assertEqual(self.row(report, code)["period_movement_cents"], net, code)
        # The card liability moved in and back out inside the window.
        card = self.row(report, card_code(self))
        self.assertEqual(card["period_debit_cents"], SETTLEMENT_CENTS)
        self.assertEqual(card["period_credit_cents"], 25000)
        self.assertEqual(card["period_movement_cents"], 0)
        self.assertEqual(card["ending_balance_cents"], OPENING_CARD)

    def test_the_card_charge_and_settlement_keep_the_liability_visible_once(self):
        card = self.row(self.trial(), card_code(self))
        self.assertEqual(card["opening_balance_cents"], OPENING_CARD)
        self.assertEqual(card["ending_balance_cents"], OPENING_CARD)
        settlement = JournalEntry.objects.get(event_key="evt-synthetic-settlement-1")
        charge = JournalEntry.objects.get(event_key=f"evt-expense-{self.card_charge.pk}")
        # The reviewed opening checkpoint is balance-only; the charge and the
        # settlement are ordinary posted movement, and both are named.
        self.assertTrue(card["balance_only_entry_ids"])
        self.assertNotIn(settlement.pk, card["balance_only_entry_ids"])
        self.assertIn(settlement.pk, card["period_entry_ids"])
        self.assertIn(charge.pk, card["period_entry_ids"])

    def test_reversal_and_replacement_entries_stay_counted(self):
        report = self.trial()
        self.assertTrue(report["reversal_entry_ids"])
        self.assertTrue(report["correction_entry_ids"])
        expense = self.row(report, "5000")
        self.assertEqual(expense["period_debit_cents"], 25000 + 7000 + 6000)
        self.assertEqual(expense["period_credit_cents"], 6000)
        self.assertEqual(expense["period_movement_cents"], APRIL_MAY_NET_EXPENSE)

    def test_an_as_of_report_carries_balances_through_that_date(self):
        report = self.trial(self.as_of(RECEIPT_DATE))
        bank = self.row(report, bank_code(self))
        # The window is exactly 2026-04-10: the reviewed anchor carries in, the
        # receipt posted on that date is the movement.
        self.assertEqual(bank["opening_balance_cents"], OPENING_BANK)
        self.assertEqual(bank["period_movement_cents"], APRIL_RECEIPTS)
        self.assertEqual(bank["ending_balance_cents"], 125000)
        # The reserve register has no posted line yet on that date at all: an
        # absent account is not shown as a zero the report invented.
        self.assertNotIn(reserve_code(self),
                         {row["code"] for row in report["accounts"]})
        # A later as-of carries April in and shows no movement on that day.
        later = self.row(self.trial(self.as_of(APRIL_END)), bank_code(self))
        self.assertEqual(later["opening_balance_cents"], 125000)
        self.assertEqual(later["period_movement_cents"], 0)
        self.assertEqual(later["ending_balance_cents"], 125000)
        # Activity after the as-of date is not selected at all: no expense had
        # been posted on or before 2026-04-10, so no expense account appears.
        codes = {row["code"] for row in report["accounts"]}
        self.assertNotIn("5000", codes)
        self.assertNotIn("3100", codes)
        self.assertIn("4000", codes)

    def test_a_hand_assembled_request_is_refused_not_guessed(self):
        with self.assertRaises(ReportLedgerInputError):
            ledger_trial_balance({"economic_window": {"start": "2026-04-01",
                                                      "end": "2026-04-30"}})

    def test_a_hand_written_coverage_label_is_refused(self):
        with self.assertRaises(ReportLedgerInputError):
            ledger_trial_balance(self.april_may(), coverage={"status": "Complete"})

    def lines(self, request):
        from core.report_scope import select_journal_lines
        return list(select_journal_lines(request))


# ---------------------------------------------------------------------------
# Account activity (general ledger).
# ---------------------------------------------------------------------------


class AccountActivityTests(LedgerBookTestBase):
    def test_the_carried_in_balance_runs_forward_from_posted_lines(self):
        report = self.detail(bank_code(self))
        self.assertEqual(report["beginning_balance_cents"], OPENING_BANK)
        self.assertTrue(report["beginning_entry_ids"])
        self.assertEqual(report["ending_balance_cents"], 105000)
        self.assertEqual(report["movement_net_cents"], 5000)
        # The running balance is the beginning balance plus each posted line.
        running = report["beginning_balance_cents"]
        for line in report["lines"]:
            running += line["movement_cents"]
        self.assertEqual(running, report["ending_balance_cents"])
        self.assertEqual(report["lines"][-1]["running_balance_cents"], 105000)

    def test_each_line_links_to_its_entry_and_its_recorded_source(self):
        report = self.detail(bank_code(self))
        receipt_lines = [line for line in report["lines"]
                         if line["event_key"] == f"evt-receipt-{self.payment.pk}"]
        self.assertTrue(receipt_lines)
        links = receipt_lines[0]["source_links"]
        self.assertEqual([link["kind"] for link in links], ["m3_receipt"])
        self.assertEqual(links[0]["ref"], str(self.payment.pk))
        self.assertEqual(links[0]["account_name"], self.bank.name)

    def test_a_corrected_account_shows_the_whole_chain_not_a_restated_number(self):
        report = self.detail("5000")
        by_entry = {line["entry_id"]: line for line in report["lines"]}
        original = next(line for line in report["lines"]
                        if line["amount_cents"] == 6000 and line["direction"] == JOURNAL_DIRECTION_DEBIT)
        reversal = next(line for line in report["lines"]
                        if line["amount_cents"] == 6000 and line["direction"] == JOURNAL_DIRECTION_CREDIT)
        replacement = next(line for line in report["lines"]
                           if line["amount_cents"] == 7000)
        self.assertEqual(reversal["reverses_id"], original["entry_id"])
        self.assertIn(reversal["entry_id"], original["reversed_by_ids"])
        self.assertEqual(replacement["replaces_id"], original["entry_id"])
        self.assertIn(replacement["entry_id"], original["replaced_by_ids"])
        self.assertEqual(original["type_label"], "Posting")
        self.assertEqual(reversal["type_label"], "Reversal")
        self.assertEqual(replacement["type_label"], "Correction")
        # The reversal and the replacement both carry the reviewed effective
        # date, and both stay listed.
        self.assertEqual(reversal["economic_date"], replacement["economic_date"])
        self.assertEqual(reversal["economic_date"], CORRECTION_DATE)
        self.assertEqual(len(by_entry), len(report["lines"]))
        self.assertEqual(report["ending_balance_cents"], APRIL_MAY_NET_EXPENSE)

    def test_an_account_with_no_posted_line_is_still_a_real_account(self):
        report = self.detail("2100")
        self.assertEqual(report["account"]["label"], "Client Credits")
        self.assertEqual(report["beginning_balance_cents"], 0)
        self.assertEqual(report["ending_balance_cents"], 0)
        self.assertEqual(report["lines"], [])

    def test_an_account_that_names_nothing_is_refused(self):
        with self.assertRaises(ReportLedgerAccountMissing):
            self.detail("9999")

    def test_a_personal_register_has_no_general_ledger_because_it_was_never_journaled(self):
        with self.assertRaises(ReportLedgerAccountMissing):
            self.detail(f"FA-{self.personal_card.pk}")


# ---------------------------------------------------------------------------
# Cash-basis profit and loss.
# ---------------------------------------------------------------------------


class ProfitAndLossTests(LedgerBookTestBase):
    def test_april_income_and_expense_match_the_walkthrough_amounts(self):
        report = self.pnl(self.april())
        self.assertEqual(report["income_total_cents"], APRIL_RECEIPTS)
        self.assertEqual(report["expense_total_cents"], APRIL_NET_EXPENSE)
        self.assertEqual(report["net_income_cents"], APRIL_RECEIPTS - APRIL_NET_EXPENSE)
        self.assertEqual([row["code"] for row in report["income"]], ["4000"])
        self.assertEqual([row["code"] for row in report["expense"]], ["5000"])

    def test_the_correction_moves_the_window_expense_to_320_not_april(self):
        april = self.pnl(self.april())
        span = self.pnl(self.april_may())
        self.assertEqual(april["expense_total_cents"], APRIL_NET_EXPENSE)
        self.assertEqual(span["expense_total_cents"], APRIL_MAY_NET_EXPENSE)
        self.assertEqual(april["income_total_cents"], span["income_total_cents"])
        # The corrected expense account names the whole chain behind its total.
        expense = next(row for row in span["expense"] if row["code"] == "5000")
        self.assertEqual(len(expense["entry_ids"]), 4)

    def test_monthly_results_reuse_the_same_filters_and_sum_to_the_window(self):
        report = self.pnl()
        months = {row["month"]: row for row in report["monthly"]}
        self.assertEqual(sorted(months), ["2026-04", "2026-05"])
        self.assertEqual(months["2026-04"]["income_cents"], APRIL_RECEIPTS)
        self.assertEqual(months["2026-04"]["expense_cents"], APRIL_NET_EXPENSE)
        self.assertEqual(months["2026-05"]["expense_cents"], 1000)
        self.assertEqual(months["2026-05"]["income_cents"], 0)
        self.assertEqual(sum(row["net_cents"] for row in report["monthly"]),
                         report["net_income_cents"])

    def test_owner_flows_transfers_settlement_and_opening_positions_are_excluded_by_name(self):
        report = self.pnl()
        excluded = {row["code"]: row for row in report["excluded"]}
        for code, why in ((bank_code(self), "tracked business account"),
                          (card_code(self), "card"),
                          (reserve_code(self), "tracked business account"),
                          ("3100", "owner funding"),
                          ("3200", "owner use"),
                          ("3000", "opening")):
            self.assertIn(code, excluded, code)
            self.assertIn(why, excluded[code]["reason"], code)
        # Naming an exclusion is not the same as counting it.
        self.assertEqual(report["expense_total_cents"], APRIL_MAY_NET_EXPENSE)
        self.assertEqual(report["income_total_cents"], APRIL_RECEIPTS)
        # The card settlement moved $250 through the card liability inside
        # this window and contributed nothing to the result.
        self.assertEqual(excluded[card_code(self)]["period_debit_cents"], SETTLEMENT_CENTS)
        self.assertEqual(excluded[card_code(self)]["period_credit_cents"], 25000)
        self.assertEqual(excluded["3200"]["period_debit_cents"], DRAW_CENTS)

    def test_a_linked_refund_reduces_the_expense_account_it_credits(self):
        self.refund(self.card_charge, self.card, 10000,
                    on=datetime.date(2026, 5, 10))
        report = self.pnl()
        self.assertEqual(report["expense_total_cents"], APRIL_MAY_NET_EXPENSE - 10000)
        expense = next(row for row in report["expense"] if row["code"] == "5000")
        self.assertEqual(expense["credit_cents"], 6000 + 10000)
        # The refund also reduces the card liability, not a second expense.
        card = self.row(self.trial(), card_code(self))
        self.assertEqual(card["ending_balance_cents"], OPENING_CARD - 10000)

    def test_an_unpaid_invoice_never_appears_as_revenue(self):
        # Nothing here ages or collects an invoice; a receipt is what posts.
        report = self.pnl()
        self.assertEqual(report["income_total_cents"], APRIL_RECEIPTS)
        self.assertNotIn("1200", {row["code"] for row in report["income"]})


# ---------------------------------------------------------------------------
# Management financial position.
# ---------------------------------------------------------------------------


class FinancialPositionTests(LedgerBookTestBase):
    def test_assets_equal_liabilities_plus_equity_including_current_earnings(self):
        report = self.position()
        self.assertEqual(report["as_of"], MAY_END)
        self.assertEqual(report["assets_total_cents"], 125000)
        self.assertEqual(report["liabilities_total_cents"], OPENING_CARD)
        self.assertEqual(report["current_earnings_cents"],
                         APRIL_RECEIPTS - APRIL_MAY_NET_EXPENSE)
        self.assertEqual(report["equity_total_cents"], 105000)
        self.assertEqual(report["liabilities_plus_equity_cents"], 125000)
        self.assertTrue(report["balanced"])
        self.assertEqual({row["code"] for row in report["assets"]},
                         {bank_code(self), reserve_code(self)})
        self.assertEqual({row["code"] for row in report["liabilities"]},
                         {card_code(self)})

    def test_personal_balances_are_excluded_and_named_as_excluded(self):
        report = self.position()
        posted = ({row["code"] for row in report["assets"]}
                  | {row["code"] for row in report["liabilities"]}
                  | {row["code"] for row in report["equity_accounts"]})
        for account in (self.personal_bank, self.personal_card):
            self.assertNotIn(f"FA-{account.pk}", posted)
        named = {row["id"] for row in report["excluded_personal_accounts"]}
        self.assertIn(self.personal_bank.pk, named)
        self.assertIn(self.personal_card.pk, named)
        # The business side of the personal-card activity is what does appear:
        # as owner contribution, never as the personal register itself.
        self.assertIn("3100", {row["code"] for row in report["equity_accounts"]})

    def test_accounts_receivable_is_not_a_business_asset_in_this_ledger(self):
        report = self.position()
        self.assertNotIn("1200", {row["code"] for row in report["assets"]})

    def test_an_as_of_statement_balances_through_one_date(self):
        report = self.position(self.as_of(APRIL_END))
        self.assertEqual(report["as_of"], APRIL_END)
        self.assertEqual(report["assets_total_cents"], 125000)
        self.assertEqual(report["liabilities_total_cents"], OPENING_CARD + 25000)
        self.assertEqual(report["current_earnings_cents"],
                         APRIL_RECEIPTS - APRIL_NET_EXPENSE)
        self.assertEqual(report["equity_total_cents"], 80000)
        self.assertTrue(report["balanced"])


# ---------------------------------------------------------------------------
# Business cash movement.
# ---------------------------------------------------------------------------


class CashMovementTests(LedgerBookTestBase):
    def test_reversed_card_settlement_remains_in_settlement_bucket(self):
        corr.reverse_to_no_post(
            "evt-synthetic-settlement-1", target_revision=1,
            actor="synthetic owner", reason="Reverse the settlement.",
            economic_date=SETTLEMENT_DATE, currency=CURRENCY_USD)
        report = cash_movement(self.april_may())
        self.assertEqual(self.bucket(report, BUCKET_CARD_SETTLEMENT)["movement_cents"], 0)
        self.assertTrue(all(account["reconciles"] for account in report["accounts"]))

    def test_each_tracked_cash_account_reconciles_from_its_classified_movements(self):
        report = self.cash()
        self.assertTrue(report["business_cash_tracked"])
        self.assertEqual({row["ledger_code"] for row in report["tracked_cash_accounts"]},
                         {bank_code(self), reserve_code(self)})
        self.assertEqual(len(report["accounts"]), 2)
        for row in report["accounts"]:
            self.assertTrue(row["reconciles"], row["code"])
            self.assertEqual(row["beginning_balance_cents"] + row["movement_cents"],
                             row["ending_balance_cents"], row["code"])
        bank = self.row(report, bank_code(self))
        self.assertEqual(bank["beginning_balance_cents"], OPENING_BANK)
        self.assertEqual(bank["ending_balance_cents"], 105000)
        self.assertEqual(report["total_beginning_cents"], OPENING_BANK)
        self.assertEqual(report["total_ending_cents"], 125000)
        self.assertEqual(self.account_bucket(report, reserve_code(self),
                                             BUCKET_INTERNAL_TRANSFER)["movement_cents"],
                         TRANSFER_CENTS)

    def test_operating_cash_owner_flows_settlement_and_transfers_stay_apart(self):
        report = self.cash()
        self.assertEqual(self.bucket(report, BUCKET_OPERATING_RECEIPT)["movement_cents"],
                         APRIL_RECEIPTS)
        self.assertEqual(self.bucket(report, BUCKET_OPERATING_PAYMENT)["movement_cents"], 0)
        self.assertEqual(self.bucket(report, BUCKET_CARD_SETTLEMENT)["movement_cents"],
                         -SETTLEMENT_CENTS)
        self.assertEqual(self.bucket(report, BUCKET_OWNER_FLOW)["movement_cents"],
                         CONTRIBUTION_CENTS - DRAW_CENTS)
        self.assertEqual(self.bucket(report, BUCKET_INTERNAL_TRANSFER)["movement_cents"], 0)
        self.assertEqual(self.bucket(report, BUCKET_CLIENT_CREDIT)["movement_cents"], 0)
        self.assertEqual(self.bucket(report, BUCKET_OPENING)["movement_cents"], 0)
        self.assertEqual(report["unclassified_entry_ids"], [])
        # Each bucket names the entries behind it.
        settlement = self.account_bucket(report, bank_code(self), BUCKET_CARD_SETTLEMENT)
        self.assertEqual(settlement["entry_ids"],
                         [JournalEntry.objects.get(
                             event_key="evt-synthetic-settlement-1").pk])
        owner_flow = self.account_bucket(report, bank_code(self), BUCKET_OWNER_FLOW)
        self.assertEqual(len(owner_flow["entry_ids"]), 2)

    def test_an_internal_transfer_changes_cash_location_not_total_cash(self):
        report = self.cash()
        self.assertEqual(report["internal_transfer_net_cents"], 0)
        self.assertEqual(self.account_bucket(report, bank_code(self),
                                             BUCKET_INTERNAL_TRANSFER)["movement_cents"],
                         -TRANSFER_CENTS)
        # Total cash moved only by operating, owner and settlement amounts.
        self.assertEqual(report["total_movement_cents"],
                         APRIL_RECEIPTS - SETTLEMENT_CENTS
                         + CONTRIBUTION_CENTS - DRAW_CENTS)

    def test_card_settlement_is_not_counted_as_an_expense_again(self):
        cash = self.cash()
        pnl = self.pnl()
        self.assertEqual(self.bucket(cash, BUCKET_CARD_SETTLEMENT)["movement_cents"],
                         -SETTLEMENT_CENTS)
        self.assertEqual(pnl["expense_total_cents"], APRIL_MAY_NET_EXPENSE)
        self.assertEqual(self.row(self.trial(), card_code(self))["ending_balance_cents"],
                         OPENING_CARD)

    def test_personally_funded_and_received_business_events_name_their_source_account(self):
        report = self.cash()
        events = report["personally_funded_events"]
        original = next(event for event in events
                        if event["event_key"] == f"evt-expense-{self.personal_charge.pk}")
        self.assertEqual(original["kind"], FUNDED_EXPENSE)
        self.assertEqual(original["amount_cents"], 6000)
        self.assertEqual(original["source_accounts"], [self.personal_card.name])
        self.assertEqual([link["kind"] for link in original["source_links"]],
                         ["expense_capture"])
        # The correction chain appears too, and its signed amounts net to the
        # corrected $70 rather than counting the superseded $60 twice.
        chain = [event for event in events if event["economic_date"] == CORRECTION_DATE]
        self.assertEqual(len(chain), 2)
        self.assertEqual(sum(event["amount_cents"] for event in chain), 1000)
        self.assertEqual(sum(event["amount_cents"] for event in events
                             if event["kind"] == FUNDED_EXPENSE), 7000)

    def test_business_card_charges_are_listed_as_charges_not_as_cash_movement(self):
        report = self.cash()
        charges = report["business_card_charge_events"]
        self.assertEqual(len(charges), 1)
        self.assertEqual(charges[0]["kind"], CARD_CHARGE)
        self.assertEqual(charges[0]["amount_cents"], 25000)
        self.assertEqual(charges[0]["economic_date"], CARD_CHARGE_DATE)
        # No tracked business cash moved on the charge date: the charge entry
        # appears in no cash-account bucket at all.
        charge_entry_id = JournalEntry.objects.get(
            event_key=f"evt-expense-{self.card_charge.pk}").pk
        for account in report["accounts"]:
            for bucket in account["buckets"]:
                self.assertNotIn(charge_entry_id, bucket["entry_ids"], account["code"])

    def test_a_movement_never_closes_a_coverage_gap_and_coverage_never_moves_money(self):
        wide = self.request(start=APRIL_START, end=JUNE_END)
        covered = self.cash()
        partial = self.cash(wide)
        self.assertEqual(covered["coverage"]["status"], COVERAGE_COMPLETE)
        self.assertEqual(partial["coverage"]["status"], COVERAGE_PARTIAL)
        self.assertTrue(partial["coverage"]["reasons"])
        for row in partial["accounts"]:
            self.assertEqual(row["movement_cents"],
                             next(other for other in covered["accounts"]
                                  if other["code"] == row["code"])["movement_cents"],
                             row["code"])
        for reason in partial["coverage"]["reasons"]:
            self.assertIn("detail", reason)
            self.assertIn("account_name", reason)

    def test_a_coverage_label_taken_from_another_window_is_refused(self):
        with self.assertRaises(ReportLedgerInputError):
            cash_movement(self.april_may(),
                          coverage=report_coverage(self.april()))


# ---------------------------------------------------------------------------
# A book with no tracked business cash account.
# ---------------------------------------------------------------------------


class NoBusinessCashBookTests(MatchTestBase):
    """The roadmap's other shape: a business card and personal registers only,
    with no tracked business cash account at all."""

    def setUp(self):
        # Deliberately not MatchTestBase's book: no business checking here.
        self.customer = Client.objects.create(name="Synthetic customer")
        self.card = FinancialAccount.objects.create(
            name="Business card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership=OWNERSHIP_BUSINESS, currency=CURRENCY_USD)
        self.personal_card = FinancialAccount.objects.create(
            name="Personal card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership=OWNERSHIP_PERSONAL, currency=CURRENCY_USD)
        self.personal_bank = FinancialAccount.objects.create(
            name="Personal checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_PERSONAL, currency=CURRENCY_USD)
        ledger.ensure_chart()
        self.category = LedgerAccount.objects.get(code="5000")
        for account, cents in ((self.card, OPENING_CARD),
                               (self.personal_bank, OPENING_PERSONAL_BANK),
                               (self.personal_card, OPENING_PERSONAL_CARD)):
            ledger_cutover.record_opening_position(
                account=account, closing_balance_cents=cents, economic_date=ANCHOR,
                source_ref={"kind": "statement",
                            "ref": f"synthetic-m7002-nocash-{account.pk}"},
                reviewer=REVIEWER)
        self.payment = self.receipt(self.personal_bank, APRIL_RECEIPTS,
                                    received_on=RECEIPT_DATE)
        self.card_charge = self.charge(self.card, 25000, on=CARD_CHARGE_DATE)
        self.personal_charge = self.charge(
            self.personal_card, 10000, on=CHARGE_DATE, personal_cents=4000)
        lm.post_card_settlement(
            event_key="evt-synthetic-personal-settlement-1",
            settlement_date=NO_CASH_SETTLEMENT_DATE, card_account=self.card,
            from_account=self.personal_card, amount_cents=10000,
            actor="synthetic owner",
            reason="Owner paid the business card from the personal card.")

    def request(self):
        return build_report_request(start_date=APRIL_START, end_date=APRIL_END)

    @staticmethod
    def row(report, code):
        return next(row for row in report["accounts"] if row["code"] == code)

    def test_the_report_says_no_business_cash_is_tracked_instead_of_a_zero_flow(self):
        report = cash_movement(self.request())
        self.assertFalse(report["business_cash_tracked"])
        self.assertEqual(report["tracked_cash_accounts"], [])
        self.assertEqual(report["accounts"], [])
        self.assertIsNone(report["total_beginning_cents"])
        self.assertIsNone(report["total_movement_cents"])
        self.assertIsNone(report["total_ending_cents"])
        self.assertIn("No business cash account is tracked", report["statement"])
        for row in report["bucket_totals"]:
            self.assertEqual(row["movement_cents"], 0, row["bucket"])

    def test_the_business_that_happened_is_listed_with_its_source_account(self):
        report = cash_movement(self.request())
        events = report["personally_funded_events"]
        by_kind = {event["kind"]: event for event in events}
        self.assertEqual(set(by_kind),
                         {RECEIVED_PAYMENT, FUNDED_EXPENSE, FUNDED_CARD_SETTLEMENT})
        self.assertEqual(by_kind[RECEIVED_PAYMENT]["amount_cents"], APRIL_RECEIPTS)
        self.assertEqual(by_kind[RECEIVED_PAYMENT]["source_accounts"],
                         [self.personal_bank.name])
        self.assertEqual(by_kind[FUNDED_EXPENSE]["amount_cents"], 6000)
        self.assertEqual(by_kind[FUNDED_EXPENSE]["source_accounts"],
                         [self.personal_card.name])
        self.assertEqual(by_kind[FUNDED_CARD_SETTLEMENT]["amount_cents"], 10000)
        self.assertEqual(report["business_card_charge_events"][0]["amount_cents"], 25000)

    def test_the_ledger_still_balances_and_no_cash_asset_account_appears(self):
        trial = ledger_trial_balance(self.request())
        for band in ("opening_totals", "period_totals", "ending_totals"):
            self.assertTrue(trial[band]["balanced"], band)
        codes = {row["code"] for row in trial["accounts"]}
        self.assertEqual(codes, {card_code(self), "3000", "3100", "3200", "4000", "5000"})
        for row in trial["accounts"]:
            self.assertNotEqual(row["role"], "asset_cash", row["code"])
        self.assertEqual(self.row(trial, card_code(self))["ending_balance_cents"],
                         OPENING_CARD + 25000 - 10000)
        # A business payment received into a personal account is an owner draw
        # of the proceeds, never a business cash asset. A draw reduces equity,
        # so it shows as a negative credit-normal balance.
        self.assertEqual(self.row(trial, "3200")["ending_balance_cents"], -APRIL_RECEIPTS)

    def test_the_business_result_is_reported_without_business_cash(self):
        pnl = profit_and_loss(self.request())
        self.assertEqual(pnl["income_total_cents"], APRIL_RECEIPTS)
        self.assertEqual(pnl["expense_total_cents"], APRIL_NET_EXPENSE)
        self.assertEqual(pnl["net_income_cents"], APRIL_RECEIPTS - APRIL_NET_EXPENSE)

    def test_an_uncovered_book_is_labeled_partial_and_named(self):
        report = cash_movement(self.request())
        self.assertEqual(report["coverage"]["status"], COVERAGE_PARTIAL)
        names = {reason["account_name"] for reason in report["coverage"]["reasons"]}
        self.assertIn(self.card.name, names)
        self.assertIn(self.personal_card.name, names)
        self.assertFalse(report["coverage"]["claims"]["source_files_reverified"])


# ---------------------------------------------------------------------------
# Authenticated report pages: derived reads only, GET-only, drilled to source.
# ---------------------------------------------------------------------------


class LedgerReportViewTests(LedgerBookTestBase):
    REPORT_PAGES = ("reports", "report_trial_balance", "report_profit_and_loss",
                    "report_financial_position", "report_cash_movement")

    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(
            "synthetic-owner", password="synthetic-report-password")
        self.scope = f"?start={APRIL_START.isoformat()}&end={MAY_END.isoformat()}"

    def url_for(self, name):
        if name == "report_account_detail":
            return reverse(name, args=[bank_code(self)])
        return reverse(name)

    def ledger_counts(self):
        from core.models import PostingRecord
        return (JournalEntry.objects.count(), PostingRecord.objects.count())

    def test_every_report_page_requires_login(self):
        for name in self.REPORT_PAGES + ("report_account_detail",):
            response = self.client.get(self.url_for(name))
            self.assertEqual(response.status_code, 302, name)
            self.assertIn("login", response["Location"], name)

    def test_each_page_shows_its_totals_scope_and_coverage(self):
        self.client.force_login(self.owner)
        expected = {
            "report_trial_balance": ("$1050.00", "Complete", "Opening balanced"),
            "report_profit_and_loss": ("$320.00", "$250.00", "Complete"),
            "report_financial_position": ("Balanced", "$1250.00", "$1050.00"),
            "report_cash_movement": ("transfer between tracked business accounts",
                                     "business card settlement", "Reconciles"),
        }
        for name, markers in expected.items():
            response = self.client.get(self.url_for(name) + self.scope)
            self.assertEqual(response.status_code, 200, name)
            content = response.content.decode()
            for marker in markers:
                self.assertIn(marker, content, f"{name}: {marker}")
            self.assertIn("2026-04-01 through 2026-05-31 inclusive", content, name)
    def test_the_index_links_each_report_and_each_active_account(self):
        self.client.force_login(self.owner)
        response = self.client.get(self.url_for("reports") + self.scope)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        for name in self.REPORT_PAGES[1:]:
            self.assertIn(reverse(name), content, name)
        self.assertIn(self.url_for("report_account_detail"), content)

    def test_a_total_drills_to_its_journal_entry_and_its_source_record(self):
        self.client.force_login(self.owner)
        entry_id = JournalEntry.objects.get(
            event_key=f"evt-receipt-{self.payment.pk}").pk
        response = self.client.get(
            self.url_for("report_account_detail") + self.scope)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn(reverse("journal_entry", args=[entry_id]), content)
        self.assertIn(reverse("payment_detail", args=[self.payment.pk]), content)
        self.assertIn("$1050.00", content)
        self.assertIn("$1000.00", content)  # the carried-in reviewed balance

    def test_every_report_page_refuses_a_post(self):
        self.client.force_login(self.owner)
        for name in self.REPORT_PAGES + ("report_account_detail",):
            response = self.client.post(self.url_for(name))
            self.assertEqual(response.status_code, 405, name)

    def test_opening_the_reports_posts_corrects_or_archives_nothing(self):
        self.client.force_login(self.owner)
        before = self.ledger_counts()
        for name in self.REPORT_PAGES + ("report_account_detail",):
            self.client.get(self.url_for(name) + self.scope)
        self.assertEqual(self.ledger_counts(), before)

    def test_an_account_that_does_not_exist_is_a_404_not_an_empty_guess(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("report_account_detail", args=["9999"])
                                   + self.scope)
        self.assertEqual(response.status_code, 404)

    def test_an_unparseable_filter_is_reported_and_the_default_scope_is_shown(self):
        self.client.force_login(self.owner)
        response = self.client.get(self.url_for("report_trial_balance")
                                   + "?start=not-a-date&end=2026-05-31")
        self.assertEqual(response.status_code, 200)
        messages = [message.message for message in response.context["messages"]]
        self.assertTrue(any("not a YYYY-MM-DD date" in message for message in messages),
                        messages)
        # DEC-REPORT-SCOPE-001 also applies to the clearly labelled fallback.
        default = self.client.get(self.url_for("report_trial_balance"))
        self.assertEqual(response.context["report"]["request"]["economic_window"],
                         default.context["report"]["request"]["economic_window"])

    def test_an_as_of_page_states_its_single_balance_date(self):
        self.client.force_login(self.owner)
        response = self.client.get(self.url_for("report_financial_position")
                                   + f"?as_of={APRIL_END.isoformat()}")
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("as of 2026-04-30", content)
        self.assertIn("$450.00", content)

    def test_a_partial_scope_is_labeled_on_the_page_without_changing_a_total(self):
        self.client.force_login(self.owner)
        response = self.client.get(self.url_for("report_trial_balance")
                                   + f"?start={APRIL_START.isoformat()}"
                                   + f"&end={JUNE_END.isoformat()}")
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("Partial", content)
        self.assertIn(self.bank.name, content)
        self.assertIn("$1050.00", content)


# ---------------------------------------------------------------------------
# Reviewed earlier activity and its balance-only bridge.
# ---------------------------------------------------------------------------


class OpeningBridgeBoundaryTests(LedgerBookTestBase):
    """A reviewed pre-anchor backfill is the other half of an opening balance:
    the event posts at its own economic date and a linked balance-only bridge
    keeps the verified anchor position unchanged (M0_ACCOUNTING_CONTRACT)."""

    HISTORICAL_DATE = datetime.date(2026, 2, 15)
    HISTORICAL_CENTS = 30000

    def setUp(self):
        super().setUp()
        self.historical = self.receipt(self.bank, self.HISTORICAL_CENTS,
                                       received_on=self.HISTORICAL_DATE, post=False)
        self.backfill(self.bank, self.historical)

    def test_the_backfilled_event_and_its_bridge_land_in_the_opening_band(self):
        trial = self.trial()
        bank = self.row(trial, bank_code(self))
        # The verified 2026-03-31 anchor position is unchanged by the bridge.
        self.assertEqual(bank["opening_balance_cents"], OPENING_BANK)
        event = JournalEntry.objects.get(event_key=f"evt-receipt-{self.historical.pk}")
        self.assertEqual(event.economic_date, self.HISTORICAL_DATE)
        self.assertIn(event.pk, bank["opening_entry_ids"])
        self.assertNotIn(event.pk, trial["balance_only_entry_ids"])
        bridges = [pk for pk in trial["balance_only_entry_ids"]
                   if JournalEntry.objects.get(pk=pk).entry_type == "bridge"]
        self.assertEqual(len(bridges), 1)
        self.assertIn(bridges[0], bank["opening_entry_ids"])
        # Both are named, and neither is period movement.
        self.assertNotIn(bridges[0], bank["period_entry_ids"])
        self.assertNotIn(event.pk, bank["period_entry_ids"])
        self.assertIn(JournalEntry.objects.get(
            event_key="evt-synthetic-settlement-1").pk, bank["period_entry_ids"])

    def test_earlier_revenue_is_an_opening_position_not_this_periods_result(self):
        trial = self.trial()
        self.assertEqual(self.row(trial, "4000")["opening_balance_cents"],
                         self.HISTORICAL_CENTS)
        # Only the April receipt is period movement; the February backfill is
        # carried in as an opening position.
        self.assertEqual(self.row(trial, "4000")["period_movement_cents"], -APRIL_RECEIPTS)
        self.assertEqual(self.row(trial, "4000")["movement_balance_cents"], APRIL_RECEIPTS)
        self.assertEqual(self.row(trial, "4000")["ending_balance_cents"],
                         self.HISTORICAL_CENTS + APRIL_RECEIPTS)
        pnl = self.pnl()
        self.assertEqual(pnl["income_total_cents"], APRIL_RECEIPTS)
        self.assertEqual(pnl["expense_total_cents"], APRIL_MAY_NET_EXPENSE)
        # The bridge moved Opening Equity, and the statement still balances.
        self.assertEqual(self.row(trial, "3000")["opening_balance_cents"],
                         OPENING_BANK - OPENING_CARD - self.HISTORICAL_CENTS)
        position = self.position()
        self.assertTrue(position["balanced"])
        self.assertEqual(position["assets_total_cents"], 125000)
        # Cumulative current earnings reach back to the reviewed earlier event:
        # $550 of income less $320 of expense, not just this window's $250.
        self.assertEqual(position["current_earnings_cents"],
                         (self.HISTORICAL_CENTS + APRIL_RECEIPTS) - APRIL_MAY_NET_EXPENSE)
        self.assertEqual(position["equity_total_cents"], 105000)
        self.assertEqual(self.bucket(self.cash(), BUCKET_OPENING)["movement_cents"], 0)

    def test_the_backfill_does_not_move_a_period_total_or_a_coverage_label(self):
        before = self.pnl(self.april())
        self.assertEqual(before["income_total_cents"], APRIL_RECEIPTS)
        self.assertEqual(before["expense_total_cents"], APRIL_NET_EXPENSE)
        self.assertEqual(self.trial()["coverage"]["status"], COVERAGE_COMPLETE)


# ---------------------------------------------------------------------------
# Mixed cash lines: one receipt, two contracted movement kinds, and its chain.
# ---------------------------------------------------------------------------


class MixedReceiptClientCreditTests(LedgerBookTestBase):
    """A $120 receipt the owner reviewed as $100 service revenue and $20
    unapplied client credit, then re-reviewed as $90/$30 through the accepted
    M4-004 linked reversal and replacement. Each cash-movement bucket must carry
    the exact reviewed cents, the linked reversal must take those same cents back
    out of the same buckets, and every tracked account must still reconcile from
    its classified movements (M0_ACCOUNTING_CONTRACT §Cash movement)."""

    def setUp(self):
        super().setUp()
        self.mixed_payment = self.receipt(self.bank, MIXED_TOTAL,
                                          received_on=MIXED_RECEIPT_DATE, post=False)
        self.mixed_posting = lm.post_receipt(
            payment=self.mixed_payment, service_cents=MIXED_SERVICE,
            credit_cents=MIXED_CREDIT, actor="synthetic owner",
            reason="Owner reviewed $100 service revenue and $20 client credit.")
        self.mixed_entry_id = self.mixed_posting.entry_id

    def resplit_the_receipt(self):
        """Reverse the whole $120 receipt and post the re-reviewed $90/$30 split
        against the same source receipt (correction path 1)."""
        result = corr.reverse_and_replace(
            f"evt-receipt-{self.mixed_payment.pk}", target_revision=1,
            replacement_lines=[
                {"account_id": LedgerAccount.objects.get(code=bank_code(self)).pk,
                 "direction": JOURNAL_DIRECTION_DEBIT, "amount_cents": MIXED_TOTAL},
                {"account_id": LedgerAccount.objects.get(code="4000").pk,
                 "direction": JOURNAL_DIRECTION_CREDIT, "amount_cents": RESPLIT_SERVICE},
                {"account_id": LedgerAccount.objects.get(code="2100").pk,
                 "direction": JOURNAL_DIRECTION_CREDIT, "amount_cents": RESPLIT_CREDIT},
            ],
            actor="synthetic owner",
            reason="Owner re-reviewed the same receipt as $90 service / $30 credit.",
            economic_date=MIXED_RESPLIT_DATE,
            source_refs=[{"kind": "m3_receipt", "ref": str(self.mixed_payment.pk)}])
        # The correction reopens the bank's reconciled May period; reconfirming
        # it is the accepted M6-005 recheck the walkthrough uses.
        self.reconfirm_period(self.bank, MAY_START, MAY_END, close=OPENING_BANK)
        return result

    def test_one_cash_line_is_split_across_two_buckets_in_exact_cents(self):
        report = self.cash()
        bank = self.row(report, bank_code(self))
        receipts = self.account_bucket(report, bank_code(self), BUCKET_OPERATING_RECEIPT)
        credits = self.account_bucket(report, bank_code(self), BUCKET_CLIENT_CREDIT)
        self.assertEqual(receipts["movement_cents"], APRIL_RECEIPTS + MIXED_SERVICE)
        self.assertEqual(credits["movement_cents"], MIXED_CREDIT)
        self.assertEqual(self.bucket(report, BUCKET_CLIENT_CREDIT)["movement_cents"],
                         MIXED_CREDIT)
        # One entry may legitimately appear in both buckets, once in each.
        self.assertIn(self.mixed_entry_id, receipts["entry_ids"])
        self.assertIn(self.mixed_entry_id, credits["entry_ids"])
        self.assertEqual(report["unclassified_entry_ids"], [])
        # The cash line is still counted once: the buckets sum to the movement.
        self.assertEqual(sum(row["movement_cents"] for row in bank["buckets"]),
                         bank["movement_cents"])
        self.assertTrue(bank["reconciles"], bank["code"])
        self.assertEqual(bank["beginning_balance_cents"], OPENING_BANK)
        self.assertEqual(bank["ending_balance_cents"], 105000 + MIXED_TOTAL)
        self.assertEqual(report["total_ending_cents"], 125000 + MIXED_TOTAL)

    def test_the_revenue_and_client_credit_halves_land_in_their_own_accounts(self):
        trial = self.trial()
        credits = self.row(trial, "2100")
        self.assertEqual(credits["opening_balance_cents"], 0)
        self.assertEqual(credits["period_debit_cents"], 0)
        self.assertEqual(credits["period_credit_cents"], MIXED_CREDIT)
        # A credit-normal liability shows its ending balance as a positive credit.
        self.assertEqual(credits["ending_balance_cents"], MIXED_CREDIT)
        revenue = self.row(trial, "4000")
        self.assertEqual(revenue["period_credit_cents"], APRIL_RECEIPTS + MIXED_SERVICE)
        self.assertEqual(revenue["movement_balance_cents"], APRIL_RECEIPTS + MIXED_SERVICE)
        pnl = self.pnl()
        self.assertEqual(pnl["income_total_cents"], APRIL_RECEIPTS + MIXED_SERVICE)
        # An unapplied client credit is a liability, not revenue already earned.
        self.assertNotIn("2100", {row["code"] for row in pnl["income"]})
        excluded = {row["code"]: row for row in pnl["excluded"]}
        self.assertIn("liability", excluded["2100"]["reason"])
        self.assertEqual(excluded["2100"]["period_credit_cents"], MIXED_CREDIT)
        position = self.position()
        self.assertTrue(position["balanced"])
        self.assertEqual(position["assets_total_cents"], 125000 + MIXED_TOTAL)
        self.assertEqual(position["liabilities_total_cents"], OPENING_CARD + MIXED_CREDIT)
        detail = self.detail("2100")
        self.assertEqual(detail["beginning_balance_cents"], 0)
        self.assertEqual([line["amount_cents"] for line in detail["lines"]], [MIXED_CREDIT])
        self.assertEqual(detail["lines"][0]["running_balance_cents"], MIXED_CREDIT)
        self.assertEqual([link["kind"] for link in detail["lines"][0]["source_links"]],
                         ["m3_receipt"])
        self.assertEqual(detail["lines"][0]["source_links"][0]["ref"],
                         str(self.mixed_payment.pk))

    def test_the_linked_reversal_returns_the_same_cents_to_the_same_buckets(self):
        before = self.row(self.cash(), bank_code(self))
        result = self.resplit_the_receipt()
        self.assertTrue(result.created)
        report = self.cash()
        bank = self.row(report, bank_code(self))
        # A re-split moves the money once: the account's cash total is unchanged.
        self.assertEqual(bank["movement_cents"], before["movement_cents"])
        self.assertEqual(bank["ending_balance_cents"], before["ending_balance_cents"])
        self.assertTrue(bank["reconciles"], bank["code"])
        self.assertEqual(self.account_bucket(report, bank_code(self),
                                             BUCKET_OPERATING_RECEIPT)["movement_cents"],
                         APRIL_RECEIPTS + MIXED_SERVICE - MIXED_SERVICE + RESPLIT_SERVICE)
        self.assertEqual(self.account_bucket(report, bank_code(self),
                                             BUCKET_CLIENT_CREDIT)["movement_cents"],
                         MIXED_CREDIT - MIXED_CREDIT + RESPLIT_CREDIT)
        self.assertEqual(self.bucket(report, BUCKET_CLIENT_CREDIT)["movement_cents"],
                         RESPLIT_CREDIT)
        self.assertEqual(sum(row["movement_cents"] for row in bank["buckets"]),
                         bank["movement_cents"])
        self.assertEqual(report["unclassified_entry_ids"], [])
        # Original, reversal and replacement are each named in both buckets.
        self.assertEqual(len(self.account_bucket(report, bank_code(self),
                                                 BUCKET_CLIENT_CREDIT)["entry_ids"]), 3)
        trial = self.trial()
        self.assertIn(result.reversal_entry_id, trial["reversal_entry_ids"])
        self.assertIn(result.replacement_entry_id, trial["correction_entry_ids"])
        for band in ("opening_totals", "period_totals", "ending_totals"):
            self.assertTrue(trial[band]["balanced"], band)
        credits = self.row(trial, "2100")
        self.assertEqual(credits["period_debit_cents"], MIXED_CREDIT)
        self.assertEqual(credits["period_credit_cents"], MIXED_CREDIT + RESPLIT_CREDIT)
        self.assertEqual(credits["ending_balance_cents"], RESPLIT_CREDIT)
        self.assertEqual(self.pnl()["income_total_cents"], APRIL_RECEIPTS + RESPLIT_SERVICE)
        # The reopened period was reconfirmed, so the window reads Complete again
        # while the whole chain stays counted.
        self.assertEqual(report["coverage"]["status"], COVERAGE_COMPLETE)

    def test_the_reversed_receipt_shows_its_whole_chain_in_the_account_ledger(self):
        self.resplit_the_receipt()
        detail = self.detail("2100")
        original = next(line for line in detail["lines"] if line["entry_type"] == "normal")
        reversal = next(line for line in detail["lines"]
                        if line["entry_type"] == "reversal")
        replacement = next(line for line in detail["lines"]
                           if line["entry_type"] == "correction")
        self.assertEqual(original["amount_cents"], MIXED_CREDIT)
        self.assertEqual(reversal["amount_cents"], MIXED_CREDIT)
        self.assertEqual(replacement["amount_cents"], RESPLIT_CREDIT)
        self.assertEqual(reversal["reverses_id"], original["entry_id"])
        self.assertIn(reversal["entry_id"], original["reversed_by_ids"])
        self.assertEqual(replacement["replaces_id"], original["entry_id"])
        self.assertIn(replacement["entry_id"], original["replaced_by_ids"])
        # Both linked entries carry the reviewed effective date, and the running
        # balance walks $20 in, $20 back out, $30 in again.
        self.assertEqual(reversal["economic_date"], MIXED_RESPLIT_DATE)
        self.assertEqual(replacement["economic_date"], MIXED_RESPLIT_DATE)
        self.assertEqual([line["running_balance_cents"] for line in detail["lines"]],
                         [MIXED_CREDIT, 0, RESPLIT_CREDIT])
        self.assertEqual(detail["ending_balance_cents"], RESPLIT_CREDIT)
        self.assertEqual(detail["movement_net_cents"], -RESPLIT_CREDIT)


# ---------------------------------------------------------------------------
# Cumulative coverage: the span the carried-in balances are built from.
# ---------------------------------------------------------------------------


class CumulativeCoverageHistoryTests(LedgerBookTestBase):
    """Reviewed earlier activity underneath a carried-in balance: a February
    receipt backfilled through the accepted historical-batch seam before the
    verified 2026-03-31 opening checkpoint, and an even earlier business expense
    the owner funded with the personal card. The window label and the cumulative
    label answer different questions and are never merged (M0_REPORTS)."""

    EARLY_FUNDED_DATE = datetime.date(2026, 2, 10)
    EARLY_TOTAL = 6000
    EARLY_PERSONAL_CENTS = 2000
    HISTORICAL_DATE = datetime.date(2026, 2, 15)
    HISTORICAL_CENTS = 30000

    def setUp(self):
        super().setUp()
        self.early_charge = self.charge(
            self.personal_card, self.EARLY_TOTAL, on=self.EARLY_FUNDED_DATE,
            personal_cents=self.EARLY_PERSONAL_CENTS)
        self.historical = self.receipt(self.bank, self.HISTORICAL_CENTS,
                                       received_on=self.HISTORICAL_DATE, post=False)
        self.backfill(self.bank, self.historical)

    def test_the_cumulative_scope_reaches_the_earliest_posted_business_event(self):
        report = self.trial()
        cumulative = report["cumulative_coverage"]
        self.assertTrue(cumulative["applies"])
        self.assertEqual(cumulative["scope"]["kind"], COVERAGE_SCOPE_CUMULATIVE)
        # The personally funded February expense, not the February receipt, is
        # the earliest posted business event, so the span starts there.
        self.assertEqual(cumulative["scope"]["start"], self.EARLY_FUNDED_DATE.isoformat())
        self.assertEqual(cumulative["scope"]["end"], MAY_END.isoformat())
        self.assertFalse(cumulative["scope"]["spans_selected_window"])
        self.assertEqual(report["coverage_scopes"]["window"]["start"],
                         APRIL_START.isoformat())
        self.assertEqual(report["coverage_scopes"]["cumulative"], cumulative["scope"])
        # Every report whose carried-in figures read that span shows the same one.
        for other in (self.cash(), self.position(), self.detail(bank_code(self))):
            self.assertEqual(other["cumulative_coverage"]["scope"], cumulative["scope"])

    def test_a_complete_window_label_never_makes_the_carried_in_history_a_claim(self):
        report = self.trial()
        self.assertEqual(report["coverage"]["status"], COVERAGE_COMPLETE)
        cumulative = report["cumulative_coverage"]
        self.assertEqual(cumulative["status"], COVERAGE_PARTIAL)
        self.assertEqual(cumulative["status_label"], "Partial")
        self.assertTrue(cumulative["claims"]["judged"])
        self.assertIn("opening checkpoint",
                      cumulative["claims"]["checkpoint_is_not_history"])
        self.assertIn("never proves the earlier history",
                      cumulative["claims"]["checkpoint_is_not_history"])
        self.assertIn("never merged",
                      cumulative["claims"]["window_label_is_not_cumulative"])
        # The two labels never move money: the window facts are unchanged by a
        # backfill or an earlier personally funded expense outside it.
        pnl = self.pnl()
        self.assertEqual(pnl["income_total_cents"], APRIL_RECEIPTS)
        self.assertEqual(pnl["expense_total_cents"], APRIL_MAY_NET_EXPENSE)
        cash = self.cash()
        bank = self.row(cash, bank_code(self))
        self.assertEqual(bank["beginning_balance_cents"], OPENING_BANK)
        self.assertEqual(bank["movement_cents"], 5000)
        self.assertTrue(bank["reconciles"], bank["code"])
        self.assertEqual(self.bucket(cash, BUCKET_OPENING)["movement_cents"], 0)

    def test_the_uncovered_earlier_dates_are_named_with_account_and_activity(self):
        cumulative = self.trial()["cumulative_coverage"]
        reasons = cumulative["reasons"]
        self.assertTrue(reasons)
        # The accepted read model's own vocabulary, never a second opinion here.
        for name in (self.bank.name, self.card.name, self.personal_card.name):
            reason = next(row for row in reasons if row["account_name"] == name)
            self.assertEqual(reason["kind"], GAP_BEFORE_CHECKPOINT, reason["detail"])
            self.assertEqual(reason["start"], self.EARLY_FUNDED_DATE.isoformat())
            # The anchor day itself stays in the gap: a checkpoint is a balance
            # anchor and establishes no covered date (DEC-M6-ANCHOR-001).
            self.assertEqual(reason["end"], ANCHOR.isoformat())
        names = {row["account_name"] for row in reasons}
        self.assertIn(self.personal_card.name, names)
        self.assertNotIn(self.personal_bank.name, names)
        bank_reason = next(row for row in reasons if row["account_name"] == self.bank.name)
        activity = {item["date"]: item
                    for item in bank_reason["activity_on_uncovered_dates"]}
        self.assertIn(self.HISTORICAL_DATE.isoformat(), activity)
        self.assertEqual(activity[self.HISTORICAL_DATE.isoformat()]["event_key"],
                         f"evt-receipt-{self.historical.pk}")
        # The balance-only bridge that keeps the verified anchor stands on the
        # anchor date inside the same uncovered span.
        self.assertIn(ANCHOR.isoformat(), activity)
        personal_reason = next(row for row in reasons
                               if row["account_name"] == self.personal_card.name)
        self.assertIn("expense_funding", personal_reason["business_activity_kinds"])
        self.assertEqual([(item["date"], item["kind"])
                          for item in personal_reason["activity_on_uncovered_dates"]],
                         [(self.EARLY_FUNDED_DATE.isoformat(), "expense_funding")])

    def test_the_reviewed_earlier_activity_is_an_opening_position_and_cumulative_earnings(self):
        trial = self.trial()
        business_part = self.EARLY_TOTAL - self.EARLY_PERSONAL_CENTS
        self.assertEqual(self.row(trial, "4000")["opening_balance_cents"],
                         self.HISTORICAL_CENTS)
        self.assertEqual(self.row(trial, "5000")["opening_balance_cents"], business_part)
        self.assertEqual(self.row(trial, "3100")["opening_balance_cents"], business_part)
        self.assertEqual(self.row(trial, bank_code(self))["opening_balance_cents"],
                         OPENING_BANK)
        for band in ("opening_totals", "period_totals", "ending_totals"):
            self.assertTrue(trial[band]["balanced"], band)
        position = self.position()
        self.assertTrue(position["balanced"])
        self.assertEqual(position["assets_total_cents"], 125000)
        # Cumulative earnings reach back through the reviewed earlier events:
        # ($300 + $250) of income less ($40 + $320) of expense.
        self.assertEqual(position["current_earnings_cents"],
                         (self.HISTORICAL_CENTS + APRIL_RECEIPTS)
                         - (business_part + APRIL_MAY_NET_EXPENSE))
        self.assertEqual(position["cumulative_coverage"]["status"], COVERAGE_PARTIAL)
        self.assertIn("cumulative",
                      position["claims"]["a_position_is_only_as_covered_as_its_history"])


# ---------------------------------------------------------------------------
# Report links carry the page's own selected scope.
# ---------------------------------------------------------------------------


class ReportLinkScopeTests(LedgerBookTestBase):
    """A drilled-to report must read the window its total came from: every
    report navigation and account drilldown link on these pages carries the
    page's own ``start``/``end`` or ``as_of``, instead of silently re-defaulting
    to the whole-book span (M0_REPORTS drilldown rule)."""

    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(
            "synthetic-link-owner", password="synthetic-report-password")
        self.client.force_login(self.owner)

    @staticmethod
    def rendered(query: str) -> str:
        """The report query as it appears inside a rendered HTML attribute."""
        return query.replace("&", "&amp;")

    def test_a_narrow_window_travels_with_every_report_and_drilldown_link(self):
        query = f"start={APRIL_START.isoformat()}&end={APRIL_END.isoformat()}"
        response = self.client.get(reverse("report_trial_balance") + f"?{query}")
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        rendered = self.rendered(query)
        self.assertIn(reverse("report_account_detail", args=[bank_code(self)])
                      + f"?{rendered}", content)
        for name in ("reports", "report_profit_and_loss", "report_financial_position",
                     "report_cash_movement"):
            self.assertIn(reverse(name) + f"?{rendered}", content, name)
        # The narrow scope really is the one the page read.
        self.assertIn("2026-04-01 through 2026-04-30 inclusive", content)

    def test_following_an_account_drilldown_keeps_the_selected_window(self):
        narrow = f"start={APRIL_START.isoformat()}&end={APRIL_END.isoformat()}"
        detail = self.client.get(reverse("report_account_detail",
                                         args=[bank_code(self)]) + f"?{narrow}")
        self.assertEqual(detail.status_code, 200)
        report = detail.context["report"]
        self.assertEqual(report["request"]["economic_window"],
                         {"start": "2026-04-01", "end": "2026-04-30", "days": 30})
        # April alone: the reviewed opening carried in and April's own ending
        # balance, not the default scope's May balance.
        self.assertEqual(report["beginning_balance_cents"], OPENING_BANK)
        self.assertEqual(report["ending_balance_cents"], 125000)
        # The page the total came from is one link away, with the same scope.
        content = detail.content.decode()
        rendered = self.rendered(narrow)
        self.assertIn(reverse("report_trial_balance") + f"?{rendered}", content)
        self.assertIn(reverse("reports") + f"?{rendered}", content)

    def test_an_as_of_link_carries_the_single_balance_date(self):
        query = f"as_of={APRIL_END.isoformat()}"
        position = self.client.get(reverse("report_financial_position") + f"?{query}")
        self.assertEqual(position.status_code, 200)
        content = position.content.decode()
        self.assertIn("as of 2026-04-30", content)
        # Only the accounts with a cumulative position on that date are listed,
        # and each of those links keeps the single balance date.
        for code in (bank_code(self), card_code(self), "3000"):
            self.assertIn(reverse("report_account_detail", args=[code]) + f"?{query}",
                          content, code)
        self.assertNotIn(reverse("report_account_detail", args=[reserve_code(self)]),
                         content)
        detail = self.client.get(reverse("report_account_detail",
                                         args=[bank_code(self)]) + f"?{query}")
        report = detail.context["report"]
        self.assertEqual(report["request"]["mode"], "as_of")
        self.assertEqual(report["request"]["economic_window"]["end"], "2026-04-30")
        self.assertEqual(report["beginning_balance_cents"], 125000)
        self.assertEqual(report["ending_balance_cents"], 125000)
        self.assertIn(f"?{query}", detail.content.decode())

    def test_the_index_and_its_account_list_keep_the_selected_scope(self):
        query = f"start={MAY_START.isoformat()}&end={MAY_END.isoformat()}"
        response = self.client.get(reverse("reports") + f"?{query}")
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        rendered = self.rendered(query)
        for name in ("report_trial_balance", "report_profit_and_loss",
                     "report_financial_position", "report_cash_movement"):
            self.assertIn(reverse(name) + f"?{rendered}", content, name)
        self.assertIn(reverse("report_account_detail", args=[bank_code(self)])
                      + f"?{rendered}", content)

    def test_a_rejected_filter_falls_back_to_the_default_scope_in_the_links_too(self):
        response = self.client.get(reverse("report_trial_balance")
                                   + "?start=not-a-date&end=2026-05-31")
        self.assertEqual(response.status_code, 200)
        window = response.context["report"]["request"]["economic_window"]
        rendered = self.rendered(f"start={window['start']}&end={window['end']}")
        content = response.content.decode()
        self.assertIn(reverse("report_account_detail", args=[bank_code(self)])
                      + f"?{rendered}", content)
        self.assertNotIn("?start=not-a-date", content)


# ---------------------------------------------------------------------------
# An opening-only window: a real balance, and no claim about the history.
# ---------------------------------------------------------------------------


class OpeningOnlyBalanceCumulativeTests(LedgerBookTestBase):
    """A window holding nothing but a reviewed opening position carried in. The
    report must show the balance the checkpoint established, and must claim
    neither “no balance” nor verified history behind that balance."""

    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(
            "synthetic-opening-owner", password="synthetic-report-password")

    def test_an_opening_only_window_still_reports_the_reviewed_balance(self):
        report = self.trial(self.as_of(APRIL_START))
        bank = self.row(report, bank_code(self))
        self.assertEqual(bank["opening_balance_cents"], OPENING_BANK)
        self.assertEqual(bank["period_movement_cents"], 0)
        self.assertEqual(bank["ending_balance_cents"], OPENING_BANK)
        # The figure is named to the balance-only checkpoint that produced it.
        self.assertEqual(bank["opening_entry_ids"], bank["balance_only_entry_ids"])
        self.assertEqual(bank["period_entry_ids"], [])
        self.assertTrue(report["opening_totals"]["balanced"])
        self.assertEqual(report["period_totals"]["debit_cents"], 0)
        cash = self.cash(self.as_of(APRIL_START))
        row = self.row(cash, bank_code(self))
        self.assertEqual(row["beginning_balance_cents"], OPENING_BANK)
        self.assertEqual(row["movement_cents"], 0)
        self.assertEqual(row["ending_balance_cents"], OPENING_BANK)
        self.assertTrue(row["reconciles"], row["code"])
        self.assertEqual(row["buckets"], [])
        self.assertEqual(cash["total_beginning_cents"], OPENING_BANK)
        position = self.position(self.as_of(APRIL_START))
        self.assertEqual(position["as_of"], APRIL_START)
        self.assertEqual({item["code"] for item in position["assets"]}, {bank_code(self)})
        self.assertEqual(position["assets_total_cents"], OPENING_BANK)
        self.assertEqual(position["liabilities_total_cents"], OPENING_CARD)
        self.assertEqual(position["current_earnings_cents"], 0)
        self.assertTrue(position["balanced"])

    def test_the_cumulative_scope_says_history_is_unestablished_not_that_no_balance_exists(self):
        report = self.trial(self.as_of(APRIL_START))
        cumulative = report["cumulative_coverage"]
        self.assertFalse(cumulative["applies"])
        self.assertIsNone(cumulative["status"])
        self.assertEqual(cumulative["status_label"], "No cumulative history")
        self.assertEqual(cumulative["reasons"], [])
        self.assertIsNone(report["coverage_scopes"]["cumulative"])
        note = cumulative["note"]
        self.assertIn("No business event has been posted", note)
        self.assertIn("Opening positions may still carry balances", note)
        self.assertIn("has not been established", note)
        self.assertNotIn("no balance", note.lower())
        self.assertFalse(cumulative["claims"]["judged"])
        self.assertIn("opening checkpoint",
                      cumulative["claims"]["checkpoint_is_not_history"])
        self.assertIn("never proves the earlier history",
                      cumulative["claims"]["checkpoint_is_not_history"])
        # A Complete window label over this single date is not turned into a
        # full-history claim, and the same honest label travels to the other
        # reports whose balances are carried in.
        self.assertEqual(report["coverage"]["status"], COVERAGE_COMPLETE)
        for other in (self.cash(self.as_of(APRIL_START)),
                      self.position(self.as_of(APRIL_START))):
            self.assertEqual(other["cumulative_coverage"]["status_label"],
                             "No cumulative history")
            self.assertFalse(other["cumulative_coverage"]["claims"]["judged"])

    def test_the_page_shows_the_balance_beside_the_honest_cumulative_label(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("report_trial_balance")
                                   + f"?as_of={APRIL_START.isoformat()}")
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("as of 2026-04-01", content)
        self.assertIn("No cumulative history", content)
        self.assertIn("Opening positions may still carry balances", content)
        # The reviewed $1000.00 opening balance is on the page, and every link
        # keeps this single balance date.
        self.assertIn("$1000.00", content)
        self.assertIn(f"as_of={APRIL_START.isoformat()}", content)
        self.assertIn(reverse("report_account_detail", args=[bank_code(self)])
                      + f"?as_of={APRIL_START.isoformat()}", content)
