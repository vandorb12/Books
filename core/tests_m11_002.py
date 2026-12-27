"""M11-002 · the question-first Reports landing, carrying its scope everywhere.

Controlling documents: ``M11_TICKETS.md`` 002 (input "001 scope → question-first
links, concise names, current and completed month shortcuts, custom dates and
visible scope. Keep all specialist reports discoverable"; independent acceptance
"Reach aging, cash earnings, spending and ledger checks from cards. Every
drilldown and return retains dates. Test empty book and narrow viewport") and
the milestone boundary ("Change presentation and navigation only. Preserve
existing reporting services, cash basis, exact amounts, coverage, export and
as-of semantics"), DEC-REPORT-SCOPE-001 (Reports opens on the current month
through today in the book timezone; explicit URL dates take precedence; the
month review index keeps its own historical span), ``M11_001_BASELINE.md`` (the
captured figures — April 30 shows $4,000 — and the rule that links keep the
plain ISO filter a readable label is added to, never substituted for) and
``M10_M13_EXECUTION.md`` §Rules for each ticket (isolated synthetic data).

What is proved here
-------------------
* the four question cards reach receivables aging, cash earnings (profit and
  loss), spending (expense detail) and the ledger check (trial balance), each
  link carrying the page's applied scope — range or cutoff — and opening it
  with the captured figures unchanged;
* every specialist report stays discoverable from the landing and the accounts
  drilldown, and the month-review index's return link keeps the range too;
* the scope shortcuts name derived windows outright: this month through today,
  the last completed month (December of the previous year when the book clock
  is in January), all posted activity through today, and the shared scope form
  for custom dates; following a shortcut reads exactly the window it names,
  and only an exactly matching range marks a shortcut current;
* the landing opens on an empty book and every landing link still opens;
* reading the landing and every link it offers writes nothing.

Boundary: presentation and navigation only — no new report, route, read model,
amount or coverage judgment, no export or as-of change, and no real book. The
narrow-viewport and keyboard checks run in headless Chrome
(``scripts/test_report_landing.cjs``); the M11-001 baseline tests
(``core.tests_m11_001``) are preserved unchanged.
"""

from __future__ import annotations

import datetime
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db.models import Max, Min
from django.test import TestCase
from django.utils import timezone

from core.models import JOURNAL_STATUS_POSTED, JournalEntry

from .tests_m7_001 import APRIL_END, APRIL_START
from .tests_m7_003 import LoggedInBookTestBase

APRIL_QUERY = "start=2026-04-01&end=2026-04-30"
APRIL_WINDOW = {"start": "2026-04-01", "end": "2026-04-30", "days": 30}

#: Fixed synthetic book clocks for the derived shortcut windows. The finalize
#: clock the fixture pins (core.tests_clock) is a separate seam, so patching
#: core.report_views.timezone.localdate names the report clock alone, exactly
#: as core.tests_m11_001 does.
DECEMBER = datetime.date(2026, 12, 17)
JANUARY = datetime.date(2027, 1, 8)

#: The ticket's four reachable checks, asked as questions.
CARD_QUESTIONS = {
    "Who owes me money?": "/reports/receivables-aging/",
    "What came in and went out in cash?": "/reports/profit-and-loss/",
    "Where did the money go?": "/reports/expenses/",
    "Do the books balance?": "/reports/trial-balance/",
}

#: Every specialist report the landing must keep discoverable.
SPECIALIST_PATHS = (
    "/reports/financial-position/", "/reports/cash-movement/",
    "/reports/clients/", "/reports/reimbursements/",
    "/reports/close-exceptions/", "/reports/preparer-packet/",
    "/reports/months/",
)


def in_html(query: str) -> str:
    """The form a carried filter takes in rendered markup (``&`` is escaped)."""
    return query.replace("&", "&amp;")


def pin_book_clock(testcase, today: datetime.date):
    patcher = patch("core.report_views.timezone.localdate", return_value=today)
    patcher.start()
    testcase.addCleanup(patcher.stop)


# ---------------------------------------------------------------------------
# The question-first cards: reach and date retention.
# ---------------------------------------------------------------------------


class LandingCardTests(LoggedInBookTestBase):
    def page(self, path: str, query: str = ""):
        response = self.client.get(path + (f"?{query}" if query else ""))
        self.assertEqual(response.status_code, 200, f"{path}?{query}")
        return response

    def window_of(self, response) -> dict:
        return response.context["report"]["request"]["economic_window"]

    def test_question_cards_reach_the_four_checks_and_carry_the_scope(self):
        content = self.page("/reports/", APRIL_QUERY).content.decode()
        for question, path in CARD_QUESTIONS.items():
            with self.subTest(question=question):
                self.assertIn(question, content)
                self.assertIn(path + "?" + in_html(APRIL_QUERY), content)

    def test_following_a_card_opens_the_scope_it_carried_with_the_captured_figure(self):
        aging = self.page(CARD_QUESTIONS["Who owes me money?"], APRIL_QUERY)
        self.assertEqual(self.window_of(aging), APRIL_WINDOW)
        self.assertEqual(aging.context["report"]["outstanding_cents"], 400000)
        self.assertIn("$4000.00", aging.content.decode())
        trial = self.page(CARD_QUESTIONS["Do the books balance?"], APRIL_QUERY)
        self.assertEqual(self.window_of(trial), APRIL_WINDOW)
        self.assertIn("2026-04-01 through 2026-04-30 inclusive",
                      trial.content.decode())

    def test_specialist_reports_and_the_accounts_drilldown_stay_discoverable(self):
        content = self.page("/reports/", APRIL_QUERY).content.decode()
        for path in SPECIALIST_PATHS:
            with self.subTest(path=path):
                self.assertIn(path + "?" + in_html(APRIL_QUERY), content)
        self.assertIn("Accounts in the chart", content)
        self.assertIn("Transactions", content)

    def test_a_cutoff_scope_travels_with_the_cards(self):
        cutoff = f"as_of={APRIL_END.isoformat()}"
        content = self.page("/reports/", cutoff).content.decode()
        for path in CARD_QUESTIONS.values():
            self.assertIn(path + f"?{cutoff}", content, path)
        aging = self.page(CARD_QUESTIONS["Who owes me money?"], cutoff)
        self.assertEqual(aging.context["report"]["request"]["mode"], "as_of")
        self.assertEqual(self.window_of(aging),
                         {"start": "2026-04-30", "end": "2026-04-30", "days": 1})
        self.assertEqual(aging.context["report"]["outstanding_cents"], 400000)

    def test_returns_keep_the_range_the_page_came_from(self):
        for path in ("/reports/receivables-aging/", "/reports/trial-balance/",
                     "/reports/months/"):
            with self.subTest(path=path):
                content = self.page(path, APRIL_QUERY).content.decode()
                self.assertIn("/reports/?" + in_html(APRIL_QUERY), content)

    def test_reading_the_landing_and_every_link_it_offers_writes_nothing(self):
        before = self.ledger_counts()
        self.page("/reports/")
        self.page("/reports/", APRIL_QUERY)
        self.page("/reports/", f"as_of={APRIL_END.isoformat()}")
        for path in tuple(CARD_QUESTIONS.values()) + SPECIALIST_PATHS:
            self.page(path, APRIL_QUERY)
        self.assertEqual(self.ledger_counts(), before)


# ---------------------------------------------------------------------------
# The scope shortcuts: derived windows, explicit dates, honest marking.
# ---------------------------------------------------------------------------


class LandingScopeShortcutTests(LoggedInBookTestBase):
    def shortcuts(self, query: str = "") -> dict:
        response = self.page("/reports/", query)
        return {row["key"]: row
                for row in response.context["report_landing"]["shortcuts"]}

    def page(self, path: str, query: str = ""):
        response = self.client.get(path + (f"?{query}" if query else ""))
        self.assertEqual(response.status_code, 200, f"{path}?{query}")
        return response

    def posted_bounds(self):
        return (JournalEntry.objects.filter(status=JOURNAL_STATUS_POSTED)
                .aggregate(first=Min("economic_date"), last=Max("economic_date")))

    def test_shortcut_windows_are_derived_from_the_book_clock_and_the_books(self):
        pin_book_clock(self, DECEMBER)
        shortcuts = self.shortcuts()
        self.assertEqual(shortcuts["this-month"]["query"],
                         "start=2026-12-01&end=2026-12-17")
        self.assertEqual(shortcuts["last-month"]["query"],
                         "start=2026-11-01&end=2026-11-30")
        self.assertEqual(shortcuts["last-month"]["detail"], "November 2026")
        bounds = self.posted_bounds()
        self.assertTrue(bounds["first"], "the synthetic book has posted activity")
        self.assertEqual(shortcuts["all-activity"]["query"],
                         f"start={bounds['first'].isoformat()}&end=2026-12-17")

    def test_january_rolls_over_to_december_of_the_previous_year(self):
        pin_book_clock(self, JANUARY)
        shortcuts = self.shortcuts()
        self.assertEqual(shortcuts["this-month"]["query"],
                         "start=2027-01-01&end=2027-01-08")
        self.assertEqual(shortcuts["last-month"]["query"],
                         "start=2026-12-01&end=2026-12-31")
        self.assertEqual(shortcuts["last-month"]["detail"], "December 2026")

    def test_a_shortcut_link_opens_reports_over_exactly_the_window_it_names(self):
        pin_book_clock(self, DECEMBER)
        for key, shortcut in self.shortcuts().items():
            with self.subTest(key=key):
                response = self.page("/reports/", shortcut["query"])
                start, end = (datetime.date.fromisoformat(part.split("=")[1])
                              for part in shortcut["query"].split("&"))
                self.assertEqual(response.context["report"]["request"]
                                 ["economic_window"],
                                 {"start": start.isoformat(),
                                  "end": end.isoformat(),
                                  "days": (end - start).days + 1})
                content = response.content.decode()
                self.assertNotIn("Your request was not applied", content)
                self.assertIn(f"{start.isoformat()} through {end.isoformat()} "
                              "inclusive", content)

    def test_only_an_exactly_matching_range_marks_a_shortcut_current(self):
        pin_book_clock(self, DECEMBER)
        default = self.shortcuts()
        self.assertTrue(default["this-month"]["current"])
        self.assertFalse(default["last-month"]["current"])
        self.assertFalse(default["all-activity"]["current"])
        self.assertIn('aria-current="true"',
                      self.page("/reports/").content.decode())
        custom = self.shortcuts(APRIL_QUERY)
        self.assertEqual([row["current"] for row in custom.values()],
                         [False, False, False])
        cutoff = self.shortcuts(f"as_of={DECEMBER.isoformat()}")
        self.assertEqual([row["current"] for row in cutoff.values()],
                         [False, False, False])

    def test_custom_dates_stay_the_shared_scope_form(self):
        content = self.page("/reports/").content.decode()
        self.assertIn("Custom dates", content)
        self.assertIn('href="#report-scope"', content)
        self.assertIn('id="report-scope"', content)

    def test_the_landing_cards_render_on_the_landing_only(self):
        content = self.page("/reports/trial-balance/", APRIL_QUERY).content.decode()
        self.assertNotIn("Report date shortcuts", content)
        self.assertNotIn("Who owes me money?", content)

    def test_reading_the_shortcuts_and_following_each_writes_nothing(self):
        pin_book_clock(self, DECEMBER)
        before = self.ledger_counts()
        for shortcut in self.shortcuts().values():
            self.page("/reports/", shortcut["query"])
        self.assertEqual(self.ledger_counts(), before)


# ---------------------------------------------------------------------------
# The empty book: the landing and every link it offers still open.
# ---------------------------------------------------------------------------


class EmptyBookLandingTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user(
            username="synthetic-empty-owner", password="synthetic-only"))

    def test_the_landing_opens_on_an_empty_book_and_says_so(self):
        content = self.client.get("/reports/").content.decode()
        self.assertEqual(self.client.get("/reports/").status_code, 200)
        for question in CARD_QUESTIONS:
            self.assertIn(question, content)
        self.assertIn("nothing posted yet", content)
        self.assertIn("No dates were supplied", content)

    def test_empty_book_shortcuts_name_today_and_no_invented_history(self):
        today = timezone.localdate()
        shortcuts = {row["key"]: row for row in
                     self.client.get("/reports/").context["report_landing"]["shortcuts"]}
        first_of_month = today.replace(day=1)
        last_month_end = first_of_month - datetime.timedelta(days=1)
        self.assertEqual(shortcuts["this-month"]["query"],
                         f"start={first_of_month.isoformat()}&end={today.isoformat()}")
        self.assertEqual(shortcuts["last-month"]["query"],
                         f"start={last_month_end.replace(day=1).isoformat()}"
                         f"&end={last_month_end.isoformat()}")
        self.assertEqual(shortcuts["all-activity"]["query"],
                         f"start={today.isoformat()}&end={today.isoformat()}")
        self.assertEqual(shortcuts["all-activity"]["detail"], "nothing posted yet")

    def test_every_landing_link_still_opens_on_an_empty_book(self):
        content = self.client.get("/reports/").content.decode()
        for path in tuple(CARD_QUESTIONS.values()) + SPECIALIST_PATHS:
            with self.subTest(path=path):
                self.assertIn(path, content)
                self.assertEqual(self.client.get(path).status_code, 200, path)
        for shortcut in self.client.get("/reports/").context["report_landing"]["shortcuts"]:
            with self.subTest(shortcut=shortcut["key"]):
                response = self.client.get(f"/reports/?{shortcut['query']}")
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("Your request was not applied",
                                 response.content.decode())
