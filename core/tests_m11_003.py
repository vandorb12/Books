"""M11-003 · coverage notices: compact impact, accounts, next action, details
in disclosure — without ever re-judging coverage.

Controlling documents: ``M11_TICKETS.md`` 003 (input "Existing evidence and
opening history → compact impact, affected accounts and next action, details in
disclosure"; independent acceptance "Missing opening history stays visible.
Changing April to all dates explains why May notices appear. Out-of-window
issues never shown as resolved") and the milestone boundary ("Change
presentation and navigation only. Preserve existing reporting services, cash
basis, exact amounts, coverage, export and as-of semantics"),
``M0_REPORTS.md`` §Common controls (coverage status on every report),
``M7_001_TICKET.md`` / ``core.report_coverage`` (the accepted reader whose
reason kinds and record identities are kept unchanged — a coverage label never
changes an amount and an amount never closes a gap), ``DEC-M6-ANCHOR-001`` (a
verified opening checkpoint anchors a balance on its closing date only), and
``M11_001_BASELINE.md`` (the captured figures and Complete/Partial labels this
slice must not move).

What is proved here
-------------------
* every open coverage reason renders as one notice naming the affected account,
  its dates, a concise impact and a specific next step, with the accepted
  reader's own full detail and record evidence inside a keyboard-accessible
  disclosure; the notice keeps the reader's kind code and record identities
  unchanged for the M11-004 resolution links;
* changing April to all dates explains the May notice: with the fixture's
  reviewed May period reopened (``core.tests_m7_003``'s Needs-Recheck flip
  vocabulary), the April-only window still judges April only and shows no
  notice, while the all-dates window names the reopened May period outright —
  the page states that a wider date range can show more issues and that
  changing dates fixes nothing;
* out-of-window issues are never shown as resolved: a Complete window label is
  restated as a statement about the judged window only, and the carried-in
  span is judged apart and never merged with it;
* missing opening history stays visible even collapsed: the checkpoint-anchors-
  only-its-own-date statement and the reader's own note for an unjudgeable
  carried-in span sit outside every disclosure;
* the carried-in span's relationship to the selected window is containment by
  date, not equality with the window's first date: only a span that starts
  before the selected start is described as reaching outside the window, a span
  starting on or after it is never called partly outside, and a span that
  cannot be read makes no such claim while the missing-history note stays in
  sight;
* the same reason set the accepted reader produced is what the page shows —
  no second opinion, no dropped or renamed reason — and reading every report
  page with notices writes nothing.

Boundary: presentation only. The fixture is ``core.tests_m11_001``'s captured
book (the accepted M7 chain), not a new book; the only test-local action is the
Needs-Recheck flip ``core.tests_m7_003`` already uses to name a reopened
period. No new report, route, read model, amount or coverage judgment, no
export or as-of change, and no real book. The keyboard and phone
checks run in headless Chrome (``scripts/test_report_notices.cjs``); the
M11-001 and M11-002 tests are preserved unchanged.
"""

from __future__ import annotations

import re
from datetime import date

from django.contrib.auth.models import User
from django.template.loader import render_to_string
from django.test import TestCase
from django.utils.html import escape

from core import report_notices
from core.report_coverage import (
    REASON_LEGACY_OUTSIDE_STATEMENT_COVERAGE,
    REASON_UNRESOLVED_REGISTER_ROWS,
    REASON_UNREVIEWED_EXPENSE_CAPTURES,
)
from core.report_dates import range_label
from core.statement_coverage import GAP_KINDS, GAP_STALE_REVIEW

from .tests_m11_001 import (APRIL_JUNE_QUERY, APRIL_MAY_QUERY, APRIL_QUERY,
                            REPORT_PAGES)
from .tests_m7_002 import bank_code
from .tests_m7_003 import LoggedInBookTestBase

MAY_TEN_QUERY = "start=2026-04-01&end=2026-05-10"

#: The month-review index keeps its own M7-003 presentation (its own range
#: form, no coverage shell); every other baseline report page renders the
#: shared shell and therefore the notices.
SHELL_PAGES = tuple(path for path in REPORT_PAGES if path != "/reports/months/")

#: The reader's own vocabulary: every kind the accepted readers can report
#: must have its notice wording here, and this slice adds no new kind.
ALL_KINDS = GAP_KINDS + (REASON_UNRESOLVED_REGISTER_ROWS,
                         REASON_UNREVIEWED_EXPENSE_CAPTURES,
                         REASON_LEGACY_OUTSIDE_STATEMENT_COVERAGE)


def outside_disclosures(content: str) -> str:
    """The page with every collapsed disclosure removed: what stays visible."""
    return re.sub(r"<details.*?</details>", "", content, flags=re.S)


def synthetic_reason(kind: str = GAP_STALE_REVIEW, **extra) -> dict:
    reason = {"kind": kind, "account_id": 7, "account_name": "Synthetic bank",
              "ownership": "business", "scope_group": "business",
              "start": "2026-05-01", "end": "2026-05-31", "days": 31,
              "detail": "The accepted reader's own reason text."}
    reason.update(extra)
    return reason


def synthetic_report(reasons: list, window=("2026-04-01", "2026-06-30"),
                     cumulative: dict | None = None) -> dict:
    """A report dict in the shape ``report_shell`` produces, for the pure
    presentation functions; no book and no read is involved."""
    return {
        "request": {"economic_window": {"start": window[0], "end": window[1],
                                        "days": 91}},
        "coverage": {"status_label": "Partial" if reasons else "Complete",
                     "reasons": reasons},
        "cumulative_coverage": cumulative,
    }


def synthetic_span(start: str, end: str, window_start: str) -> dict:
    """The carried-in span dict ``core.report_ledger`` records, including its
    own ``spans_selected_window`` equality flag — the value the notices must
    decide past rather than repeat."""
    try:
        days = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
    except ValueError:
        days = None
    return {"kind": "cumulative", "start": start, "end": end, "days": days,
            "spans_selected_window": start == window_start}


def synthetic_cumulative(span) -> dict:
    """A ``cumulative_coverage`` read in the shape the accepted reader returns."""
    return {"applies": True, "status_label": "Partial", "scope": span,
            "note": None, "claims": {}, "reasons": []}


# ---------------------------------------------------------------------------
# The notice restatement itself: one notice per accepted reason, unchanged.
# ---------------------------------------------------------------------------


class NoticeRestatementTests(TestCase):
    def test_every_accepted_reason_kind_has_impact_and_a_specific_step(self):
        for kind in ALL_KINDS:
            with self.subTest(kind=kind):
                self.assertIn(kind, report_notices.IMPACT_BY_KIND)
                self.assertIn(kind, report_notices.NEXT_STEP_BY_KIND)
                impact = report_notices.IMPACT_BY_KIND[kind]
                step = report_notices.NEXT_STEP_BY_KIND[kind]
                self.assertTrue(impact and step)
                self.assertLess(len(impact), 220, f"{kind} impact is terse")

    def test_a_notice_keeps_the_reader_reason_untouched(self):
        reason = synthetic_reason(movement_ids=[11, 12],
                                  activity_on_uncovered_dates=[
                                      {"kind": "journal_activity",
                                       "date": "2026-05-10", "entry_id": 34}])
        report = synthetic_report([reason])
        notice = report_notices.coverage_notices(report)["notices"][0]
        self.assertEqual(notice["kind"], reason["kind"])
        self.assertEqual(notice["detail"], reason["detail"])
        self.assertEqual(notice["dates_readable"],
                         range_label("2026-05-01", "2026-05-31"))
        self.assertTrue(notice["inside_window"])
        # The identities a later slice links to stay addressable, unchanged.
        self.assertEqual(notice["identity"]["account_id"], 7)
        self.assertEqual(notice["identity"]["movement_ids"], [11, 12])
        self.assertEqual(notice["evidence"]["activity_on_uncovered_dates"][0]["entry_id"], 34)

    def test_a_kind_without_notice_wording_yet_shows_the_reader_text(self):
        reason = synthetic_reason(kind="a_future_reader_reason")
        notice = report_notices.coverage_notices(
            synthetic_report([reason]))["notices"][0]
        self.assertEqual(notice["impact"], reason["detail"])
        self.assertEqual(notice["next_step"], report_notices.FALLBACK_NEXT_STEP)

    def test_a_date_outside_the_window_is_named_as_outside_not_hidden(self):
        reason = synthetic_reason(start="2026-07-01", end="2026-07-31", days=31)
        notice = report_notices.coverage_notices(
            synthetic_report([reason]))["notices"][0]
        self.assertFalse(notice["inside_window"])

    def test_the_opening_section_keeps_the_reader_note_and_claims(self):
        cumulative = {"applies": False, "status_label": "No cumulative history",
                      "scope": None, "note": "Their prior history has not been "
                      "established by this coverage check.",
                      "claims": {"judged": False,
                                 "checkpoint_is_not_history": "A plain sentence."},
                      "reasons": []}
        opening = report_notices.coverage_notices(
            synthetic_report([], cumulative=cumulative))["opening"]
        self.assertFalse(opening["applies"])
        self.assertEqual(opening["note"], cumulative["note"])
        self.assertEqual(opening["claims"], cumulative["claims"])
        # Only plain claim sentences reach the owner-facing disclosure.
        self.assertEqual(opening["claim_lines"], ["A plain sentence."])
        self.assertEqual(opening["notices"], [])

    def test_reason_evidence_stays_inside_the_disclosure(self):
        from django.template.loader import render_to_string
        register = synthetic_reason(
            kind=REASON_UNRESOLVED_REGISTER_ROWS, movement_ids=[11, 12])
        captures = synthetic_reason(
            kind=REASON_UNREVIEWED_EXPENSE_CAPTURES,
            account_name="Synthetic card", capture_ids=[21])
        legacy = synthetic_reason(
            kind=REASON_LEGACY_OUTSIDE_STATEMENT_COVERAGE,
            account_id=None, account_name=None, ownership=None,
            scope_group="legacy", start="2026-04-01", end="2026-06-30",
            days=91, date_scope="report_window", receipt_dates="unknown",
            legacy_invoice_ids=[31, 32],
            detail="Legacy reader detail text.")
        report = synthetic_report([register, captures, legacy])
        notices = report_notices.coverage_notices(report)
        content = render_to_string("core/_report_notices.html", {
            "report": {"coverage_scopes": {
                "window": {"start": "2026-04-01", "end": "2026-06-30",
                           "days": 91}}},
            "coverage_notices": notices,
        })
        visible = outside_disclosures(content)
        for notice in notices["notices"]:
            self.assertIn(escape(notice["impact"]), visible)
            self.assertIn(escape(notice["next_step"]), visible)
        for text in ("Register rows awaiting a decision: 11, 12.",
                     "Expense captures awaiting review: 21.",
                     "Legacy invoices: 31, 32.",
                     "Legacy reader detail text."):
            self.assertIn(text, content)
            self.assertNotIn(text, visible)
        self.assertIn(">Synthetic bank<", visible)
        self.assertIn(">Synthetic card<", visible)
        self.assertIn(">Legacy invoices<", visible)

    def test_no_coverage_means_no_notices_not_an_invented_one(self):
        notices = report_notices.coverage_notices(synthetic_report([]))
        self.assertEqual(notices["notices"], [])
        self.assertEqual(notices["status_label"], "Complete")


# ---------------------------------------------------------------------------
# The carried-in span against the selected window: containment by date.
# ---------------------------------------------------------------------------


class OpeningSpanRelationTests(TestCase):
    """Whether carried-in history reaches outside the selected window is decided
    by comparing dates, never by whether the span starts on the window's first
    date. The page must not claim partly-outside dates for a book whose earliest
    posted event falls inside the window."""

    WINDOW = ("2026-04-01", "2026-06-30")
    OUTSIDE_CLAIM = "These dates begin before the selected window"
    INSIDE_CLAIM = "no posted history reaches earlier than the selected window"

    def opening(self, span, window=None):
        notices = report_notices.coverage_notices(synthetic_report(
            [], window=window or self.WINDOW,
            cumulative=synthetic_cumulative(span)))
        return notices["opening"]

    def render(self, opening):
        return render_to_string("core/_report_notices.html", {
            "report": {"coverage_scopes": {"window": {
                "start": self.WINDOW[0], "end": self.WINDOW[1], "days": 91}}},
            "coverage_notices": {"version": report_notices.NOTICE_VERSION,
                                 "status_label": "Complete", "notices": [],
                                 "opening": opening},
        })

    def test_history_earliest_after_the_window_start_is_inside_it(self):
        """The ledger's own flag is False for this span because it does not
        start on the window's first date; that is not the same as reaching
        outside the window, and the page says so."""
        span = synthetic_span("2026-05-10", "2026-06-30", self.WINDOW[0])
        self.assertFalse(span["spans_selected_window"])
        opening = self.opening(span)
        relation = opening["span_relation"]
        self.assertTrue(relation["known"])
        self.assertEqual(relation["position"], "inside-window")
        self.assertFalse(relation["starts_before_window"])
        self.assertFalse(relation["spans_window"])
        content = self.render(opening)
        self.assertNotIn(self.OUTSIDE_CLAIM, content)
        self.assertNotIn("partly outside the selected window", content)
        self.assertIn(self.INSIDE_CLAIM, content)
        # Being inside the window does not pretend the prior history is proven.
        self.assertIn("Opening balances may still carry balances whose earlier "
                      "history this check has not established", content)

    def test_history_earliest_on_the_window_start_spans_it_without_sitting_outside(self):
        span = synthetic_span("2026-04-01", "2026-06-30", self.WINDOW[0])
        opening = self.opening(span)
        relation = opening["span_relation"]
        self.assertEqual(relation["position"], "at-window-start")
        self.assertTrue(relation["spans_window"])
        self.assertFalse(relation["starts_before_window"])
        content = self.render(opening)
        self.assertNotIn(self.OUTSIDE_CLAIM, content)
        self.assertIn(self.INSIDE_CLAIM, content)

    def test_history_earliest_before_the_window_start_is_named_as_outside(self):
        span = synthetic_span("2026-01-05", "2026-06-30", self.WINDOW[0])
        opening = self.opening(span)
        relation = opening["span_relation"]
        self.assertEqual(relation["position"], "before-window")
        self.assertTrue(relation["spans_window"])
        self.assertTrue(relation["starts_before_window"])
        content = self.render(opening)
        self.assertIn(self.OUTSIDE_CLAIM, content)
        self.assertIn("never shown as resolved", content)
        self.assertNotIn(self.INSIDE_CLAIM, content)

    def test_an_unreadable_span_or_window_makes_no_claim_about_outside_dates(self):
        for span in (None, {"start": None, "end": "2026-06-30"},
                     {"start": "not-a-date", "end": "2026-06-30"},
                     {"start": "2026-4-1", "end": "2026-06-30"},
                     {"start": "2026-04-01", "end": None}):
            with self.subTest(span=span):
                relation = self.opening(span)["span_relation"]
                self.assertFalse(relation["known"])
                self.assertEqual(relation["position"], "unknown")
                self.assertFalse(relation["starts_before_window"])
                self.assertFalse(relation["starts_inside_window"])
                content = self.render(self.opening(span))
                self.assertNotIn(self.OUTSIDE_CLAIM, content)
                self.assertNotIn(self.INSIDE_CLAIM, content)
        relation = self.opening(
            synthetic_span("2026-04-01", "2026-06-30", "2026-04-01"),
            window=("not-a-date", "2026-06-30"))["span_relation"]
        self.assertFalse(relation["known"])
        self.assertFalse(relation["starts_before_window"])

    def test_missing_opening_history_stays_visible_whatever_the_window(self):
        """No posted event to judge a span from: the reader's own note is what
        the owner sees, and no window comparison replaces it."""
        cumulative = {"applies": False, "status_label": "No cumulative history",
                      "scope": None,
                      "note": "Their prior history has not been established by "
                              "this coverage check.",
                      "claims": {}, "reasons": []}
        notices = report_notices.coverage_notices(synthetic_report(
            [], window=self.WINDOW, cumulative=cumulative))
        opening = notices["opening"]
        self.assertFalse(opening["applies"])
        self.assertFalse(opening["span_relation"]["known"])
        content = self.render(opening)
        visible = outside_disclosures(content)
        self.assertIn('id="opening-history"', visible)
        self.assertIn("Their prior history has not been established by this "
                      "coverage check.", visible)
        self.assertNotIn(self.OUTSIDE_CLAIM, content)
        self.assertNotIn(self.INSIDE_CLAIM, content)


# ---------------------------------------------------------------------------
# The captured book: what the notices show when the dates change.
# ---------------------------------------------------------------------------


class CoverageNoticePageTests(LoggedInBookTestBase):
    """The M11-001 fixture read through the notices; no new facts added."""

    def page(self, path: str, query: str = ""):
        response = self.client.get(path + (f"?{query}" if query else ""))
        self.assertEqual(response.status_code, 200, f"{path}?{query}")
        return response

    def notices(self, response) -> dict:
        return response.context["coverage_notices"]

    def reopen_may(self):
        """Move the fixture's reviewed May period to Needs Recheck — the same
        test-local flip vocabulary ``core.tests_m7_003`` uses for a reopened
        period. It creates a real open issue on May dates; nothing here
        invents one."""
        self.move_to_recheck(self.periods[self.bank.pk])

    # --- a Complete window is stated as a judgment about this window only ----
    def test_a_complete_window_shows_no_notice_and_owns_its_boundary(self):
        response = self.page("/reports/trial-balance/", APRIL_QUERY)
        content = response.content.decode()
        self.assertEqual(self.notices(response)["status_label"], "Complete")
        self.assertEqual(self.notices(response)["notices"], [])
        visible = outside_disclosures(content)
        self.assertIn("not judged here and are never shown as resolved", visible)
        self.assertIn("says nothing about the history before this window", visible)

    # --- the ticket's explanation: April → all dates shows why May appears ---
    def test_widening_april_to_all_dates_explains_the_may_notice(self):
        self.reopen_may()

        narrow = self.page("/reports/trial-balance/", APRIL_QUERY)
        # The April-only view judges April only: no May notice, still Complete.
        self.assertEqual(self.notices(narrow)["notices"], [])
        self.assertEqual(self.notices(narrow)["status_label"], "Complete")
        # And the April view never claims the out-of-window May issue is gone.
        self.assertIn("dates outside this window are not judged here and are "
                      "never shown as resolved",
                      outside_disclosures(narrow.content.decode()))

        wide = self.page("/reports/trial-balance/", APRIL_JUNE_QUERY)
        content = wide.content.decode()
        visible = outside_disclosures(content)
        may = [n for n in self.notices(wide)["notices"]
               if n["kind"] == GAP_STALE_REVIEW
               and n["account_id"] == self.bank.pk
               and n["start"] <= "2026-05-10" <= n["end"]]
        self.assertTrue(may, [n["kind"] for n in self.notices(wide)["notices"]])
        notice = may[0]
        # Compact impact, affected account, and a specific next step — all
        # visible without opening any disclosure.
        self.assertIn(self.bank.name, visible)
        self.assertIn(notice["dates_readable"], visible)
        self.assertIn(escape(notice["impact"]), visible)
        self.assertIn("Next step:", visible)
        self.assertIn("reconcile page", visible)
        # The page states the mechanism outright: the wider window added the
        # dates to the judgment; changing dates fixed nothing.
        self.assertIn("A wider date range can show more issues", visible)
        self.assertIn("changing dates fixes nothing", visible)
        # The reader's own full reason text is the disclosure's evidence.
        self.assertIn(escape(notice["detail"]), content)

    def test_the_reopened_may_period_is_named_on_the_may_ten_scope_too(self):
        self.reopen_may()
        response = self.page("/reports/trial-balance/", MAY_TEN_QUERY)
        kinds = [n["kind"] for n in self.notices(response)["notices"]]
        self.assertIn(GAP_STALE_REVIEW, kinds)
        self.assertIn(self.bank.name, outside_disclosures(
            response.content.decode()))

    # --- every open reason: account, dates, impact, step, evidence ----------
    def test_an_open_window_names_account_impact_step_and_keeps_evidence(self):
        response = self.page("/reports/trial-balance/", APRIL_JUNE_QUERY)
        content = response.content.decode()
        visible = outside_disclosures(content)
        notices = self.notices(response)["notices"]
        self.assertTrue(notices)
        for notice in notices:
            with self.subTest(kind=notice["kind"], account=notice["account_name"]):
                self.assertIn(notice["dates_readable"], visible)
                self.assertIn(escape(notice["impact"]), visible)
                self.assertIn(escape(notice["next_step"]), visible)
                # The accepted reader's own detail text is present as evidence.
                self.assertIn(escape(notice["detail"]), content)
        # The captured amounts do not move: coverage wording never touches them.
        self.assertIn("$1050.00", content)

    def test_notices_restate_the_reader_reasons_with_nothing_added_or_dropped(self):
        response = self.page("/reports/trial-balance/", APRIL_JUNE_QUERY)
        report = response.context["report"]
        reader = report["coverage"]["reasons"]
        shown = self.notices(response)["notices"]
        self.assertEqual(len(shown), len(reader))
        self.assertEqual([(n["kind"], n["account_id"], n["start"], n["end"])
                          for n in shown],
                         [(r["kind"], r.get("account_id"), r["start"], r["end"])
                          for r in reader])

    # --- missing opening history stays visible even collapsed ----------------
    def test_the_checkpoint_anchor_statement_stays_outside_disclosures(self):
        for query in (APRIL_QUERY, APRIL_MAY_QUERY, APRIL_JUNE_QUERY):
            with self.subTest(query=query):
                content = self.page("/reports/trial-balance/", query).content.decode()
                visible = outside_disclosures(content)
                self.assertIn('id="opening-history"', visible)
                self.assertIn("A verified opening checkpoint is still only a "
                              "balance anchor on its own closing date", visible)

    def test_a_partial_carried_in_span_shows_its_notices_without_opening_anything(self):
        response = self.page("/reports/trial-balance/", APRIL_JUNE_QUERY)
        opening = self.notices(response)["opening"]
        self.assertTrue(opening["applies"])
        self.assertEqual(opening["status_label"], "Partial")
        visible = outside_disclosures(response.content.decode())
        self.assertIn("carried-in history is not yet reviewed", visible)
        for notice in opening["notices"]:
            with self.subTest(kind=notice["kind"]):
                self.assertIn(escape(notice["impact"]), visible)
                self.assertIn(escape(notice["next_step"]), visible)
                if notice["account_name"]:
                    self.assertIn(notice["account_name"], visible)

    # --- the carried-in span against the window the owner selected ------------
    def test_a_window_wider_than_the_book_s_history_never_claims_outside_dates(self):
        """The fixture's earliest posted business event is later than a window
        that opens on 2026-01-01, so its carried-in span sits wholly inside that
        window. The ledger's equality flag is False for it; the page must still
        not claim the dates sit outside the selection."""
        query = "start=2026-01-01&end=2026-06-30"
        response = self.page("/reports/trial-balance/", query)
        cumulative = response.context["report"]["cumulative_coverage"]
        self.assertTrue(cumulative["applies"])
        earliest = cumulative["scope"]["start"]
        self.assertGreater(earliest, "2026-01-01")
        self.assertFalse(cumulative["scope"]["spans_selected_window"])
        relation = self.notices(response)["opening"]["span_relation"]
        self.assertEqual(relation["position"], "inside-window")
        self.assertEqual(relation["earliest"], earliest)
        self.assertFalse(relation["starts_before_window"])
        content = response.content.decode()
        self.assertNotIn("These dates begin before the selected window", content)
        self.assertNotIn("partly outside the selected window", content)
        self.assertIn("no posted history reaches earlier than the selected "
                      "window", content)
        # The span is still named outright, so nothing is hidden by the fix.
        self.assertIn(earliest, content)

    def test_a_window_starting_after_the_earliest_event_names_the_dates_before_it(self):
        """The honest other side of the same comparison: a May–June window over
        an April-first book does reach carried-in dates outside the selection,
        and the page says so instead of staying silent."""
        query = "start=2026-05-01&end=2026-06-30"
        response = self.page("/reports/trial-balance/", query)
        cumulative = response.context["report"]["cumulative_coverage"]
        earliest = cumulative["scope"]["start"]
        self.assertLess(earliest, "2026-05-01")
        relation = self.notices(response)["opening"]["span_relation"]
        self.assertEqual(relation["position"], "before-window")
        self.assertTrue(relation["starts_before_window"])
        content = response.content.decode()
        self.assertIn("These dates begin before the selected window", content)
        self.assertIn("never shown as resolved", content)
        self.assertNotIn("no posted history reaches earlier than the selected "
                         "window", content)

    # --- the whole suite: every page renders the notices and writes nothing --
    def test_every_report_page_renders_the_notices_and_writes_nothing(self):
        before = self.ledger_counts()
        for path in SHELL_PAGES:
            for query in (APRIL_QUERY, APRIL_JUNE_QUERY):
                with self.subTest(path=path, query=query):
                    response = self.page(path, query)
                    self.assertContains(response, 'id="coverage-notices"')
        self.assertEqual(self.ledger_counts(), before)

    def test_an_account_drilldown_carries_the_same_notices_as_its_report(self):
        report = self.page("/reports/trial-balance/", APRIL_JUNE_QUERY)
        detail = self.page(f"/reports/accounts/{bank_code(self)}/", APRIL_JUNE_QUERY)
        self.assertEqual([(n["kind"], n["start"], n["end"])
                          for n in self.notices(report)["notices"]],
                         [(n["kind"], n["start"], n["end"])
                          for n in self.notices(detail)["notices"]])


# ---------------------------------------------------------------------------
# An empty book: the missing opening history is stated, not collapsed.
# ---------------------------------------------------------------------------


class EmptyBookNoticesTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user(
            username="synthetic-notice-empty", password="synthetic-only"))

    def test_an_unjudgeable_carried_in_span_states_the_missing_history(self):
        """An empty book has no posted business event to judge a carried-in
        span from; the reader's own note keeps the missing opening history in
        plain sight instead of collapsing it away."""
        content = self.client.get("/reports/trial-balance/").content.decode()
        visible = outside_disclosures(content)
        self.assertIn('id="opening-history"', visible)
        self.assertIn("No cumulative history", visible)
        self.assertIn("Their prior history has not been established by this "
                      "coverage check.", visible)
        # The claims disclosure shows plain sentences, never raw internal keys
        # or Python booleans, and stays inside the disclosure.
        claims_sentence = "This judgment never changes a posted amount"
        self.assertIn(claims_sentence, content)
        self.assertNotIn(claims_sentence, visible)
        self.assertNotIn("what_this_scope_judges", content)
        self.assertNotIn("checkpoint_is_not_history", content)
        self.assertNotIn("judged:", content)
        self.assertNotIn(">False<", content)

    def test_the_landing_renders_the_notices_section_on_an_empty_book(self):
        response = self.client.get("/reports/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="coverage-notices"')
