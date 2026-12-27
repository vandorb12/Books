"""M11-001 · capture the synthetic report scope baseline and name the scope.

Controlling documents: ``M11_TICKETS.md`` 001 (input "Capture existing synthetic
report and coverage fixtures. Centralize readable date labels and clear
date-range versus cutoff selection"; independent acceptance "Same figures before
and after. April 30 shows $4,000, May 10 shows $3,850 after payment. Invalid or
overlapping inputs never silently change scope") and its boundary ("Change
presentation and navigation only. Preserve existing reporting services, cash
basis, exact amounts, coverage, export and as-of semantics"),
``M10_M13_EXECUTION.md`` §Rules for each ticket (synthetic isolated data, a
worker handoff, no production book), ``M0_REPORTS.md`` §Common controls (each
report has an as-of date or inclusive start/end dates, timezone, scope, basis
and coverage status), ``core/report_scope.py`` (the one accepted request; it
refuses what it would have to guess at) and ``M8_WALKTHROUGH.md``
§"Why does April say $4,000 when today says $3,850?" — the owner-facing
confusion this ticket is about.

The fixture is the existing one, not a new book: ``core.tests_m7_001``'s four
registers with 2026-03-31 anchors and April activity, extended by
``core.tests_m7_002`` with the reserve register, May movements and the
walkthrough correction, extended by ``core.tests_m7_003`` with the billing layer
(one April week on a submitted, unpaid $4,000 invoice due 2026-04-25, and one
confirmed April week left unbilled), plus the logged-in owner
``scripts/demo_books.py`` builds its disposable walkthrough from. Capturing it
here means recording the figures and coverage labels those accepted reads already
produce, so every later M11 slice can prove it moved presentation only.

What is proved here
-------------------
* the captured baseline: $4,000 outstanding at the April 30 scope on the dated
  pages, $3,850 once the synthetic May 10 payment exists, the later payment never
  reaching back into April, the accepted ledger totals and the Complete/Partial
  coverage labels, and that reading all of it writes nothing;
* one readable statement of the scope every report page applied, readable form
  and ISO form together, with the two accepted shapes offered as a choice;
* a refused request cannot pass as the owner's own scope: an unreadable date, an
  as-of date supplied beside a range, or a scope choice that contradicts the
  dates is reported, the derived default window is applied, and the page says so
  and shows back what was asked for;
* a damaged scope choice that leaves the dates unambiguous does not change the
  scope those dates name;
* old bookmarks and report links keep working exactly as before.

Boundary: no new report, no new route, no new read model, no amount or coverage
judgment, no export or as-of semantics, no posting, and no real book. The export
pages keep their own scope controls for a later slice.
"""

from __future__ import annotations

import datetime
import re
import uuid
from unittest.mock import patch

from django.test import TestCase

from core import report_dates
from core.models import CLIENT_PAYMENT_RECEIVED, ClientPayment
from core.payments import apply_payment
from core.receivables import AGING_1_30
from core.report_scope import REPORT_MODE_AS_OF, REPORT_MODE_RANGE, \
    build_report_request

from .tests_m7_001 import APRIL_END, APRIL_START, JUNE_END, MAY_END
from .tests_m7_002 import bank_code
from .tests_m7_003 import LoggedInBookTestBase

APRIL_QUERY = "start=2026-04-01&end=2026-04-30"
APRIL_MAY_QUERY = "start=2026-04-01&end=2026-05-31"
APRIL_JUNE_QUERY = "start=2026-04-01&end=2026-06-30"
MAY_TEN = datetime.date(2026, 5, 10)
MAY_TEN_QUERY = f"start={APRIL_START.isoformat()}&end={MAY_TEN.isoformat()}"

#: Every page that renders the shared scope state.
REPORT_PAGES = (
    "/reports/", "/reports/trial-balance/", "/reports/profit-and-loss/",
    "/reports/financial-position/", "/reports/cash-movement/",
    "/reports/clients/", "/reports/expenses/", "/reports/receivables-aging/",
    "/reports/reimbursements/", "/reports/close-exceptions/",
    "/reports/preparer-packet/", "/reports/months/",
)

SCOPE_RADIO = re.compile(
    r'name="scope_mode" value="(?P<mode>[a-z_]+)"\s*(?P<checked>checked)?')


def in_html(query: str) -> str:
    """The form a carried filter takes in rendered markup (``&`` is escaped)."""
    return query.replace("&", "&amp;")


def checked_scope_modes(content: str) -> list:
    """Which scope choices the rendered form marks selected."""
    rendered = {match.group("mode"): bool(match.group("checked"))
                for match in SCOPE_RADIO.finditer(content)}
    return sorted(name for name, on in rendered.items() if on)


# ---------------------------------------------------------------------------
# The labels themselves: one readable name per accepted shape.
# ---------------------------------------------------------------------------


class ReportScopeLabelTests(TestCase):
    def request(self, **kwargs):
        return build_report_request(**kwargs)

    def test_one_date_and_one_month_read_readable(self):
        self.assertEqual(report_dates.date_label(datetime.date(2026, 4, 30)),
                         "April 30, 2026")
        self.assertEqual(report_dates.date_label("2026-04-30"), "April 30, 2026")
        self.assertEqual(report_dates.month_label(datetime.date(2026, 4, 1)),
                         "April 2026")
        self.assertEqual(report_dates.as_of_label("2026-04-30"),
                         "April 30, 2026 (2026-04-30)")

    def test_a_span_reads_the_way_a_person_says_it(self):
        self.assertEqual(report_dates.range_label("2026-04-01", "2026-04-30"),
                         "April 1–30, 2026")
        self.assertEqual(report_dates.range_label("2026-04-01", "2026-04-05"),
                         "April 1–5, 2026")
        self.assertEqual(report_dates.range_label("2026-04-01", "2026-05-31"),
                         "April 1 – May 31, 2026")
        self.assertEqual(report_dates.range_label("2026-12-28", "2027-01-05"),
                         "December 28, 2026 – January 5, 2027")
        self.assertEqual(report_dates.range_label("2026-04-30", "2026-04-30"),
                         "April 30, 2026")

    def test_the_iso_form_the_accepted_pages_and_links_use_stays_beside_it(self):
        window = report_dates.window_label(
            self.request(start_date=APRIL_START, end_date=APRIL_END))
        self.assertEqual(window["mode"], REPORT_MODE_RANGE)
        self.assertEqual(window["mode_label"], "date range")
        self.assertEqual(window["mode_includes"], "both ends included")
        self.assertEqual(window["readable"], "April 1–30, 2026")
        self.assertEqual(window["iso"],
                         "2026-04-01 through 2026-04-30 inclusive")
        self.assertEqual(window["days"], 30)
        self.assertFalse(window["is_cutoff"])

        cutoff = report_dates.window_label(self.request(as_of=APRIL_END))
        self.assertEqual(cutoff["mode"], REPORT_MODE_AS_OF)
        self.assertEqual(cutoff["mode_label"], "cutoff date")
        self.assertEqual(cutoff["mode_includes"],
                         "balances and status through this date")
        self.assertEqual(cutoff["readable"], "April 30, 2026")
        self.assertEqual(cutoff["iso"], "as of 2026-04-30")
        self.assertTrue(cutoff["is_cutoff"])

    def test_the_two_shapes_are_the_accepted_request_own_modes(self):
        offered = report_dates.modes_for_form()
        self.assertEqual([mode["value"] for mode in offered],
                         [REPORT_MODE_RANGE, REPORT_MODE_AS_OF])
        self.assertEqual(report_dates.SCOPE_MODE_RANGE, REPORT_MODE_RANGE)
        self.assertEqual(report_dates.SCOPE_MODE_AS_OF, REPORT_MODE_AS_OF)

    def test_a_span_that_does_not_exist_gets_no_invented_dates(self):
        # A cumulative judgment that does not apply reports scope None.
        self.assertIsNone(report_dates.span_label(None))
        self.assertIsNone(report_dates.span_label({}))
        span = report_dates.span_label({"start": "2026-03-31", "end": "2026-04-30",
                                        "days": 31})
        self.assertEqual(span["readable"], "March 31 – April 30, 2026")
        self.assertEqual(span["iso"], "2026-03-31 through 2026-04-30")

    def test_a_value_that_is_not_a_date_is_returned_as_its_own_text(self):
        self.assertEqual(report_dates.date_label("through today"),
                         "through today")
        self.assertEqual(report_dates.date_label(None), "")
        self.assertEqual(report_dates.range_label("unknown", "2026-04-30"),
                         "unknown through 2026-04-30")


# ---------------------------------------------------------------------------
# The captured baseline: existing synthetic fixtures, recorded figures.
# ---------------------------------------------------------------------------


class CapturedReportBaselineTests(LoggedInBookTestBase):
    """The accepted synthetic book's report figures, recorded as a baseline."""

    # --- helpers ---------------------------------------------------------------
    def page(self, path: str, query: str = ""):
        response = self.client.get(path + (f"?{query}" if query else ""))
        self.assertEqual(response.status_code, 200, f"{path}?{query}")
        return response

    def report(self, path: str, query: str = "") -> dict:
        return self.page(path, query).context["report"]

    def pay_and_apply(self, cents: int, on: datetime.date, reference: str):
        """Receive and apply money through the accepted M3-002 service."""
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

    # --- the fixture the baseline is read from ---------------------------------
    def test_the_captured_book_is_the_one_the_demo_walks(self):
        """One submitted April invoice, one confirmed week left unbilled."""
        self.assertEqual(self.invoice.status, "submitted")
        aging = self.report("/reports/receivables-aging/", APRIL_QUERY)
        row = self.aging_row(aging)
        self.assertEqual(row["total_cents"], 400000)
        self.assertEqual(row["balance_cents"], 400000)
        self.assertEqual(row["payment_status"], "unpaid")
        self.assertEqual(aging["unbilled_count"], 1)
        self.assertEqual(aging["outstanding_cents"], 400000)
        self.assertEqual(aging["unsupported_history"], [])

    # --- the ticket's acceptance figures ---------------------------------------
    def test_april_30_shows_4000_on_the_dated_pages(self):
        aging = self.report("/reports/receivables-aging/", APRIL_QUERY)
        row = self.aging_row(aging)
        self.assertEqual(aging["as_of"], "2026-04-30")
        self.assertEqual(aging["outstanding_cents"], 400000)
        self.assertEqual(row["applied_cents"], 0)
        self.assertEqual(row["balance_cents"], 400000)
        self.assertEqual(row["aging_bucket"], AGING_1_30)
        self.assertEqual(row["days_past_due"], 5)
        self.assertEqual(row["applications_after_as_of_cents"], 0)

        for path in ("/reports/close-exceptions/", "/reports/preparer-packet/",
                     "/reports/months/2026-04-01/"):
            content = self.page(path, APRIL_QUERY).content.decode()
            self.assertIn("$4000.00", content, path)
            self.assertIn("as of 2026-04-30", content, path)

    def test_may_10_shows_3850_once_the_payment_exists(self):
        self.pay_and_apply(15000, MAY_TEN, "synthetic-may-10")

        ranged = self.report("/reports/receivables-aging/", MAY_TEN_QUERY)
        self.assertEqual(ranged["as_of"], "2026-05-10")
        self.assertEqual(ranged["outstanding_cents"], 385000)
        row = self.aging_row(ranged)
        self.assertEqual(row["applied_cents"], 15000)
        self.assertEqual(row["balance_cents"], 385000)
        self.assertEqual(row["payment_status"], "partially_paid")
        self.assertIn("$3850.00",
                      self.page("/reports/receivables-aging/",
                                MAY_TEN_QUERY).content.decode())

        # The same date named as a cutoff instead of a range end reads the same
        # balance: the two shapes answer differently, but neither invents money.
        cutoff = self.report("/reports/receivables-aging/",
                             f"as_of={MAY_TEN.isoformat()}")
        self.assertEqual(cutoff["as_of"], "2026-05-10")
        self.assertEqual(cutoff["outstanding_cents"], 385000)
        self.assertEqual(self.aging_row(cutoff)["balance_cents"], 385000)

    def test_the_may_payment_never_reaches_back_into_april(self):
        self.pay_and_apply(15000, MAY_TEN, "synthetic-may-10")
        aging = self.report("/reports/receivables-aging/", APRIL_QUERY)
        row = self.aging_row(aging)
        self.assertEqual(aging["outstanding_cents"], 400000)
        self.assertEqual(row["balance_cents"], 400000)
        # Reported apart, never folded into the earlier as-of reading.
        self.assertEqual(row["applications_after_as_of_cents"], 15000)
        self.assertEqual(row["applications_after_as_of_count"], 1)

    def test_the_accepted_ledger_totals_and_coverage_labels_are_captured(self):
        trial = self.page("/reports/trial-balance/", APRIL_MAY_QUERY)
        self.assertIn("$1050.00", trial.content.decode())
        self.assertIn("Complete", trial.content.decode())

        profit = self.page("/reports/profit-and-loss/", APRIL_MAY_QUERY)
        self.assertIn("$320.00", profit.content.decode())
        self.assertIn("$250.00", profit.content.decode())

        position = self.page("/reports/financial-position/", APRIL_MAY_QUERY)
        self.assertIn("Balanced", position.content.decode())
        self.assertIn("$1250.00", position.content.decode())

        account = self.report(f"/reports/accounts/{bank_code(self)}/", APRIL_QUERY)
        self.assertEqual(account["beginning_balance_cents"], 100000)
        self.assertEqual(account["ending_balance_cents"], 125000)

        # A window the books cover, and a window that reaches into unreviewed
        # May and June: the coverage label changes, the amounts do not.
        self.assertEqual(self.report("/reports/trial-balance/",
                                     APRIL_QUERY)["coverage"]["status_label"],
                         "Complete")
        wider = self.report("/reports/trial-balance/", APRIL_JUNE_QUERY)
        self.assertEqual(wider["coverage"]["status_label"], "Partial")
        self.assertIn("$1050.00", self.page("/reports/trial-balance/",
                                            APRIL_JUNE_QUERY).content.decode())

    def test_reading_the_captured_baseline_writes_nothing(self):
        before = self.ledger_counts()
        for path in REPORT_PAGES:
            self.page(path, APRIL_QUERY)
        self.page("/reports/receivables-aging/", MAY_TEN_QUERY)
        self.assertEqual(self.ledger_counts(), before)


# ---------------------------------------------------------------------------
# Scope selection: readable, explicit, and never silently changed.
# ---------------------------------------------------------------------------


class ReportScopeSelectionTests(LoggedInBookTestBase):
    def page(self, path: str, query: str = ""):
        response = self.client.get(path + (f"?{query}" if query else ""))
        self.assertEqual(response.status_code, 200, f"{path}?{query}")
        return response

    def messages_of(self, response) -> list:
        return [message.message for message in response.context["messages"]]

    def window_of(self, response) -> dict:
        return response.context["report"]["request"]["economic_window"]

    def scope_state(self, response) -> dict:
        return response.context["scope_state"]

    def default_window(self) -> dict:
        plain = self.page("/reports/trial-balance/")
        return self.window_of(plain)

    # --- the two shapes, stated -----------------------------------------------
    def test_a_range_is_named_as_a_range_readable_and_iso(self):
        response = self.page("/reports/trial-balance/", APRIL_QUERY)
        content = response.content.decode()
        self.assertIn("Showing:", content)
        self.assertIn("April 1–30, 2026", content)
        self.assertIn("2026-04-01 through 2026-04-30 inclusive", content)
        self.assertIn("date range (both ends included)", content)
        self.assertNotIn("Your request was not applied", content)
        self.assertEqual(checked_scope_modes(content), ["range"])
        state = self.scope_state(response)
        self.assertEqual(state["mode"], REPORT_MODE_RANGE)
        self.assertIsNone(state["notice"])
        self.assertFalse(state["applied_default"])

    def test_a_cutoff_is_named_as_one_balance_date(self):
        response = self.page("/reports/financial-position/",
                             f"as_of={APRIL_END.isoformat()}")
        content = response.content.decode()
        self.assertIn("April 30, 2026", content)
        self.assertIn("as of 2026-04-30", content)
        self.assertIn("cutoff date (balances and status through this date)",
                      content)
        self.assertIn("Financial position — as of April 30, 2026 (2026-04-30)",
                      content)
        self.assertEqual(checked_scope_modes(content), ["as_of"])
        self.assertEqual(self.scope_state(response)["mode"], REPORT_MODE_AS_OF)

    def test_the_default_scope_is_named_instead_of_left_implied(self):
        response = self.page("/reports/trial-balance/")
        content = response.content.decode()
        self.assertIn("Showing:", content)
        self.assertIn("No dates were supplied", content)
        self.assertNotIn("Your request was not applied", content)
        state = self.scope_state(response)
        self.assertTrue(state["applied_default"])
        self.assertIsNone(state["notice"])
        self.assertIn("Showing this month through today", content)

    def test_month_to_date_including_first_and_last_day(self):
        for today in (datetime.date(2026, 5, 1), datetime.date(2026, 5, 31)):
            with self.subTest(today=today), patch("core.report_views.timezone.localdate", return_value=today):
                for path in ("/reports/", "/reports/trial-balance/"):
                    self.assertEqual(self.window_of(self.page(path)), {
                        "start": "2026-05-01", "end": today.isoformat(), "days": today.day})
                self.assertEqual(self.window_of(self.page("/reports/", APRIL_QUERY))["end"],
                                 "2026-04-30")

    def test_repeated_controls_and_empty_explicit_choices_are_refused(self):
        for query in ("as_of=2026-04-30&as_of=2026-05-10",
                      APRIL_QUERY + "&start=", APRIL_QUERY + "&end=2026-05-10",
                      APRIL_QUERY + "&scope_mode=range&scope_mode=as_of",
                      "scope_mode=as_of", "scope_mode=range"):
            with self.subTest(query=query):
                response = self.page("/reports/trial-balance/", query)
                self.assertContains(response, "Your request was not applied")
                self.assertContains(response, "The figures below use the default dates")
                self.assertEqual(self.window_of(response), self.default_window())

    # --- bookmarks and links keep working --------------------------------------
    def test_an_older_bookmark_url_still_reads_the_window_it_always_read(self):
        ranged = self.page("/reports/trial-balance/", APRIL_QUERY)
        self.assertEqual(self.window_of(ranged),
                         {"start": "2026-04-01", "end": "2026-04-30", "days": 30})
        cutoff = self.page("/reports/trial-balance/",
                           f"as_of={APRIL_END.isoformat()}")
        self.assertEqual(self.window_of(cutoff),
                         {"start": "2026-04-30", "end": "2026-04-30", "days": 1})
        # The drilldown links still carry the plain ISO filter, unchanged.
        content = ranged.content.decode()
        self.assertIn(f"/reports/accounts/{bank_code(self)}/?{in_html(APRIL_QUERY)}",
                      content)

    def test_a_scope_choice_can_confirm_the_dates_without_changing_them(self):
        ranged = self.page("/reports/trial-balance/",
                           f"scope_mode=range&{APRIL_QUERY}")
        self.assertEqual(self.window_of(ranged),
                         {"start": "2026-04-01", "end": "2026-04-30", "days": 30})
        self.assertIsNone(self.scope_state(ranged)["notice"])
        cutoff = self.page("/reports/trial-balance/",
                           f"scope_mode=as_of&as_of={APRIL_END.isoformat()}")
        self.assertEqual(self.window_of(cutoff),
                         {"start": "2026-04-30", "end": "2026-04-30", "days": 1})
        self.assertIsNone(self.scope_state(cutoff)["notice"])

    # --- refused requests are announced, never smuggled -----------------------
    def test_an_as_of_date_beside_a_range_is_refused_and_said(self):
        response = self.page("/reports/trial-balance/",
                             "start=2026-04-01&end=2026-04-30"
                             f"&as_of={MAY_END.isoformat()}")
        self.assertTrue(any("not both" in message
                            for message in self.messages_of(response)),
                        self.messages_of(response))
        content = response.content.decode()
        self.assertIn("Your request was not applied", content)
        self.assertIn("You asked for:", content)
        self.assertIn("start=2026-04-01", content)
        self.assertIn(f"as_of={MAY_END.isoformat()}", content)
        # What is shown is the derived default window, stated as such.
        self.assertEqual(self.window_of(response), self.default_window())
        state = self.scope_state(response)
        self.assertTrue(state["applied_default"])
        self.assertTrue(state["notice"]["reasons"])

    def test_a_scope_choice_that_contradicts_the_dates_is_refused(self):
        response = self.page("/reports/trial-balance/",
                             f"scope_mode=as_of&{APRIL_QUERY}")
        content = response.content.decode()
        self.assertIn("Your request was not applied", content)
        self.assertIn("the scope choice says one cutoff date, but range dates "
                      "were also supplied", content)
        self.assertEqual(self.window_of(response), self.default_window())
        self.assertIn("scope_mode=as_of", content)

    def test_an_unreadable_date_is_shown_back_and_the_default_named(self):
        response = self.page("/reports/trial-balance/",
                             "start=not-a-date&end=2026-05-31")
        self.assertTrue(any("not a YYYY-MM-DD date" in message
                            for message in self.messages_of(response)),
                        self.messages_of(response))
        content = response.content.decode()
        self.assertIn("Your request was not applied", content)
        self.assertIn("start=not-a-date", content)
        self.assertEqual(self.window_of(response), self.default_window())
        # The typo is not silently replaced in the form's own record of the ask.
        self.assertEqual(self.scope_state(response)["asked"]["start"],
                         "not-a-date")

    def test_a_damaged_scope_choice_does_not_change_the_scope_the_dates_name(self):
        response = self.page("/reports/trial-balance/",
                             f"scope_mode=whenever&{APRIL_QUERY}")
        self.assertEqual(self.window_of(response),
                         {"start": "2026-04-01", "end": "2026-04-30", "days": 30})
        state = self.scope_state(response)
        self.assertIsNone(state["notice"])
        self.assertTrue(state["control_notes"])
        content = response.content.decode()
        self.assertIn("is not a scope Books offers", content)
        self.assertNotIn("Your request was not applied", content)

    def test_a_half_supplied_range_is_refused_rather_than_completed(self):
        response = self.page("/reports/trial-balance/", "start=2026-04-01")
        content = response.content.decode()
        self.assertIn("Your request was not applied", content)
        self.assertEqual(self.window_of(response), self.default_window())

    def test_every_report_page_names_the_scope_it_applied(self):
        for path in REPORT_PAGES:
            with self.subTest(path=path):
                content = self.page(path, APRIL_QUERY).content.decode()
                self.assertIn("Showing:", content)
                self.assertIn("April 1–30, 2026", content)
                self.assertIn("2026-04-01 through 2026-04-30 inclusive", content)
                self.assertIn("date range (both ends included)", content)

    def test_the_month_index_names_its_months_readably_and_keeps_the_iso_link(self):
        response = self.page("/reports/months/", APRIL_QUERY)
        content = response.content.decode()
        self.assertIn("Showing:", content)
        self.assertIn("April 2026", content)
        self.assertIn("(2026-04-01)", content)
        self.assertIn("/reports/months/2026-04-01/", content)

    def test_a_refused_scope_still_reads_and_writes_nothing(self):
        before = self.ledger_counts()
        for query in ("start=2026-04-01&end=2026-04-30"
                      f"&as_of={MAY_END.isoformat()}",
                      "start=not-a-date&end=2026-05-31",
                      f"scope_mode=as_of&{APRIL_QUERY}",
                      "start=2026-04-01"):
            self.page("/reports/trial-balance/", query)
            self.page("/reports/receivables-aging/", query)
        self.assertEqual(self.ledger_counts(), before)

    def test_the_readable_scope_never_replaces_the_iso_scope_a_link_carries(self):
        """A comparison or bookmark built from the rendered links still reads
        the same window: the readable label is added, never substituted."""
        index = self.page("/reports/", APRIL_MAY_QUERY).content.decode()
        self.assertIn("/reports/trial-balance/?" + in_html(APRIL_MAY_QUERY), index)
        self.assertIn("/reports/receivables-aging/?" + in_html(APRIL_MAY_QUERY), index)
        carried = self.page("/reports/trial-balance/", APRIL_MAY_QUERY)
        self.assertEqual(self.window_of(carried),
                         {"start": "2026-04-01", "end": "2026-05-31", "days": 61})
        self.assertIn("April 1 – May 31, 2026",
                      carried.content.decode())
        self.assertIn("2026-04-01 through 2026-05-31 inclusive",
                      carried.content.decode())

    def test_a_june_window_reaches_unreviewed_dates_and_says_so(self):
        """Coverage wording survives the new scope statement unchanged."""
        content = self.page("/reports/trial-balance/", APRIL_JUNE_QUERY).content.decode()
        self.assertIn("Partial", content)
        self.assertIn("April 1 – June 30, 2026", content)
        self.assertIn(JUNE_END.isoformat(), content)
