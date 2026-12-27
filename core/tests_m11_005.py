"""M11-005 · the walkthrough, the manuals and the release regression.

Controlling documents: ``M11_TICKETS.md`` 005 (input "001–004 → update standalone
and in-app manuals, sidebar, demo checklist and release regression"; independent
acceptance "Browser keyboard and mobile checks, cash and receivables parity,
cutoff export parity, incomplete evidence and reminder regression"), the milestone
boundary ("Change presentation and navigation only. Preserve existing reporting
services, cash basis, exact amounts, coverage, export and as-of semantics"),
``DEC-REPORT-SCOPE-001`` (Reports opens on the current month through today;
explicit dates keep their own scope), ``M11_001_BASELINE.md`` (the captured
figures — April 30 $4,000, the May 10 cutoff $3,850 — that no M11 slice may move,
and its note that "Manual and help text for the new scope control belongs to
M11-005"), ``M10_M13_EXECUTION.md`` §M11-001 to §M11-003/004 (the verified slices
this ticket documents) and §Rules for each ticket (isolated synthetic data, no
production book).

What is proved here
-------------------
* the manuals, the offline manual copy and the demo checklist say what the owner
  actually sees: the question cards, the date shortcuts, the two scope shapes, the
  coverage notice in plain words, what a next-step link does and does not do, the
  return to the same dated report, evidence-only and stale notices, keyboard and
  phone use, and the demo's April $4,000 / May 10 $3,850 reading;
* the in-app sidebar (``core.templatetags.page_help``) carries the same promises
  on the report screens, and every report route still points at the manual's
  Reports section;
* the coverage notice prose is short visible sentences with the long technical
  explanation moved inside the disclosure, while scope, missing opening history,
  affected accounts, action and impact stay visible, and an out-of-window issue is
  never shown as resolved;
* cash and receivables parity on the captured book: money received is the cash
  figure, an unpaid invoice is a claim, and the two are never merged or double
  counted;
* cutoff export parity: the export preview over the same dates — as a cutoff or a
  range — reports the same coverage label, the same carried-in judgment and the
  same ledger control totals as the report page, including when coverage is
  incomplete; and the export keeps its accepted M7 default — the whole span of
  posted history — when dates are missing or unusable, while Reports open
  month-to-date (DEC-REPORT-SCOPE-001);
* reading every page here writes nothing.

Boundary: presentation, help text, the demo checklist and tests only. No new
report, route, read model, posting, amount, coverage judgment or export semantics,
no real book. The browser keyboard and phone pass runs in
``scripts/test_report_walkthrough.cjs``; the reminder regression runs through
``scripts/check_reminder_recovery.py`` and the accepted M8/M9 reminder tests. The
M11-001 to M11-004 tests are preserved unchanged.
"""

from __future__ import annotations

import datetime
import uuid
from pathlib import Path

from django.test import TestCase
from django.template.loader import render_to_string
from django.utils.html import escape

from core import report_notices
from core.models import CLIENT_PAYMENT_RECEIVED, ClientPayment
from core.payments import apply_payment

from .tests_m11_001 import APRIL_JUNE_QUERY, APRIL_MAY_QUERY, APRIL_QUERY
from .tests_m11_003 import (outside_disclosures, synthetic_report,
                            synthetic_span)
from .tests_m7_002 import APRIL_RECEIPTS, bank_code
from .tests_m7_003 import LoggedInBookTestBase

ROOT = Path(__file__).resolve().parents[1]
MAY_TEN = datetime.date(2026, 5, 10)
MAY_TEN_QUERY = "as_of=2026-05-10"
APRIL_TO_MAY_TEN_QUERY = "start=2026-04-01&end=2026-05-10"

#: The report screens the sidebar must keep wired to the manual's Reports section.
REPORT_ROUTES = (
    "reports", "report_trial_balance", "report_account_detail",
    "report_financial_position", "report_profit_and_loss", "report_cash_movement",
    "report_clients", "report_expenses", "report_reimbursements",
    "report_receivables_aging", "report_close_exceptions", "report_preparer_packet",
    "month_review_index", "month_review_page", "export_archive", "export_adapters",
)


def manual_text(name: str) -> str:
    return (ROOT / "docs" / "manuals" / f"{name}.md").read_text(encoding="utf-8")


def manual_section(name: str, anchor: str) -> str:
    """One ``## `` section of a manual, exactly as ``core.help_views`` splits it."""
    for section in manual_text(name).split("\n## ")[1:]:
        if section.split("\n", 1)[0].split()[0].lower() == anchor:
            return section
    raise AssertionError(f"{name}.md has no {anchor!r} section")


# ---------------------------------------------------------------------------
# The standalone manuals, the offline copy and the demo checklist.
# ---------------------------------------------------------------------------


class ManualWalkthroughTextTests(TestCase):
    """The owner-facing text an M11-005 walkthrough reads out loud."""

    def test_the_user_manual_answers_the_questions_the_walkthrough_asks(self):
        section = manual_section("User", "reports").lower()
        # The landing and the two scope shapes (M11-001, M11-002).
        for phrase in ("who owes me money", "do the books balance",
                       "last completed month", "date range", "cutoff date",
                       "apply scope", "keeps its own dates",
                       "shows back what you sent"):
            self.assertIn(phrase, section)
        # The captured demo figures, stated the way the owner sees them.
        for figure in ("$4,000", "$3,850", "may 10, 2026"):
            self.assertIn(figure, section)
        # Cash and receivables kept apart (rule 1).
        self.assertIn("money a client owes, not cash income", section)
        self.assertIn("never folded back", section)
        # The coverage notice in plain words, its disclosure, and its limits
        # (M11-003, and the ticket's "details in disclosure").
        for phrase in ("complete means", "partial names what is still open",
                       "the next step", "details — what the check found",
                       "a wider date range can show more issues",
                       "changing dates fixes nothing",
                       "never shown as resolved"):
            self.assertIn(phrase, section)
        # A next-step link and its return, plus the two explained notice modes
        # (M11-004).
        for phrase in ("a button opens it for exactly those dates",
                       "opens the reconcile page with those dates already filled in",
                       "opens the exact captures it named",
                       "way back to the same dated report",
                       "nothing is posted, reconciled, applied or cleared",
                       "evidence only", "stale target"):
            self.assertIn(phrase, section)
        # Keyboard and phone (the ticket's browser acceptance).
        self.assertIn("press enter to open or close", section)
        self.assertIn("scroll a wide table sideways", section)
        # Export parity, and the month-review vocabulary the walkthrough uses.
        self.assertIn("same coverage label and the same control totals", section)
        self.assertIn("needs recheck", section)

    def test_the_offline_manual_copy_matches_the_manual_files(self):
        from core.help_views import MANUALS, manual_sections

        html = render_to_string("core/_manuals.html", {"sections": manual_sections()})
        offline = (MANUALS / "Books.html").read_text(encoding="utf8")
        self.assertIn(html, offline)
        # The section the walkthrough reads is the one in the offline copy too.
        self.assertIn('id="reports-heading"', offline)
        self.assertIn("Ask a money question", offline)
        for phrase in ("who owes me money", "evidence only", "$3,850"):
            self.assertIn(phrase, offline.lower())

    def test_the_administrator_manual_records_the_demo_and_regression(self):
        text = manual_text("Administrator")
        self.assertIn("START_HERE.html", text)
        self.assertIn("scripts/demo_books.py --check", text)
        self.assertIn("$4,000", text)
        self.assertIn("$3,850", text)
        # The reminder regression the ticket names stays documented.
        self.assertIn("scripts/check_reminder_recovery.py", text)
        self.assertIn("keyboard", text.lower())

    def test_the_demo_checklist_walks_the_new_report_steps(self):
        checklist = (ROOT / "START_HERE.html").read_text(encoding="utf8")
        lowered = checklist.lower()
        for phrase in ("who owes me money?", "do the books balance?",
                       "apply scope", "cutoff date", "open the reconcile page "
                       "for these dates", "same dated report",
                       "a shortcut changes the dates", "changing dates fixes nothing",
                       "scroll a wide table sideways"):
            self.assertIn(phrase, lowered)
        # The figures the checklist promises are the captured ones.
        self.assertIn("$4,000", checklist)
        self.assertIn("$3,850", checklist)
        # The manual search the checklist suggests finds the new section.
        self.assertIn("who owes me money", lowered)
        # Six steps, and the progress meter still counts six.
        self.assertEqual(checklist.count('<input type="checkbox">'), 6)
        self.assertIn('progress max="6"', checklist)


# ---------------------------------------------------------------------------
# The in-app sidebar.
# ---------------------------------------------------------------------------


class ReportSidebarTests(TestCase):
    def advice(self, route: str) -> str:
        from .templatetags.page_help import PAGES

        self.assertIn(route, PAGES)
        return PAGES[route]["advice"]

    def test_the_landing_sidebar_names_the_cards_and_the_notices(self):
        advice = self.advice("reports")
        self.assertIn("question card", advice)
        self.assertIn("coverage notices", advice)
        self.assertIn("opening its link changes nothing", advice)
        self.assertIn("A date range answers activity, one date answers a balance",
                      advice)

    def test_report_sidebars_promise_a_return_and_no_change(self):
        closing = self.advice("report_close_exceptions")
        self.assertIn("returns you to the same dated report", closing)
        self.assertIn("reconciles, posts, applies or clears nothing", closing)
        self.assertIn("opening it posts nothing", self.advice("report_trial_balance"))
        self.assertIn("reported apart", self.advice("report_profit_and_loss"))

    def test_every_report_route_points_at_the_manual_reports_section(self):
        from .templatetags.page_help import PAGES

        for route in REPORT_ROUTES:
            with self.subTest(route=route):
                self.assertEqual(PAGES[route]["anchor"], "reports")

    def test_the_sidebar_renders_on_a_report_screen(self):
        from .templatetags.page_help import PAGES

        html = render_to_string("core/_page_help.html",
                                {"guide": PAGES["reports"], "route": "reports"})
        self.assertIn("question card", html)
        self.assertIn('/help/#reports', html)


# ---------------------------------------------------------------------------
# The notice prose: short visible sentences, the long detail behind a disclosure.
# ---------------------------------------------------------------------------


class ReadableNoticeProseTests(TestCase):
    WINDOW = ("2026-04-01", "2026-06-30")

    def render(self, reasons=(), cumulative=None):
        report = synthetic_report(list(reasons), window=self.WINDOW,
                                  cumulative=cumulative)
        notices = report_notices.coverage_notices(report)
        content = render_to_string("core/_report_notices.html", {
            "report": {"coverage_scopes": {"window": {
                "start": self.WINDOW[0], "end": self.WINDOW[1], "days": 91}}},
            "coverage_notices": notices,
        })
        return content, outside_disclosures(content)

    def test_a_complete_window_reads_as_short_sentences_with_the_detail_collapsed(self):
        content, visible = self.render()
        # What is visible is short everyday sentences, and the boundary is one of
        # them: scope, and the fact that nothing outside is claimed, stay in sight.
        self.assertIn("No coverage gaps found for these dates.", visible)
        self.assertIn("dates outside this window are not judged here and are "
                      "never shown as resolved", visible)
        self.assertIn("says nothing about the history before this window", visible)
        # The long technical explanation is still on the page, but collapsed.
        self.assertIn("listed for transparency", content)
        self.assertNotIn("listed for transparency", visible)
        self.assertIn("A Complete label is a coverage statement", content)
        # No notice was invented for a window with no open reason.
        self.assertNotIn('data-notice-kind', content)

    def test_the_open_notice_keeps_accounts_action_and_impact_visible(self):
        from core.report_coverage import REASON_UNRESOLVED_REGISTER_ROWS

        reason = {"kind": REASON_UNRESOLVED_REGISTER_ROWS, "account_id": 7,
                  "account_name": "Synthetic bank", "ownership": "business",
                  "scope_group": "business", "start": "2026-05-01",
                  "end": "2026-05-31", "days": 31, "movement_ids": [11, 12],
                  "detail": "The accepted reader's own reason text."}
        notices = report_notices.coverage_notices(
            synthetic_report([reason], window=self.WINDOW))
        content = render_to_string("core/_report_notices.html", {
            "report": {"coverage_scopes": {"window": {
                "start": self.WINDOW[0], "end": self.WINDOW[1], "days": 91}}},
            "coverage_notices": notices,
        })
        visible = outside_disclosures(content)
        notice = notices["notices"][0]
        self.assertIn("Synthetic bank", visible)
        self.assertIn(escape(notice["dates_readable"]), visible)
        self.assertIn(escape(notice["impact"]), visible)
        self.assertIn("Next step:", visible)
        self.assertIn(escape(notice["next_step"]), visible)
        # The record identities stay inside the disclosure, unchanged.
        self.assertIn("Register rows awaiting a decision: 11, 12.", content)
        self.assertNotIn("Register rows awaiting a decision: 11, 12.", visible)

    def test_the_carried_in_span_statement_is_plain_language(self):
        complete = {"applies": True, "status_label": "Complete",
                    "scope": synthetic_span("2026-04-01", "2026-06-30",
                                            self.WINDOW[0]),
                    "note": None, "claims": {}, "reasons": []}
        content, visible = self.render(cumulative=complete)
        self.assertIn("Every account this report must cover is covered across all "
                      "of these dates", visible)
        self.assertNotIn("coverage-triggering", visible)
        # The anchor statement and the span's own dates stay visible even collapsed.
        self.assertIn("A verified opening checkpoint is still only a balance "
                      "anchor on its own closing date", visible)
        self.assertIn("2026-04-01", visible)

    def test_the_window_comparison_sentences_survive_the_split(self):
        before = synthetic_span("2026-02-01", "2026-06-30", self.WINDOW[0])
        content, visible = self.render(cumulative={
            "applies": True, "status_label": "Partial", "scope": before,
            "note": None, "claims": {}, "reasons": []})
        self.assertIn("These dates begin before the selected window.", visible)
        self.assertIn("They are never shown as resolved.", visible)
        self.assertNotIn("no posted history reaches earlier than the selected "
                         "window", content)
        inside = synthetic_span("2026-05-10", "2026-06-30", self.WINDOW[0])
        content, visible = self.render(cumulative={
            "applies": True, "status_label": "Partial", "scope": inside,
            "note": None, "claims": {}, "reasons": []})
        self.assertIn("no posted history reaches earlier than the selected window",
                      visible)
        self.assertIn("Opening balances may still carry balances whose earlier "
                      "history this check has not established", visible)
        self.assertNotIn("These dates begin before the selected window", content)


# ---------------------------------------------------------------------------
# Cash and receivables parity on the captured book.
# ---------------------------------------------------------------------------


class ParityBookTestBase(LoggedInBookTestBase):
    """The M11-001 captured book, read through the parity questions."""

    def page(self, path: str, query: str = ""):
        response = self.client.get(path + (f"?{query}" if query else ""))
        self.assertEqual(response.status_code, 200, f"{path}?{query}")
        return response

    def report(self, path: str, query: str = "") -> dict:
        return self.page(path, query).context["report"]

    def pay_and_apply(self, cents: int, on: datetime.date, reference: str):
        payment = ClientPayment.objects.create(
            client=self.billing_client, request_id=f"req-{uuid.uuid4().hex[:12]}",
            amount_cents=cents, status=CLIENT_PAYMENT_RECEIVED, received_on=on,
            destination_account=self.bank, recorded_by="owner", reference=reference)
        return apply_payment(payment, [{"invoice": self.invoice,
                                        "amount_cents": cents,
                                        "effective_date": on}], actor="owner")

    def aging_row(self, report: dict) -> dict:
        rows = {row["invoice_id"]: row
                for bucket in report["buckets"] for row in bucket["invoices"]}
        return rows[self.invoice.pk]

    def income_values(self, report: dict) -> list:
        return [row["net_cents"] for row in report["income"]]


class CashVsAgingParityTests(ParityBookTestBase):
    """Cash-basis figures and the receivables view over the same book (rule 1)."""

    def test_the_cash_figure_and_the_bank_balance_agree(self):
        profit = self.report("/reports/profit-and-loss/", APRIL_QUERY)
        self.assertEqual(profit["income_total_cents"], APRIL_RECEIPTS)
        account = self.report(f"/reports/accounts/{bank_code(self)}/", APRIL_QUERY)
        self.assertEqual(account["beginning_balance_cents"], 100000)
        self.assertEqual(account["ending_balance_cents"], 100000 + APRIL_RECEIPTS)
        # The same money named two ways and never counted twice: no April expense
        # left the business checking account, so the account's movement is exactly
        # the cash income the P&L reports.
        self.assertEqual(account["movement_balance_cents"],
                         profit["income_total_cents"])

    def test_an_unpaid_invoice_is_a_claim_and_never_cash_income(self):
        aging = self.report("/reports/receivables-aging/", APRIL_QUERY)
        self.assertEqual(aging["outstanding_cents"], 400000)
        self.assertEqual(self.aging_row(aging)["applied_cents"], 0)

        profit = self.report("/reports/profit-and-loss/", APRIL_QUERY)
        # The only April cash income is the fixture's own April receipt.
        self.assertEqual(profit["income_total_cents"], APRIL_RECEIPTS)
        self.assertNotIn(400000, self.income_values(profit))
        # The claim does not reach the bank either: the account's April ending is
        # the reviewed opening plus the April receipt, nothing else.
        account = self.report(f"/reports/accounts/{bank_code(self)}/", APRIL_QUERY)
        self.assertEqual(account["ending_balance_cents"], 125000)
        # The claim is named on the aging page, in dollars, as a claim.
        self.assertIn("$4000.00", self.page("/reports/receivables-aging/",
                                            APRIL_QUERY).content.decode())

    def test_unbilled_confirmed_work_shows_in_aging_and_not_in_cash(self):
        aging = self.report("/reports/receivables-aging/", APRIL_QUERY)
        self.assertEqual(aging["unbilled_count"], 1)
        profit = self.report("/reports/profit-and-loss/", APRIL_QUERY)
        self.assertEqual(profit["income_total_cents"], APRIL_RECEIPTS)

    def test_an_application_moves_the_claim_without_touching_the_cash_figures(self):
        """The receivables view and the ledger stay apart: an application that
        names no reviewed component is operational-only (``core.payments``,
        OPEN M4-PAY-001), so it changes the claim, never a posted amount."""
        before = self.report("/reports/profit-and-loss/", APRIL_MAY_QUERY)
        before_account = self.report(f"/reports/accounts/{bank_code(self)}/",
                                     APRIL_MAY_QUERY)
        self.pay_and_apply(15000, MAY_TEN, "synthetic-may-10")

        cutoff = self.report("/reports/receivables-aging/", MAY_TEN_QUERY)
        row = self.aging_row(cutoff)
        self.assertEqual(cutoff["outstanding_cents"], 385000)
        self.assertEqual(row["applied_cents"], 15000)
        self.assertEqual(row["balance_cents"], 385000)
        self.assertEqual(row["payment_status"], "partially_paid")

        # The cash-basis figures are exactly what they were before the application.
        after = self.report("/reports/profit-and-loss/", APRIL_MAY_QUERY)
        self.assertEqual(after["income_total_cents"], before["income_total_cents"])
        self.assertEqual(after["income_total_cents"], APRIL_RECEIPTS)
        after_account = self.report(f"/reports/accounts/{bank_code(self)}/",
                                    APRIL_MAY_QUERY)
        self.assertEqual(after_account["ending_balance_cents"],
                         before_account["ending_balance_cents"])
        self.assertIn("$1050.00", self.page("/reports/trial-balance/",
                                            APRIL_MAY_QUERY).content.decode())
        # April still reads $4,000, with the May application reported apart.
        april = self.report("/reports/receivables-aging/", APRIL_QUERY)
        self.assertEqual(april["outstanding_cents"], 400000)
        self.assertEqual(self.aging_row(april)["applications_after_as_of_cents"], 15000)

    def test_the_applied_money_plus_the_remaining_claim_equals_the_invoice(self):
        self.pay_and_apply(15000, MAY_TEN, "synthetic-may-10")
        row = self.aging_row(self.report("/reports/receivables-aging/",
                                         MAY_TEN_QUERY))
        self.assertEqual(row["total_cents"], 400000)
        self.assertEqual(row["applied_cents"] + row["balance_cents"],
                         row["total_cents"])
        # The cash page never counts the uncollected part (M0_ACCOUNTING_CONTRACT:
        # "Uncollected invoices never appear here").
        profit = self.report("/reports/profit-and-loss/", APRIL_MAY_QUERY)
        self.assertLess(profit["income_total_cents"], row["total_cents"])
        self.assertNotIn(row["total_cents"], self.income_values(profit))


# ---------------------------------------------------------------------------
# Cutoff export parity, including incomplete coverage.
# ---------------------------------------------------------------------------


class CutoffExportParityTests(ParityBookTestBase):
    def preview(self, query: str):
        return self.page("/export/archive/", query)

    def assert_parity(self, query: str):
        report = self.report("/reports/trial-balance/", query)
        response = self.preview(query)
        coverage = response.context["coverage"]
        self.assertEqual(coverage["status_label"], report["coverage"]["status_label"])
        self.assertEqual(len(coverage["reasons"]), len(report["coverage"]["reasons"]))
        cumulative = response.context["cumulative"]
        self.assertEqual(cumulative["status_label"],
                         report["cumulative_coverage"]["status_label"])
        self.assertEqual(response.context["ledger"]["ending_totals"],
                         report["ending_totals"])
        self.assertEqual(response.context["window"], report["request"]["economic_window"])
        return response

    def test_the_cutoff_preview_reads_the_same_facts_as_the_cutoff_report(self):
        self.pay_and_apply(15000, MAY_TEN, "synthetic-may-10")
        response = self.assert_parity(MAY_TEN_QUERY)
        content = response.content.decode()
        # The preview names the cutoff the report used, in its own words.
        self.assertIn("as of 2026-05-10 (balances through this date)", content)
        self.assertIn("A coverage label never changes an exported amount", content)
        # The report page reads the same balance at the same cutoff.
        self.assertIn("$3850.00", self.page("/reports/receivables-aging/",
                                            MAY_TEN_QUERY).content.decode())

    def test_the_range_preview_reads_the_same_facts_as_the_range_report(self):
        self.assert_parity(APRIL_MAY_QUERY)
        response = self.preview(APRIL_MAY_QUERY)
        self.assertEqual(response.context["coverage"]["status_label"], "Complete")
        self.assertIn("2026-04-01 through 2026-05-31 inclusive",
                      response.content.decode())

    def test_incomplete_coverage_shows_in_the_preview_as_it_does_in_the_report(self):
        response = self.assert_parity(APRIL_JUNE_QUERY)
        content = response.content.decode()
        self.assertEqual(response.context["coverage"]["status_label"], "Partial")
        self.assertIn("Partial", content)
        reasons = response.context["coverage"]["reasons"]
        self.assertTrue(reasons)
        # Each open reason is named with its account and dates, not hidden behind
        # the label, and the archive is told to carry the same judgment.
        for reason in reasons:
            self.assertIn(escape(reason["detail"]), content)
            if reason.get("account_name"):
                self.assertIn(escape(reason["account_name"]), content)
        self.assertIn("statement_coverage.csv", content)
        self.assertIn("coverage_reasons.csv", content)
        # A Partial window still exports the same amounts as a Complete one.
        complete = self.preview(APRIL_MAY_QUERY).context["ledger"]["ending_totals"]
        self.assertEqual(response.context["ledger"]["ending_totals"], complete)

    def test_the_export_defaults_to_all_posted_history_not_the_reports_month_to_date(self):
        """M11-005 supervisor fix: the export keeps the M7 default it was
        accepted under — the whole span of posted history through today
        (``month_index_window``) — when dates are missing or unusable, while
        a Reports page opens month-to-date (DEC-REPORT-SCOPE-001). Explicit
        dates stay identical between the two, proved by the parity tests."""
        from .report_views import _default_window, month_index_window

        first, last = month_index_window()
        expected_start, expected_end = first.isoformat(), last.isoformat()

        # Missing dates: the export spans the whole posted history.
        window = self.preview("").context["window"]
        self.assertEqual(window["start"], expected_start)
        self.assertEqual(window["end"], expected_end)

        # Unusable dates: the same fallback, and the bad value is named outright.
        response = self.preview("start=not-a-date&end=2026-06-30")
        self.assertEqual(response.context["window"]["start"], expected_start)
        self.assertEqual(response.context["window"]["end"], expected_end)
        messages = [m.message for m in response.context["messages"]]
        self.assertTrue(any("is not a YYYY-MM-DD start date" in m for m in messages),
                        messages)

        # Reports keep their own narrower default: an invalid start falls back
        # to this month through today, never to the export's wider span.
        report = self.report("/reports/trial-balance/", "start=not-a-date&end=2026-06-30")
        month_start, month_end = _default_window()
        applied = report["request"]["economic_window"]
        self.assertEqual(applied["start"], month_start.isoformat())
        self.assertEqual(applied["end"], month_end.isoformat())
        self.assertGreater(applied["start"], expected_start)

    def test_the_adapter_page_shares_the_export_scope_helper(self):
        """``core.export_adapter_views`` builds its preview through the same
        ``export_views._preview_from`` / ``_report_request_from`` helpers, so
        it defaults to the same all-posted-history window and reports the same
        malformed date — one shared scope path, never a second one."""
        from core import export_adapter_views, export_views

        self.assertIs(export_adapter_views.export_flow, export_views)

        archive_window = self.preview("").context["window"]
        adapter_window = self.page("/export/adapters/").context["window"]
        self.assertEqual(adapter_window["start"], archive_window["start"])
        self.assertEqual(adapter_window["end"], archive_window["end"])

        response = self.page("/export/adapters/", "start=not-a-date&end=2026-06-30")
        self.assertEqual(response.context["window"], archive_window)
        messages = [m.message for m in response.context["messages"]]
        self.assertTrue(any("is not a YYYY-MM-DD start date" in m for m in messages),
                        messages)

    def test_the_cutoff_shape_and_the_matching_range_end_on_the_same_date(self):
        """The two shapes the walkthrough practises, read through the export."""
        self.pay_and_apply(15000, MAY_TEN, "synthetic-may-10")
        cutoff = self.preview(MAY_TEN_QUERY).context["window"]
        ranged = self.preview(APRIL_TO_MAY_TEN_QUERY).context["window"]
        self.assertEqual(cutoff["end"], "2026-05-10")
        self.assertEqual(ranged["end"], "2026-05-10")
        # The claim each shape names is the same $3,850.
        for query in (MAY_TEN_QUERY, APRIL_TO_MAY_TEN_QUERY):
            self.assertIn("$3850.00", self.page("/reports/receivables-aging/",
                                                 query).content.decode())

    def test_reading_the_reports_and_previews_writes_nothing(self):
        before = self.ledger_counts()
        for query in (APRIL_QUERY, APRIL_MAY_QUERY, APRIL_JUNE_QUERY, MAY_TEN_QUERY):
            self.assert_parity(query)
            self.page("/reports/receivables-aging/", query)
            self.page("/reports/profit-and-loss/", query)
        self.assertEqual(self.ledger_counts(), before)
