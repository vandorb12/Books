"""M7-001: the shared report request and the report coverage reader, tested
through the accepted M6 services.

Controlling contracts: ``M7_001_TICKET.md`` (acceptance examples), the
accepted M7-001 coverage rule in ``M7_ROADMAP.md`` §Resolve before the
affected slice starts, ``M0_REPORTS.md`` common controls, and the identities
proven in ``M6_M7_HANDOFF.md``.

The fixture is the shared synthetic four-account book, built the way the M6
read-model tests build it — protected statement evidence, verified 2026-03-31
opening checkpoints, and April reconciliations confirmed through
``preview_statement_reconciliation`` / ``confirm_statement_reconciliation`` —
plus the roadmap's April activity: a $250 receipt into business checking, a
$250 business-card charge, and a $100 personal-card charge the owner split
$60 business / $40 personal, corrected to $70/$30 effective 2026-05-02.
April net business expense is $310; the April–May window nets $320 after the
correction, exactly the walkthrough numbers.

Covered here:
* the shared request: inclusive range or single as-of date, one timezone,
  cash basis, generation time, optional knowledge timestamp, account scope
  split into business / personal funding / personal excluded, and every
  malformed request refused rather than guessed;
* the shared financial selection: journal lines by inclusive economic window
  (the $60 personally funded expense is in the totals; personal-only activity
  is absent by construction; a narrowed account scope never changes money);
* the coverage rule: a gap on a business account or a personal funding
  account marks the report Partial naming account/dates/reason; a personal
  account with no known business activity never triggers; the anchor day is
  not a gap; a missing month, a stale predecessor, unresolved register rows,
  unreviewed captures and legacy invoices are contracted Partial reasons;
* separation: a Partial label never changes a selected amount, and
  reconfirming the personal card April clears its reason without touching
  the $320 total;
* knowledge as of: status-at-a-recorded-timestamp reconstructed only from
  saved review revisions and PeriodImpact rows — an undated flip is reported
  unknown, never inferred.

Boundary: no report suite, no remembered views, no saved signoffs, no file
reverification (M7-004), no institution-compatibility claim
(M6_PRIVATE_PROFILE_CHECK.md pending).
"""

from __future__ import annotations

import datetime
import uuid
from zoneinfo import ZoneInfo

from django.conf import settings
from django.test import TestCase
from django.utils import timezone

from core import ledger_cutover
from core.expenses import capture_expense
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    CLIENT_PAYMENT_RECEIVED,
    CURRENCY_USD,
    JOURNAL_DIRECTION_DEBIT,
    OWNERSHIP_PERSONAL,
    FinancialAccount,
    LegacyInvoice,
    StatementReconciliation,
)
from core.report_coverage import (
    COVERAGE_COMPLETE,
    COVERAGE_PARTIAL,
    KNOWLEDGE_UNKNOWN,
    REASON_LEGACY_OUTSIDE_STATEMENT_COVERAGE,
    REASON_UNREVIEWED_EXPENSE_CAPTURES,
    REASON_UNRESOLVED_REGISTER_ROWS,
    ReportCoverageInputError,
    report_coverage,
)
from core.report_scope import (
    REPORT_BASIS_CASH,
    REPORT_MODE_AS_OF,
    REPORT_MODE_RANGE,
    ReportScopeAccountMissing,
    ReportScopeInputError,
    build_report_request,
    select_journal_lines,
)
from core.statement_coverage import (
    CHECKPOINT_VERIFIED,
    GAP_AFTER_COVERAGE,
    GAP_BEFORE_CHECKPOINT,
    GAP_STALE_REVIEW,
)
from core.statement_reconciliation import preview_statement_reconciliation
from core.statement_reconciliation_confirmation import confirm_statement_reconciliation
from core.statement_reconciliation_evidence import (
    capture_statement_evidence,
    evidence_identity,
)

from .tests_m6_statement_match import MatchTestBase

ANCHOR = datetime.date(2026, 3, 31)
JAN_START = datetime.date(2026, 1, 1)
APRIL_START, APRIL_END = datetime.date(2026, 4, 1), datetime.date(2026, 4, 30)
MAY_START, MAY_END = datetime.date(2026, 5, 1), datetime.date(2026, 5, 31)
JUNE_START, JUNE_END = datetime.date(2026, 6, 1), datetime.date(2026, 6, 30)
RECEIPT_DATE = datetime.date(2026, 4, 10)
CARD_CHARGE_DATE = datetime.date(2026, 4, 15)
CHARGE_DATE = datetime.date(2026, 4, 12)
CORRECTION_DATE = datetime.date(2026, 5, 2)

PDF = b"%PDF-1.7 synthetic M7-001 statement\n%%EOF\n"
REVIEWER = "synthetic owner"
REASON = "Owner confirmed a synthetic statement against the protected PDF."


# ---------------------------------------------------------------------------
# Request-shape tests: the shared request refuses anything it would have to
# guess at. These need only tracked accounts, not a reconciled book.
# ---------------------------------------------------------------------------


class ReportRequestShapeTest(TestCase):
    def setUp(self):
        self.bank = FinancialAccount.objects.create(
            name="Business checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership="business", currency=CURRENCY_USD)
        self.personal = FinancialAccount.objects.create(
            name="Personal checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_PERSONAL, currency=CURRENCY_USD)

    def request(self, **kwargs):
        return build_report_request(**kwargs)

    def test_inclusive_range_reports_both_ends_and_the_day_count(self):
        request = self.request(start_date=APRIL_START, end_date=APRIL_END)
        self.assertEqual(request["mode"], REPORT_MODE_RANGE)
        self.assertEqual(request["economic_window"],
                         {"start": "2026-04-01", "end": "2026-04-30", "days": 30})

    def test_as_of_selects_exactly_one_economic_date(self):
        request = self.request(as_of=CHARGE_DATE)
        self.assertEqual(request["mode"], REPORT_MODE_AS_OF)
        self.assertEqual(request["economic_window"],
                         {"start": "2026-04-12", "end": "2026-04-12", "days": 1})

    def test_two_date_shapes_are_refused_not_blended(self):
        with self.assertRaises(ReportScopeInputError):
            self.request(start_date=APRIL_START, end_date=APRIL_END,
                         as_of=CHARGE_DATE)

    def test_half_a_range_is_refused(self):
        with self.assertRaises(ReportScopeInputError):
            self.request(start_date=APRIL_START)

    def test_a_reversed_window_is_refused(self):
        with self.assertRaises(ReportScopeInputError):
            self.request(start_date=APRIL_END, end_date=APRIL_START)

    def test_a_datetime_for_an_economic_date_is_refused(self):
        with self.assertRaises(ReportScopeInputError):
            self.request(start_date=datetime.datetime(2026, 4, 1, 9, 0),
                         end_date=APRIL_END)

    def test_only_the_accepted_cash_basis_is_selected(self):
        request = self.request(start_date=APRIL_START, end_date=APRIL_END)
        self.assertEqual(request["basis"], REPORT_BASIS_CASH)
        with self.assertRaises(ReportScopeInputError):
            self.request(start_date=APRIL_START, end_date=APRIL_END,
                         basis="accrual")

    def test_the_request_names_a_real_timezone_defaulting_to_the_app_zone(self):
        request = self.request(start_date=APRIL_START, end_date=APRIL_END)
        self.assertEqual(request["timezone"], settings.TIME_ZONE)
        named = self.request(start_date=APRIL_START, end_date=APRIL_END,
                             timezone_name="America/New_York")
        self.assertEqual(named["timezone"], "America/New_York")
        with self.assertRaises(ReportScopeInputError):
            self.request(start_date=APRIL_START, end_date=APRIL_END,
                         timezone_name="Mars/Olympus_Mons")

    def test_generation_time_is_a_recorded_instant_in_utc(self):
        naive = datetime.datetime(2026, 5, 2, 9, 0)
        request = self.request(start_date=APRIL_START, end_date=APRIL_END,
                               timezone_name="America/New_York",
                               generation_time=naive)
        expected = naive.replace(
            tzinfo=ZoneInfo("America/New_York")).astimezone(ZoneInfo("UTC"))
        self.assertEqual(
            datetime.datetime.fromisoformat(request["generation_time"]),
            expected)

    def test_knowledge_as_of_may_not_be_later_than_generation(self):
        with self.assertRaises(ReportScopeInputError):
            self.request(start_date=APRIL_START, end_date=APRIL_END,
                         generation_time=datetime.datetime(2026, 5, 2, 9, 0),
                         knowledge_as_of=datetime.datetime(2026, 5, 3, 9, 0))

    def test_knowledge_as_of_a_date_means_the_end_of_that_day_in_the_zone(self):
        request = self.request(start_date=APRIL_START, end_date=APRIL_END,
                               timezone_name="America/New_York",
                               knowledge_as_of=datetime.date(2026, 5, 1))
        known = datetime.datetime.fromisoformat(request["knowledge_as_of"])
        local = known.astimezone(ZoneInfo("America/New_York"))
        self.assertEqual(local.date(), datetime.date(2026, 5, 1))
        self.assertEqual(local.hour, 23)

    def test_the_scope_names_real_tracked_accounts_only(self):
        with self.assertRaises(ReportScopeAccountMissing):
            self.request(start_date=APRIL_START, end_date=APRIL_END,
                         account_ids=[self.bank.pk, 999999])
        with self.assertRaises(ReportScopeInputError):
            self.request(start_date=APRIL_START, end_date=APRIL_END,
                         account_ids=[self.bank.pk, self.bank.pk])
        with self.assertRaises(ReportScopeInputError):
            self.request(start_date=APRIL_START, end_date=APRIL_END,
                         account_ids=self.bank.pk)

    def test_scope_splits_business_from_personal_without_activity(self):
        request = self.request(start_date=APRIL_START, end_date=APRIL_END)
        scope = request["accounts"]
        self.assertEqual([row["id"] for row in scope["business"]],
                         [self.bank.pk])
        self.assertEqual(scope["personal_funding"], [])
        self.assertEqual([row["id"] for row in scope["personal_excluded"]],
                         [self.personal.pk])

    def test_a_hand_assembled_dict_is_not_a_report_request(self):
        with self.assertRaises(ReportScopeInputError):
            select_journal_lines({"economic_window": {"start": "2026-04-01",
                                                      "end": "2026-04-30"}})
        with self.assertRaises(ReportCoverageInputError):
            report_coverage({"economic_window": {"start": "2026-04-01",
                                                 "end": "2026-04-30"}})


# ---------------------------------------------------------------------------
# The shared four-account book (M7_ROADMAP acceptance fixture), service-built.
# ---------------------------------------------------------------------------


class ReportBookTestBase(MatchTestBase):
    """Four registers, verified 2026-03-31 anchors, April activity posted
    first, then April reconciled at zero statement movement (the synthetic
    statement closes equal the openings; the journal facts are economic
    events whose statement rows the owner has not imported)."""

    def setUp(self):
        super().setUp()
        self.personal_bank = FinancialAccount.objects.create(
            name="Personal checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_PERSONAL, currency=CURRENCY_USD)
        self.openings = {self.bank: 100000, self.card: 20000,
                         self.personal_bank: 50000, self.personal_card: 10000}
        for account, cents in self.openings.items():
            ledger_cutover.record_opening_position(
                account=account, closing_balance_cents=cents,
                economic_date=ANCHOR,
                source_ref={"kind": "statement",
                            "ref": f"synthetic-m7-anchor-{account.pk}"},
                reviewer=REVIEWER)
            self.pdfs[account.pk] = capture_statement_evidence(
                account.pk, PDF, f"synthetic-m7-{account.pk}.pdf",
                "synthetic-owner")
        self.post_activity()
        self.periods = {
            account.pk: self.confirm_period(account, APRIL_START, APRIL_END,
                                            close=cents)
            for account, cents in self.openings.items()}

    # --- fixtures -----------------------------------------------------------
    @property
    def pdfs(self):
        if not hasattr(self, "_pdfs"):
            self._pdfs = {}
        return self._pdfs

    def post_activity(self):
        """The roadmap's April activity, posted through the accepted M4/M5
        services before the April reconciliation."""
        self.payment = self.receipt(self.bank, 25000, received_on=RECEIPT_DATE)
        self.card_charge = self.charge(self.card, 25000, on=CARD_CHARGE_DATE)
        self.personal_charge = self.charge(
            self.personal_card, 10000, on=CHARGE_DATE, personal_cents=4000)

    def correct_personal_charge(self):
        """$60/$40 -> $70/$30, effective 2026-05-02: the walkthrough's
        correction, through the accepted M5-004 command."""
        return self.correct(self.personal_charge, funding=self.personal_card,
                            business_cents=7000, personal_cents=3000,
                            on=CORRECTION_DATE)

    def coverage_ranges(self, account, start, end):
        return [{"start": start, "end": end,
                 "evidence": evidence_identity(self.pdfs[account.pk])}]

    def confirm_period(self, account, start, end, *, close, recheck_of=None,
                       historical_opening=None):
        ranges = self.coverage_ranges(account, start, end)
        preview = preview_statement_reconciliation(
            account.pk, period_start=start, period_end=end,
            statement_balance_cents=close,
            statement_evidence=evidence_identity(self.pdfs[account.pk]),
            coverage_ranges=ranges, recheck_of=recheck_of,
            historical_opening_cents=historical_opening)
        self.assertTrue(preview.ready, preview.blockers)
        review = confirm_statement_reconciliation(
            account.pk, period_start=start, period_end=end,
            statement_balance_cents=close,
            evidence_ref=self.pdfs[account.pk].evidence_id,
            coverage_ranges=ranges, reviewer=REVIEWER, reason=REASON,
            expected_digest=preview.snapshot_digest, recheck_of=recheck_of,
            historical_opening_cents=historical_opening)
        return review.reconciliation

    def reconfirm_period(self, account, start, end, *, close):
        period = StatementReconciliation.objects.get(
            account=account, period_start=start, period_end=end)
        return self.confirm_period(account, start, end, close=close,
                                   recheck_of=period.pk)

    def move_to_recheck(self, period):
        period.status = "needs_recheck"
        period.save(update_fields=["status", "updated_at"])
        return period

    # --- reads ---------------------------------------------------------------
    def request(self, *, start=None, end=None, as_of=None, account_ids=None,
                knowledge_as_of=None):
        return build_report_request(
            start_date=start, end_date=end, as_of=as_of,
            account_ids=account_ids, knowledge_as_of=knowledge_as_of)

    def net_by_code(self, request):
        """Net cents per ledger code over the shared selection: debits
        positive. This is the P&L building block M7-002 will reuse."""
        totals: dict = {}
        for line in select_journal_lines(request):
            signed = (line.amount_cents
                      if line.direction == JOURNAL_DIRECTION_DEBIT
                      else -line.amount_cents)
            totals[line.account.code] = totals.get(line.account.code, 0) + signed
        return totals

    @staticmethod
    def reasons_for(result, account_id):
        return [row for row in result["reasons"]
                if row.get("account_id") == account_id]

    @staticmethod
    def account_row(result, account_id):
        return next(row for row in result["accounts"]
                    if row["id"] == account_id)


# ---------------------------------------------------------------------------
# Shared financial selection.
# ---------------------------------------------------------------------------


class SharedFinancialSelectionTest(ReportBookTestBase):
    def test_april_selection_includes_the_personally_funded_business_expense(self):
        request = self.request(start=APRIL_START, end=APRIL_END)
        nets = self.net_by_code(request)
        # $250 card charge + $60 business part of the personal-card charge.
        self.assertEqual(nets.get("5000"), 31000)
        # The $250 receipt is cash-basis revenue at received_on.
        self.assertEqual(nets.get("4000"), -25000)
        # The personal funding shows as an owner contribution, never as the
        # personal card itself.
        self.assertEqual(nets.get("3100"), -6000)
        self.assertIsNone(nets.get(f"FA-{self.personal_card.pk}"))
        self.assertEqual(nets.get(f"FA-{self.card.pk}"), -25000)

    def test_personal_only_activity_never_enters_the_selection(self):
        request = self.request(start=APRIL_START, end=APRIL_END)
        personal_card_code = f"FA-{self.personal_card.pk}"
        personal_bank_code = f"FA-{self.personal_bank.pk}"
        codes = {line.account.code for line in select_journal_lines(request)}
        self.assertNotIn(personal_card_code, codes)
        self.assertNotIn(personal_bank_code, codes)

    def test_as_of_selects_exactly_the_events_of_one_economic_date(self):
        request = self.request(as_of=CHARGE_DATE)
        nets = self.net_by_code(request)
        self.assertEqual(nets, {"5000": 6000, "3100": -6000})

    def test_the_correction_moves_the_april_may_total_to_320_not_april(self):
        self.correct_personal_charge()
        april = self.net_by_code(self.request(start=APRIL_START, end=APRIL_END))
        span = self.net_by_code(self.request(start=APRIL_START, end=MAY_END))
        # The reversal and replacement carry the effective economic date;
        # April alone still nets the reviewed $310, the April-May window
        # nets $320 exactly like the walkthrough.
        self.assertEqual(april.get("5000"), 31000)
        self.assertEqual(span.get("5000"), 32000)

    def test_whole_book_scope_cannot_remove_required_coverage(self):
        full = self.net_by_code(self.request(start=APRIL_START, end=APRIL_END))
        required = [self.bank.pk, self.card.pk, self.personal_card.pk]
        with self.assertRaises(ReportScopeInputError):
            self.request(start=APRIL_START, end=APRIL_END, account_ids=required[:2])
        with self.assertRaises(ReportScopeInputError):
            self.request(start=APRIL_START, end=APRIL_END, account_ids=required[1:])
        request = self.request(start=APRIL_START, end=APRIL_END, account_ids=required)
        self.assertEqual(request["accounts"]["personal_excluded"], [])
        self.assertEqual(self.net_by_code(request), full)

    def test_personal_funding_is_recognized_from_recorded_activity_only(self):
        request = self.request(start=APRIL_START, end=APRIL_END)
        scope = request["accounts"]
        funding = {row["id"]: row for row in scope["personal_funding"]}
        self.assertIn(self.personal_card.pk, funding)
        self.assertEqual(funding[self.personal_card.pk]["business_activity_kinds"],
                         ["expense_funding"])
        self.assertEqual(
            funding[self.personal_card.pk]["activity_in_window"],
            {"expense_funding": True})
        excluded = {row["id"] for row in scope["personal_excluded"]}
        self.assertEqual(excluded, {self.personal_bank.pk})
        business = {row["id"]: row for row in scope["business"]}
        self.assertEqual(business[self.bank.pk]["ledger_code"],
                         f"FA-{self.bank.pk}")
        self.assertEqual(business[self.card.pk]["ledger_code"],
                         f"FA-{self.card.pk}")


# ---------------------------------------------------------------------------
# The coverage reader: the accepted rule over the accepted read model.
# ---------------------------------------------------------------------------


class ReportCoverageRuleTest(ReportBookTestBase):
    def test_a_fully_reviewed_month_is_complete_without_being_a_history_claim(self):
        result = report_coverage(self.request(start=APRIL_START, end=APRIL_END))
        self.assertEqual(result["coverage_status"], COVERAGE_COMPLETE)
        self.assertEqual(result["reasons"], [])
        self.assertEqual(result["request"]["economic_window"]["start"],
                         "2026-04-01")
        self.assertIs(result["claims"]["source_files_reverified"], False)
        for account in (self.bank, self.card, self.personal_card):
            row = self.account_row(result, account.pk)
            self.assertTrue(row["triggers_coverage"])
            self.assertEqual(row["checkpoint_status"], CHECKPOINT_VERIFIED)
            self.assertEqual(row["coverage_bounds"]["checkpoint_anchor_date"],
                             "2026-03-31")

    def test_the_anchor_is_a_balance_anchor_not_date_coverage(self):
        result = report_coverage(self.request(start=JAN_START, end=APRIL_END))
        self.assertEqual(result["coverage_status"], COVERAGE_PARTIAL)
        for account in (self.bank, self.card):
            reasons = self.reasons_for(result, account.pk)
            # The accepted read model never adds an opening anchor as date
            # coverage (DEC-M6-ANCHOR-001): the anchor day itself sits in the
            # before-checkpoint gap, and April coverage is separate.
            self.assertEqual([(row["start"], row["end"], row["kind"])
                              for row in reasons],
                             [("2026-01-01", "2026-03-31", GAP_BEFORE_CHECKPOINT)])
            bounds = self.account_row(result, account.pk)["coverage_bounds"]
            self.assertEqual(bounds["checkpoint_anchor_date"], "2026-03-31")
            self.assertEqual(bounds["latest_verified_forward_date"], "2026-04-30")

    def test_a_personal_account_without_business_activity_never_triggers(self):
        result = report_coverage(self.request(start=JAN_START, end=APRIL_END))
        self.assertEqual(self.reasons_for(result, self.personal_bank.pk), [])
        row = self.account_row(result, self.personal_bank.pk)
        self.assertFalse(row["triggers_coverage"])
        # Its gap is still reported honestly, just never as a Partial reason.
        self.assertTrue(row["gaps"])
        # The personal card, by contrast, is a funding account in this book
        # (the reviewed $60 charge) and its identical gap does trigger.
        card_row = self.account_row(result, self.personal_card.pk)
        self.assertTrue(card_row["triggers_coverage"])
        self.assertTrue(self.reasons_for(result, self.personal_card.pk))

    def test_personal_funding_only_relevant_in_its_economic_window(self):
        for account in (self.bank, self.card):
            self.confirm_period(account, MAY_START, MAY_END, close=self.openings[account])
        request = self.request(start=MAY_START, end=MAY_END)
        result = report_coverage(request)
        self.assertEqual(result["coverage_status"], COVERAGE_COMPLETE)
        card = self.account_row(result, self.personal_card.pk)
        self.assertTrue(card["gaps"])
        self.assertFalse(card["triggers_coverage"])
        self.correct_personal_charge()
        self.assertFalse(self.account_row(report_coverage(request),
                                          self.personal_card.pk)["triggers_coverage"])
        refreshed = report_coverage(self.request(start=MAY_START, end=MAY_END))
        self.assertTrue(self.reasons_for(refreshed, self.personal_card.pk))

    def test_reconstructed_coverage_is_distinct_from_forward_coverage(self):
        march = datetime.date(2026, 3, 1)
        self.confirm_period(self.bank, march, ANCHOR, close=100000,
                            historical_opening=100000)
        result = report_coverage(self.request(start=march, end=APRIL_END))
        bank = self.account_row(result, self.bank.pk)
        self.assertEqual([(row["start"], row["end"], row["coverage_classes"])
                          for row in bank["verified_ranges"]], [
            ("2026-03-01", "2026-03-31", ["reconstructed"]),
            ("2026-04-01", "2026-04-30", ["verified_forward"]),
        ])
        self.assertEqual(self.reasons_for(result, self.bank.pk), [])

    def test_a_personal_funding_gap_marks_the_business_report_partial(self):
        self.correct_personal_charge()
        result = report_coverage(self.request(start=APRIL_START, end=MAY_END))
        self.assertEqual(result["coverage_status"], COVERAGE_PARTIAL)
        reasons = self.reasons_for(result, self.personal_card.pk)
        april = [row for row in reasons if row["start"] == "2026-04-01"]
        self.assertEqual(len(april), 1)
        reason = april[0]
        self.assertEqual(reason["account_name"], "Personal card")
        self.assertEqual(reason["end"], "2026-04-30")
        self.assertEqual(reason["kind"], GAP_STALE_REVIEW)
        self.assertIn("stale", reason["detail"].lower()
                      + reason["kind"])
        # The consequence sitting on the unreviewed dates is named.
        self.assertEqual(
            [(item["kind"], item["date"], item["record_id"])
             for item in reason["activity_on_uncovered_dates"]],
            [("expense_funding", "2026-04-12", self.personal_charge.pk)])
        # ...and the confirmed amounts are untouched by the label.
        self.assertEqual(self.net_by_code(
            self.request(start=APRIL_START, end=MAY_END)).get("5000"), 32000)

    def test_reconfirming_clears_the_reason_without_touching_the_totals(self):
        self.correct_personal_charge()
        before = report_coverage(self.request(start=APRIL_START, end=MAY_END))
        self.assertTrue(self.reasons_for(before, self.personal_card.pk))
        totals_before = self.net_by_code(
            self.request(start=APRIL_START, end=MAY_END))

        self.reconfirm_period(self.personal_card, APRIL_START, APRIL_END,
                              close=10000)
        self.confirm_period(self.personal_card, MAY_START, MAY_END, close=10000)

        after = report_coverage(self.request(start=APRIL_START, end=MAY_END))
        self.assertEqual(self.reasons_for(after, self.personal_card.pk), [])
        row = self.account_row(after, self.personal_card.pk)
        self.assertEqual(row["reviewed_periods"][0]["effective_status"],
                         "current")
        self.assertEqual(row["reviewed_periods"][0]["latest_review_revision"], 2)
        self.assertEqual(self.net_by_code(
            self.request(start=APRIL_START, end=MAY_END)), totals_before)

    def test_a_business_gap_alone_marks_the_report_partial(self):
        self.confirm_period(self.bank, MAY_START, MAY_END, close=100000)
        self.confirm_period(self.card, MAY_START, MAY_END, close=20000)
        self.confirm_period(self.card, JUNE_START, JUNE_END, close=20000)
        result = report_coverage(self.request(
            start=MAY_START, end=JUNE_END))
        self.assertEqual(result["coverage_status"], COVERAGE_PARTIAL)
        self.assertEqual(len(result["reasons"]), 1)
        self.assertEqual([(row["start"], row["end"], row["kind"])
                          for row in self.reasons_for(result, self.bank.pk)],
                         [("2026-06-01", "2026-06-30", GAP_AFTER_COVERAGE)])

    def test_a_stale_predecessor_reasons_only_the_stale_period(self):
        self.confirm_period(self.bank, MAY_START, MAY_END, close=100000)
        self.confirm_period(self.bank, JUNE_START, JUNE_END, close=100000)
        self.move_to_recheck(StatementReconciliation.objects.get(
            account=self.bank, period_start=MAY_START, period_end=MAY_END))
        self.reconfirm_period(self.bank, MAY_START, MAY_END, close=100000)
        result = report_coverage(self.request(
            start=MAY_START, end=JUNE_END))
        reasons = self.reasons_for(result, self.bank.pk)
        self.assertEqual([(row["start"], row["end"], row["kind"])
                          for row in reasons],
                         [("2026-06-01", "2026-06-30", GAP_STALE_REVIEW)])

    def test_an_unresolved_register_row_keeps_the_report_partial(self):
        movement = self.movement(self.bank, -1500,
                                 on=datetime.date(2026, 4, 20),
                                 description="Synthetic unowned row")
        result = report_coverage(self.request(start=APRIL_START, end=APRIL_END))
        reasons = self.reasons_for(result, self.bank.pk)
        self.assertEqual([row["kind"] for row in reasons],
                         [REASON_UNRESOLVED_REGISTER_ROWS])
        self.assertEqual(reasons[0]["movement_ids"], [movement.pk])
        self.assertEqual(result["coverage_status"], COVERAGE_PARTIAL)

    def test_an_unreviewed_capture_keeps_the_report_partial(self):
        capture_expense(f"m7-pending-{uuid.uuid4().hex[:8]}",
                        datetime.date(2026, 4, 18), 4200,
                        vendor="Synthetic supplier",
                        business_purpose="Customer equipment",
                        funding_account=self.bank)
        # A pending capture on a personal register with no known business
        # activity does not trigger (the accepted exclusion).
        capture_expense(f"m7-pending-p-{uuid.uuid4().hex[:8]}",
                        datetime.date(2026, 4, 19), 2500,
                        vendor="Synthetic household",
                        business_purpose="Household supplies",
                        funding_account=self.personal_bank)
        result = report_coverage(self.request(start=APRIL_START, end=APRIL_END))
        self.assertEqual(self.reasons_for(result, self.personal_bank.pk), [])
        reasons = self.reasons_for(result, self.bank.pk)
        self.assertEqual([row["kind"] for row in reasons],
                         [REASON_UNREVIEWED_EXPENSE_CAPTURES])
        self.assertEqual(result["coverage_status"], COVERAGE_PARTIAL)

    def test_missing_legacy_receipt_dates_may_affect_a_window_before_issue(self):
        LegacyInvoice.objects.create(
            client=self.customer, original_id="LEG-M7-001", number="",
            issue_date=datetime.date(2026, 5, 5),
            due_date=datetime.date(2026, 5, 20),
            original_total_cents=50000, known_balance_cents=50000,
            externally_settled=False, payment_history_unknown=True,
            evidence_source="Synthetic prior billing archive",
            evidence_label="pdf_only")
        result = report_coverage(self.request(start=APRIL_START, end=APRIL_END))
        legacy = [row for row in result["reasons"]
                  if row["kind"] == REASON_LEGACY_OUTSIDE_STATEMENT_COVERAGE]
        self.assertEqual(len(legacy), 1)
        self.assertEqual(legacy[0]["start"], "2026-04-01")
        self.assertEqual(legacy[0]["receipt_dates"], "unknown")
        self.assertEqual(result["coverage_status"], COVERAGE_PARTIAL)

    def test_resolved_legacy_history_does_not_make_a_window_partial(self):
        LegacyInvoice.objects.create(
            client=self.customer, original_id="LEG-M7-RESOLVED",
            issue_date=APRIL_START, known_balance_cents=0,
            payment_history_unknown=False, reviewed_at=timezone.now(),
            evidence_source="Synthetic reviewed legacy balance")
        result = report_coverage(self.request(start=APRIL_START, end=APRIL_END))
        self.assertEqual(result["coverage_status"], COVERAGE_COMPLETE)


# ---------------------------------------------------------------------------
# Economic window vs recorded knowledge.
# ---------------------------------------------------------------------------


class KnowledgeAsOfTest(ReportBookTestBase):
    def test_knowledge_before_a_correction_reconstructs_the_earlier_state(self):
        known_at = timezone.now()  # April is reconciled; nothing corrected yet
        self.correct_personal_charge()

        then = report_coverage(self.request(
            start=APRIL_START, end=MAY_END, knowledge_as_of=known_at))
        row = self.account_row(then, self.personal_card.pk)
        period = row["knowledge_at"][0]
        self.assertEqual(period["status_at_knowledge"],
                         "reconciled_as_recorded_then")
        self.assertTrue(period["changed_after_knowledge"])
        self.assertEqual(period["review_revision_known"], 1)
        self.assertTrue(period["review_reason_known_at_time"])
        self.assertEqual(period["today_effective_status"], "needs_recheck")

        later = report_coverage(self.request(
            start=APRIL_START, end=MAY_END, knowledge_as_of=timezone.now()))
        period = self.account_row(later, self.personal_card.pk)["knowledge_at"][0]
        self.assertEqual(period["status_at_knowledge"],
                         "needs_recheck_at_that_time")
        for account in (self.bank, self.card, self.personal_bank):
            period = self.account_row(later, account.pk)["knowledge_at"][0]
            self.assertEqual(period["status_at_knowledge"],
                             "reconciled_as_recorded_then")

    def test_reconfirmation_ends_a_dated_personal_card_recheck(self):
        self.correct_personal_charge()
        during_recheck = timezone.now()
        self.reconfirm_period(self.personal_card, APRIL_START, APRIL_END, close=10000)
        for timestamp, expected in (
                (during_recheck, "needs_recheck_at_that_time"),
                (timezone.now(), "reconciled_as_recorded_then")):
            result = report_coverage(self.request(
                start=APRIL_START, end=APRIL_END, knowledge_as_of=timestamp))
            card = self.account_row(result, self.personal_card.pk)
            self.assertEqual(card["knowledge_at"][0]["status_at_knowledge"], expected)

    def test_an_undated_status_flip_is_reported_unknown_not_guessed(self):
        self.move_to_recheck(self.periods[self.personal_bank.pk])
        result = report_coverage(self.request(
            start=APRIL_START, end=APRIL_END, knowledge_as_of=timezone.now()))
        period = self.account_row(result, self.personal_bank.pk)["knowledge_at"][0]
        self.assertEqual(period["status_at_knowledge"], "unknown")
        self.assertEqual(period["support"], KNOWLEDGE_UNKNOWN)

    def test_a_period_not_yet_reviewed_at_the_timestamp_says_so(self):
        known_at = timezone.now()  # April reviewed, May not yet
        self.confirm_period(self.bank, MAY_START, MAY_END, close=100000)
        result = report_coverage(self.request(
            start=MAY_START, end=MAY_END, knowledge_as_of=known_at))
        period = self.account_row(result, self.bank.pk)["knowledge_at"][0]
        self.assertEqual(period["status_at_knowledge"],
                         "not_reviewed_at_that_time")
        self.assertIsNone(period["review_revision_known"])

    def test_a_legacy_checkpoint_without_immutable_reviews_stays_unknown(self):
        StatementReconciliation.objects.create(
            account=self.bank, period_start=MAY_START, period_end=MAY_END,
            status="reconciled", reviewed_at=timezone.now(), reviewed_by=REVIEWER)
        result = report_coverage(self.request(
            start=MAY_START, end=MAY_END, knowledge_as_of=timezone.now()))
        period = self.account_row(result, self.bank.pk)["knowledge_at"][0]
        self.assertEqual(period["status_at_knowledge"], "unknown")
        self.assertEqual(period["support"], KNOWLEDGE_UNKNOWN)

    def test_knowledge_as_of_never_changes_the_selected_amounts(self):
        plain = self.net_by_code(self.request(start=APRIL_START, end=APRIL_END))
        reconstructed = self.net_by_code(self.request(
            start=APRIL_START, end=APRIL_END, knowledge_as_of=timezone.now()))
        self.assertEqual(plain, reconstructed)
