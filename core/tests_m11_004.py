"""M11-004 resolution links: 003 issue identities -> filtered existing review
screens with a safe return to the same report.

Controlling documents: ``M11_TICKETS.md`` 004 ("003 issue identities ->
filtered existing review screens with safe return to same report. Explain
evidence-only notices. Verify statement and expense examples. Stale targets
handled. No GET posts, reconciles, applies or clears a warning"), the milestone
boundary ("Change presentation and navigation only. Preserve existing reporting
services, cash basis, exact amounts, coverage, export and as-of semantics"),
``core.report_notices`` (the accepted M11-003 notice identities and reason
codes, unchanged) and ``core.report_links`` (safe local-report return values
and read-only id filters).

What is proved here
-------------------
* a statement gap notice links to the existing account reconcile page with its
  dates prefilled (and to the account coverage page as secondary evidence);
  the statement balance is still typed by the owner and opening a link posts,
  reconciles, applies and changes nothing;
* an unreviewed expense capture notice links to the existing expense queue
  filtered to the named captures, with a safe return to the same report;
* register-row and legacy-invoice identities link to their existing review
  screens filtered to the named records, and never fall back to showing the
  whole page when a filter is stale or unreadable;
* a stale account/record is stated plainly with no misleading link, and a
  stale or malformed filter on a review screen shows an explicit empty/missing
  state with a way back to the report; an id written in non-ASCII digits, or
  larger than the database can compare against a primary key, is refused as
  unreadable rather than silently converted or handed to a query that cannot
  hold it, and the readable ids in the same filter still open;
* only validated local ``/reports/`` destinations are accepted as returns -
  off-site, scheme-relative, dot-segment, backslash, control-character and
  other-app paths are dropped (no open redirect), and a value the URL parser
  itself cannot read, or one that opens with two or more slashes, is refused
  rather than raised or mistaken for a local path;
* evidence-only notices explain that following evidence changes nothing and
  never clears the warning;
* following every generated resolution link and return is GET-only and leaves
  the book's records and the report's warnings unchanged.

Boundary: presentation and navigation only. The fixture is the existing
synthetic accepted M7 book (``LoggedInBookTestBase``); no new report, route,
read model, coverage judgment, amount, export or as-of change, no posting and
no real book.
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlencode, urlsplit

from django.template.loader import render_to_string
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from core import report_links, report_notices
from core.expenses import capture_expense, new_capture_token
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    CURRENCY_USD,
    ClientPayment,
    ExpenseCapture,
    ExpenseCorrection,
    ExpenseRefund,
    ExpenseReview,
    FinancialAccount,
    JournalEntry,
    JournalLine,
    LegacyInvoice,
    PeriodImpact,
    PostingRecord,
    StatementMovement,
    StatementMovementSource,
    StatementReconciliation,
    StatementReconciliationReview,
)
from core.report_coverage import (
    REASON_LEGACY_OUTSIDE_STATEMENT_COVERAGE,
    REASON_UNRESOLVED_REGISTER_ROWS,
    REASON_UNREVIEWED_EXPENSE_CAPTURES,
)
from core.statement_coverage import GAP_STALE_REVIEW

from .tests_m11_001 import APRIL_QUERY
from .tests_m11_003 import synthetic_reason, synthetic_report
from .tests_m7_001 import APRIL_START, JUNE_END, JUNE_START
from .tests_m7_003 import LoggedInBookTestBase

JUNE_QUERY = f"start={JUNE_START.isoformat()}&end={JUNE_END.isoformat()}"
JUNE_REPORT_PATH = f"/reports/trial-balance/?{JUNE_QUERY}"
APRIL_REPORT_PATH = f"/reports/trial-balance/?{APRIL_QUERY}"


def query_of(url: str) -> dict:
    return parse_qs(urlsplit(url).query)


class SafeReportReturnTests(TestCase):
    """The return destination is either a safe in-app Reports URL or dropped."""

    def test_local_report_paths_with_their_own_dates_are_accepted(self):
        for raw in (
                "/reports/",
                "/reports/trial-balance/?start=2026-04-01&end=2026-04-30",
                "/reports/accounts/FA-1/?as_of=2026-05-10",
                "/reports/months/2026-04-01/",
                "/reports?start=2026-04-01&end=2026-04-30"):
            with self.subTest(raw=raw):
                self.assertEqual(report_links.safe_return_value(raw), raw)

    def test_off_site_other_app_and_ambiguous_returns_are_refused(self):
        for raw in (
                "", "   ",
                "https://example.invalid/reports/trial-balance/",
                "//example.invalid/reports/trial-balance/",
                "javascript:alert(1)",
                "http://testserver/reports/trial-balance/",
                "/admin/",
                "/reports-other/",
                "/reports/../admin/",
                "/reports/%2e%2e/admin/",
                "/reports//admin/",
                "/reports/%2F%2Fexample.invalid/",
                "/reports\\admin",
                "/reports/trial-balance/\r\nX-Injected: 1",
                "/reports/trial-balance/" + "?" + "a" * 2100,
                "/reports/trial-balance/%00"):
            with self.subTest(raw=raw):
                self.assertEqual(report_links.safe_return_value(raw), "")

    def test_writing_a_review_link_never_carries_an_unsafe_return(self):
        self.assertEqual(
            report_links.with_return("/expenses/", "https://example.invalid/x"),
            "/expenses/")
        safe = report_links.review_url(
            "expense_capture_list", params={"capture_ids": "7"},
            return_to="/reports/trial-balance/?start=2026-04-01&end=2026-04-30")
        self.assertEqual(query_of(safe)["return_to"],
                         ["/reports/trial-balance/?start=2026-04-01&end=2026-04-30"])
        self.assertEqual(query_of(safe)["capture_ids"], ["7"])

    def test_id_filters_accept_readable_ids_and_refuse_to_guess_at_damage(self):
        from django.test import RequestFactory
        factory = RequestFactory()

        def parse(query):
            return report_links.parse_id_list(
                factory.get("/expenses/?" + query), "capture_ids")

        self.assertEqual(parse("capture_ids=3,1,3&capture_ids=2")["ids"],
                         [3, 1, 2])
        self.assertFalse(parse("capture_ids=3,1&capture_ids=2")["malformed"])
        mixed = parse("capture_ids=3,not-an-id,-2,0")
        self.assertEqual(mixed["ids"], [3])
        self.assertTrue(mixed["malformed"])
        self.assertFalse(mixed["no_valid_ids"])
        empty = parse("capture_ids=")
        self.assertTrue(empty["active"])
        self.assertTrue(empty["no_valid_ids"])
        self.assertFalse(parse("")["active"])

    def test_unreadable_returns_are_refused_and_never_raise(self):
        """A value the URL parser cannot read (an invalid bracketed host or a
        bad port) is an unreadable return, not a failure, and a destination that
        opens with two or more slashes is authority-relative rather than a path
        on this site. Both are dropped; the ordinary local report destinations
        still pass."""
        for raw in (
                "//[::1",
                "//[bad",
                "http://x:bad/reports/",
                "//", "///", "////",
                "///reports/",
                "///reports/trial-balance/?start=2026-04-01&end=2026-04-30",
                "//reports/trial-balance/",
                "//evil.com/reports/",
                "/reports//",
                "/reports/%2f%2fevil.com/",
                "/%2f%2fevil.com/reports/"):
            with self.subTest(raw=raw):
                self.assertEqual(report_links.safe_return_value(raw), "")
        for raw in ("/reports", "/reports/",
                    "/reports/trial-balance/?start=2026-04-01&end=2026-04-30"):
            with self.subTest(raw=raw):
                self.assertEqual(report_links.safe_return_value(raw), raw)

    def test_id_filters_refuse_non_ascii_and_oversized_ids_without_converting_them(
            self):
        """``str.isdigit()`` is true for ``٣``, ``１２`` and ``²``, but only plain
        ASCII digits within the database's integer bound are ids this book can
        look up. The rest are stated as unreadable, never reinterpreted, and no
        oversized number is converted or handed to a query."""
        from django.test import RequestFactory
        factory = RequestFactory()

        def parse(query):
            return report_links.parse_id_list(
                factory.get("/expenses/?" + query), "capture_ids")

        for query in ("capture_ids=\u0663",            # Arabic-Indic three
                      "capture_ids=\u0663\u0663",
                      "capture_ids=\uff11\uff12",      # fullwidth twelve
                      "capture_ids=\u00b2",            # superscript two
                      "capture_ids=12\u0663",
                      "capture_ids=" + "9" * 40,
                      "capture_ids=9223372036854775808",   # past signed 64-bit
                      "capture_ids=99999999999999999999"):
            with self.subTest(query=query):
                parsed = parse(query)
                self.assertTrue(parsed["active"])
                self.assertEqual(parsed["ids"], [])
                self.assertTrue(parsed["malformed"])
                self.assertTrue(parsed["no_valid_ids"])

        # The bound itself is still readable, leading zeros keep their id, and a
        # readable subset survives an unreadable neighbour.
        self.assertEqual(parse("capture_ids=9223372036854775807")["ids"],
                         [2 ** 63 - 1])
        self.assertEqual(parse("capture_ids=007")["ids"], [7])
        mixed = parse("capture_ids=3,9223372036854775808,\u0663,11")
        self.assertEqual(mixed["ids"], [3, 11])
        self.assertTrue(mixed["malformed"])
        self.assertFalse(mixed["no_valid_ids"])
        # The cap on how many ids one filter names still holds.
        capped = parse("capture_ids=" + ",".join(
            str(value) for value in range(1, 502)))
        self.assertEqual(capped["ids"], list(range(1, 501)))
        self.assertTrue(capped["malformed"])

    def test_filtered_pagination_links_keep_both_the_filter_and_the_return(self):
        suffix = report_links.carry_query(
            "movement_ids", [11, 12],
            "/reports/trial-balance/?start=2026-04-01&end=2026-04-30")
        self.assertTrue(suffix.startswith("&"))
        parsed = parse_qs(suffix[1:])
        self.assertEqual(parsed["movement_ids"], ["11,12"])
        self.assertEqual(parsed["return_to"],
                         ["/reports/trial-balance/?start=2026-04-01&end=2026-04-30"])


class ResolutionRenderTests(TestCase):
    """Pure notice rendering: evidence-only explanation and stale targets."""

    def render(self, notices):
        return render_to_string("core/_report_notices.html", {
            "report": {"coverage_scopes": {
                "window": {"start": "2026-04-01", "end": "2026-06-30",
                           "days": 91}}},
            "coverage_notices": notices,
        })

    def test_an_evidence_only_notice_explains_it_never_clears_the_warning(self):
        reason = synthetic_reason(
            kind="future_reader_reason",
            detail="The accepted reader's own reason text.",
            activity_on_uncovered_dates=[
                {"kind": "journal_activity", "date": "2026-05-10",
                 "entry_id": 34}])
        notices = report_notices.coverage_notices(synthetic_report([reason]))
        notice = notices["notices"][0]
        self.assertEqual(notice["resolution"]["mode"], "evidence_only")
        self.assertEqual(notice["resolution"]["url"], "")
        self.assertIn("never clears this warning", notice["resolution"]["note"])
        content = self.render(notices)
        self.assertIn("Evidence only:", content)
        self.assertIn("No specific review action is available for this notice", content)
        self.assertIn("never clears this warning", content)
        self.assertIn("These records are evidence only", content)
        self.assertIn("journal #34", content)
        self.assertNotIn("Open the reconcile page", content)

    def test_a_stale_account_renders_a_plain_statement_and_no_dead_link(self):
        reason = synthetic_reason(kind=GAP_STALE_REVIEW, account_id=999999)
        notices = report_notices.coverage_notices(synthetic_report([reason]))
        resolution = notices["notices"][0]["resolution"]
        self.assertEqual(resolution["mode"], "stale")
        self.assertEqual(resolution["url"], "")
        self.assertIn("no longer in the book", resolution["note"])
        content = self.render(notices)
        self.assertIn("Stale target:", content)
        self.assertIn("nothing was resolved", content)
        self.assertNotIn("/accounts/financial/999999/", content)

    def test_stale_record_targets_are_stated_plainly_with_no_dead_link(self):
        account = FinancialAccount.objects.create(
            name="Synthetic stale-target account",
            account_type=ACCOUNT_TYPE_CHECKING, ownership="business",
            currency=CURRENCY_USD)
        cases = (
            (synthetic_reason(kind=REASON_UNRESOLVED_REGISTER_ROWS,
                              account_id=account.pk, movement_ids=[999999]),
             "None of the register rows"),
            (synthetic_reason(kind=REASON_UNREVIEWED_EXPENSE_CAPTURES,
                              account_id=None, capture_ids=[999999]),
             "None of the expense captures"),
            (synthetic_reason(kind=REASON_LEGACY_OUTSIDE_STATEMENT_COVERAGE,
                              account_id=None, legacy_invoice_ids=[999999]),
             "None of the legacy invoices"),
        )
        for reason, phrase in cases:
            with self.subTest(kind=reason["kind"]):
                notice = report_notices.coverage_notices(
                    synthetic_report([reason]))["notices"][0]
                resolution = notice["resolution"]
                self.assertEqual(resolution["mode"], "stale")
                self.assertEqual(resolution["url"], "")
                self.assertIn(phrase, resolution["note"])
                self.assertIn("nothing was changed", resolution["note"].lower())
                content = self.render({"notices": [notice], "opening": None,
                                       "status_label": "Partial"})
                self.assertIn("Stale target:", content)
                self.assertIn("nothing was changed", content.lower())
                self.assertNotIn("<a ", content)  # no dead or misleading link

    def test_statement_notices_without_a_bounded_range_are_evidence_only(self):
        account = FinancialAccount.objects.create(
            name="Synthetic return account", account_type=ACCOUNT_TYPE_CHECKING,
            ownership="business", currency=CURRENCY_USD)
        missing_account = synthetic_reason(kind=GAP_STALE_REVIEW,
                                           account_id=None)
        notice = report_notices.coverage_notices(
            synthetic_report([missing_account]))["notices"][0]
        self.assertEqual(notice["resolution"]["mode"], "evidence_only")
        for extra in ({"start": "not-a-date"},
                      {"start": "2026-05-01", "end": None},
                      {"start": "2026-05-31", "end": "2026-05-01"}):
            with self.subTest(extra=extra):
                reason = synthetic_reason(
                    kind=GAP_STALE_REVIEW, account_id=account.pk, **extra)
                notice = report_notices.coverage_notices(
                    synthetic_report([reason]))["notices"][0]
                self.assertEqual(notice["resolution"]["mode"], "evidence_only")
                self.assertEqual(notice["resolution"]["url"], "")
                self.assertIn("bounded date range", notice["resolution"]["note"])


class StatementResolutionTests(LoggedInBookTestBase):
    """The statement example: a gap notice opens the existing reconcile and
    coverage screens prefilled from its dates, with a safe report return."""

    def state_counts(self):
        return {
            "entries": JournalEntry.objects.count(),
            "lines": JournalLine.objects.count(),
            "postings": PostingRecord.objects.count(),
            "impacts": PeriodImpact.objects.count(),
            "reconciliations": StatementReconciliation.objects.count(),
            "reviews": StatementReconciliationReview.objects.count(),
            "movements": StatementMovement.objects.count(),
            "movement_sources": StatementMovementSource.objects.count(),
            "captures": ExpenseCapture.objects.count(),
            "expense_reviews": ExpenseReview.objects.count(),
            "expense_corrections": ExpenseCorrection.objects.count(),
            "expense_refunds": ExpenseRefund.objects.count(),
            "legacy": LegacyInvoice.objects.count(),
            "payments": ClientPayment.objects.count(),
        }

    def statement_notice(self, response, account=None):
        account = account or self.bank
        return next(
            notice for notice in response.context["coverage_notices"]["notices"]
            if notice["kind"] in report_notices.STATEMENT_GAP_KINDS
            and notice["account_id"] == account.pk)

    def test_a_statement_gap_opens_reconcile_prefilled_with_safe_return(self):
        before = self.state_counts()
        response = self.client.get(JUNE_REPORT_PATH)
        self.assertEqual(response.status_code, 200)
        notice = self.statement_notice(response)
        self.assertIn(notice["start"], {JUNE_START.isoformat(), "2026-06-01"})
        resolution = notice["resolution"]
        self.assertEqual(resolution["mode"], "review")
        self.assertIn("changes nothing", resolution["note"])

        target_url = resolution["url"]
        parsed = urlsplit(target_url)
        self.assertEqual(parsed.path,
                         reverse("account_reconcile", args=[self.bank.pk]))
        query = parse_qs(parsed.query)
        # Only plain GET filters and the validated report return travel.
        self.assertEqual(set(query), {"period_start", "period_end", "return_to"})
        self.assertEqual(query["period_start"], [notice["start"]])
        self.assertEqual(query["period_end"], [notice["end"]])
        self.assertEqual(query["return_to"], [JUNE_REPORT_PATH])

        target = self.client.get(target_url)
        self.assertEqual(target.status_code, 200)
        self.assertEqual(target.context["return_url"], JUNE_REPORT_PATH)
        self.assertEqual(target.context["reconcile_form"].initial["period_start"],
                         JUNE_START)
        self.assertEqual(target.context["reconcile_form"].initial["period_end"],
                         JUNE_END)
        self.assertNotIn("statement_balance",
                         target.context["reconcile_form"].initial)
        self.assertContains(target, 'data-report-return="1"')
        self.assertContains(target, "Opening this link reconciled, posted and changed nothing.")
        self.assertContains(target, escape(JUNE_REPORT_PATH))
        self.assertContains(target, "statement balance is never prefilled")

        # The return link returns to the same report with the same dates, and
        # the warning is still open there.
        returned = self.client.get(target.context["return_url"])
        self.assertEqual(returned.status_code, 200)
        self.assertEqual(returned.context["report"]["request"]["economic_window"]["start"],
                         JUNE_START.isoformat())
        self.assertEqual(returned.context["report"]["request"]["economic_window"]["end"],
                         JUNE_END.isoformat())
        again = self.statement_notice(returned)
        self.assertEqual((again["kind"], again["start"], again["end"]),
                         (notice["kind"], notice["start"], notice["end"]))
        self.assertEqual(self.state_counts(), before)

    def test_the_secondary_coverage_link_prefills_the_range_and_keeps_return(self):
        before = self.state_counts()
        response = self.client.get(JUNE_REPORT_PATH)
        notice = self.statement_notice(response)
        link = notice["resolution"]["secondary"][0]
        self.assertEqual(link["label"], "See this account's coverage evidence")
        parsed = urlsplit(link["url"])
        self.assertEqual(parsed.path,
                         reverse("account_coverage", args=[self.bank.pk]))
        query = parse_qs(parsed.query)
        self.assertEqual(query["range_start"], [notice["start"]])
        self.assertEqual(query["range_end"], [notice["end"]])
        self.assertEqual(query["return_to"], [JUNE_REPORT_PATH])

        target = self.client.get(link["url"])
        self.assertEqual(target.status_code, 200)
        self.assertEqual(target.context["return_url"], JUNE_REPORT_PATH)
        self.assertTrue(target.context["linked_dates"])
        self.assertEqual(target.context["coverage"]["requested_range"]["start"],
                         notice["start"])
        self.assertEqual(target.context["coverage"]["requested_range"]["end"],
                         notice["end"])
        self.assertContains(target, 'data-report-return="1"')
        self.assertContains(target, "Return to the report with its dates unchanged")
        self.assertContains(target, 'name="return_to"')
        self.assertContains(target, escape(JUNE_REPORT_PATH))

        # Changing the range in the coverage form carries the safe return on.
        changed_url = reverse("account_coverage", args=[self.bank.pk]) + "?" + urlencode({
            "range_start": "2026-05-01", "range_end": "2026-05-31",
            "return_to": JUNE_REPORT_PATH})
        changed = self.client.get(changed_url)
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(changed.context["coverage"]["requested_range"]["start"],
                         "2026-05-01")
        self.assertEqual(changed.context["return_url"], JUNE_REPORT_PATH)
        self.assertContains(changed, escape(JUNE_REPORT_PATH))
        self.assertEqual(self.state_counts(), before)

    def test_unsafe_return_values_are_dropped_by_the_review_screens(self):
        before = self.state_counts()
        for unsafe in ("https://example.invalid/reports/x",
                       "//example.invalid/reports/x",
                       "/admin/", "/reports/../admin/"):
            with self.subTest(unsafe=unsafe):
                query = urlencode({
                    "period_start": JUNE_START.isoformat(),
                    "period_end": JUNE_END.isoformat(),
                    "return_to": unsafe})
                response = self.client.get(
                    reverse("account_reconcile", args=[self.bank.pk]) + "?" + query)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["return_url"], "")
                self.assertNotContains(response, 'data-report-return="1"')
                self.assertNotContains(response, "example.invalid")
                coverage_url = (
                    reverse("account_coverage", args=[self.bank.pk]) + "?" +
                    urlencode({"range_start": JUNE_START.isoformat(),
                               "range_end": JUNE_END.isoformat(),
                               "return_to": unsafe}))
                coverage = self.client.get(coverage_url)
                self.assertEqual(coverage.status_code, 200)
                self.assertEqual(coverage.context["return_url"], "")
                self.assertNotContains(coverage, 'data-report-return="1"')
                self.assertNotContains(coverage, "example.invalid")
        self.assertEqual(self.state_counts(), before)


class ExpenseResolutionTests(LoggedInBookTestBase):
    """The expense example: an unreviewed capture notice opens the existing
    expense queue filtered to the named captures with a safe return."""

    def setUp(self):
        super().setUp()
        self.capture, _created = capture_expense(
            new_capture_token(), APRIL_START, 4200,
            vendor="Synthetic pending supplier",
            business_purpose="Customer equipment",
            funding_account=self.bank)

    def state_counts(self):
        return {
            "entries": JournalEntry.objects.count(),
            "lines": JournalLine.objects.count(),
            "postings": PostingRecord.objects.count(),
            "impacts": PeriodImpact.objects.count(),
            "reconciliations": StatementReconciliation.objects.count(),
            "reviews": StatementReconciliationReview.objects.count(),
            "movements": StatementMovement.objects.count(),
            "movement_sources": StatementMovementSource.objects.count(),
            "captures": ExpenseCapture.objects.count(),
            "expense_reviews": ExpenseReview.objects.count(),
            "expense_corrections": ExpenseCorrection.objects.count(),
            "expense_refunds": ExpenseRefund.objects.count(),
            "legacy": LegacyInvoice.objects.count(),
            "payments": ClientPayment.objects.count(),
        }

    def expense_notice(self, response):
        return next(
            notice for notice in response.context["coverage_notices"]["notices"]
            if notice["kind"] == REASON_UNREVIEWED_EXPENSE_CAPTURES)

    def test_an_unreviewed_capture_opens_the_filtered_expense_queue(self):
        before = self.state_counts()
        response = self.client.get(APRIL_REPORT_PATH)
        self.assertEqual(response.status_code, 200)
        notice = self.expense_notice(response)
        self.assertIn(self.capture.pk, notice["identity"]["capture_ids"])
        resolution = notice["resolution"]
        self.assertEqual(resolution["mode"], "review")
        self.assertIn(self.capture.pk, [int(x) for x in
                     parse_qs(urlsplit(resolution["url"]).query)["capture_ids"][0].split(",")])
        parsed = urlsplit(resolution["url"])
        self.assertEqual(parsed.path, reverse("expense_capture_list"))
        query = parse_qs(parsed.query)
        self.assertEqual(set(query), {"capture_ids", "return_to"})
        self.assertEqual(query["return_to"], [APRIL_REPORT_PATH])

        target = self.client.get(resolution["url"])
        self.assertEqual(target.status_code, 200)
        self.assertTrue(target.context["filter_state"]["active"])
        self.assertEqual(target.context["filter_state"]["matched_count"], 1)
        self.assertEqual(target.context["filter_state"]["missing_count"], 0)
        self.assertEqual(target.context["total_count"], 1)
        self.assertEqual([row["capture"].pk for row in target.context["rows"]],
                         [self.capture.pk])
        self.assertEqual(target.context["all_total_count"],
                         ExpenseCapture.objects.count())
        self.assertGreater(target.context["all_total_count"], 1)
        self.assertContains(target, "Synthetic pending supplier")
        self.assertContains(target, "Showing only the expense captures named by the report notice.")
        self.assertContains(target, "Opening this filtered view changed nothing")
        self.assertContains(target, escape(APRIL_REPORT_PATH))

        # Unfiltered queue is unchanged.
        plain = self.client.get(reverse("expense_capture_list"))
        self.assertEqual(plain.context["total_count"], ExpenseCapture.objects.count())
        self.assertFalse(plain.context["filter_state"]["active"])

        # Returning to the report keeps its dates and the same open warning.
        returned = self.client.get(target.context["filter_state"]["return_url"])
        self.assertEqual(returned.status_code, 200)
        self.assertIn(self.capture.pk,
                      self.expense_notice(returned)["identity"]["capture_ids"])
        self.assertEqual(self.state_counts(), before)

    def test_stale_or_malformed_capture_filters_show_an_explicit_empty_state(self):
        before = self.state_counts()
        stale = self.client.get(
            reverse("expense_capture_list") + "?" + urlencode({
                "capture_ids": str(self.capture.pk + 999999),
                "return_to": APRIL_REPORT_PATH}))
        self.assertEqual(stale.status_code, 200)
        state = stale.context["filter_state"]
        self.assertTrue(state["active"])
        self.assertEqual(state["matched_count"], 0)
        self.assertEqual(state["missing_ids"], [self.capture.pk + 999999])
        self.assertEqual(stale.context["rows"], [])
        self.assertContains(stale, "not recorded now")
        self.assertContains(stale, "No expense capture named by the report notice is present")
        self.assertContains(stale, "Return to the report", status_code=200)
        self.assertNotContains(stale, "Synthetic pending supplier")

        partial = self.client.get(
            reverse("expense_capture_list") + "?" + urlencode({
                "capture_ids": f"{self.capture.pk},{self.capture.pk + 999999}",
                "return_to": APRIL_REPORT_PATH}))
        self.assertEqual([row["capture"].pk for row in partial.context["rows"]],
                         [self.capture.pk])
        self.assertEqual(partial.context["filter_state"]["missing_ids"],
                         [self.capture.pk + 999999])
        self.assertContains(partial, "1 named capture(s)")

        malformed = self.client.get(
            reverse("expense_capture_list") + "?" + urlencode({
                "capture_ids": f"{self.capture.pk},bad",
                "return_to": APRIL_REPORT_PATH}))
        self.assertTrue(malformed.context["filter_state"]["malformed"])
        self.assertEqual([row["capture"].pk for row in malformed.context["rows"]],
                         [self.capture.pk])
        self.assertContains(malformed, "unreadable")

        no_valid = self.client.get(
            reverse("expense_capture_list") + "?" + urlencode({
                "capture_ids": "bad", "return_to": APRIL_REPORT_PATH}))
        self.assertTrue(no_valid.context["filter_state"]["no_valid_ids"])
        self.assertEqual(no_valid.context["rows"], [])
        self.assertContains(no_valid, "did not name any readable capture id")
        self.assertEqual(self.state_counts(), before)

    def test_partly_missing_capture_ids_still_open_the_present_ones_with_a_note(self):
        reason = synthetic_reason(
            kind=REASON_UNREVIEWED_EXPENSE_CAPTURES, account_id=None,
            capture_ids=[self.capture.pk, 999999])
        notice = report_notices.coverage_notices(
            synthetic_report([reason]))["notices"][0]
        resolution = notice["resolution"]
        self.assertEqual(resolution["mode"], "review")
        self.assertIn("1 named expense capture(s) (999999) no longer exist",
                      resolution["note"])
        parsed = urlsplit(resolution["url"])
        self.assertEqual(parsed.path, reverse("expense_capture_list"))
        self.assertEqual(parse_qs(parsed.query)["capture_ids"],
                         [str(self.capture.pk)])

    def test_an_unsafe_return_is_dropped_from_the_filtered_expense_queue(self):
        before = self.state_counts()
        response = self.client.get(
            reverse("expense_capture_list") + "?" + urlencode({
                "capture_ids": str(self.capture.pk),
                "return_to": "//example.invalid/reports/trial-balance/"}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["filter_state"]["return_url"], "")
        self.assertNotContains(response, "example.invalid")
        self.assertNotContains(response, "Return to the report with its dates unchanged")
        self.assertEqual([row["capture"].pk for row in response.context["rows"]],
                         [self.capture.pk])
        self.assertEqual(self.state_counts(), before)


class RegisterAndLegacyResolutionTests(LoggedInBookTestBase):
    """The remaining identities: register movement rows and legacy invoices."""

    def state_counts(self):
        return {
            "entries": JournalEntry.objects.count(),
            "lines": JournalLine.objects.count(),
            "postings": PostingRecord.objects.count(),
            "impacts": PeriodImpact.objects.count(),
            "reconciliations": StatementReconciliation.objects.count(),
            "reviews": StatementReconciliationReview.objects.count(),
            "movements": StatementMovement.objects.count(),
            "movement_sources": StatementMovementSource.objects.count(),
            "captures": ExpenseCapture.objects.count(),
            "expense_reviews": ExpenseReview.objects.count(),
            "expense_corrections": ExpenseCorrection.objects.count(),
            "expense_refunds": ExpenseRefund.objects.count(),
            "legacy": LegacyInvoice.objects.count(),
            "payments": ClientPayment.objects.count(),
        }

    def test_an_unresolved_row_notice_opens_only_the_named_register_rows(self):
        named = self.movement(
            self.bank, -1500, on=APRIL_START, description="Synthetic named row")
        other = self.movement(
            self.bank, -2000, on=JUNE_START,
            description="Synthetic other row")
        before = self.state_counts()
        report_path = f"/reports/trial-balance/?{APRIL_QUERY}"
        response = self.client.get(report_path)
        notice = next(
            notice for notice in response.context["coverage_notices"]["notices"]
            if notice["kind"] == REASON_UNRESOLVED_REGISTER_ROWS
            and notice["account_id"] == self.bank.pk)
        self.assertEqual(notice["identity"]["movement_ids"], [named.pk])
        resolution = notice["resolution"]
        self.assertEqual(resolution["mode"], "review")
        parsed = urlsplit(resolution["url"])
        self.assertEqual(parsed.path,
                         reverse("account_register", args=[self.bank.pk]))
        query = parse_qs(parsed.query)
        self.assertEqual(query, {"movement_ids": [str(named.pk)],
                                 "return_to": [report_path]})

        target = self.client.get(resolution["url"])
        self.assertEqual(target.status_code, 200)
        self.assertTrue(target.context["filter_state"]["active"])
        self.assertEqual(target.context["filter_state"]["matched_count"], 1)
        self.assertEqual([row["movement_id"] for row in target.context["movements"]],
                         [named.pk])
        self.assertNotIn(other.pk,
                         [row["movement_id"] for row in target.context["movements"]])
        self.assertContains(target, "Showing only the register rows named by the report notice.")
        self.assertContains(target, "Opening this filtered view changed nothing")
        self.assertContains(target, escape(report_path))
        self.assertEqual(self.state_counts(), before)

    def test_stale_or_unreadable_register_filters_never_show_the_whole_register(self):
        named = self.movement(
            self.bank, -1500, on=APRIL_START, description="Synthetic named row")
        before = self.state_counts()
        stale = self.client.get(
            reverse("account_register", args=[self.bank.pk]) + "?" + urlencode({
                "movement_ids": str(named.pk + 999999),
                "return_to": APRIL_REPORT_PATH}))
        self.assertEqual(stale.status_code, 200)
        self.assertEqual(stale.context["filter_state"]["matched_count"], 0)
        self.assertEqual(stale.context["movements"], [])
        self.assertContains(stale, "No matching register row is present")
        no_valid = self.client.get(
            reverse("account_register", args=[self.bank.pk]) + "?" + urlencode({
                "movement_ids": "not-an-id", "return_to": APRIL_REPORT_PATH}))
        self.assertTrue(no_valid.context["filter_state"]["no_valid_ids"])
        self.assertEqual(no_valid.context["movements"], [])
        self.assertEqual(self.state_counts(), before)

    def test_legacy_notice_opens_only_the_named_invoices(self):
        first = LegacyInvoice.objects.create(
            client=self.customer, original_id="LEG-M11-004-A",
            evidence_source="Synthetic prior archive")
        second = LegacyInvoice.objects.create(
            client=self.customer, original_id="LEG-M11-004-B",
            evidence_source="Synthetic prior archive")
        reviewed = LegacyInvoice.objects.create(
            client=self.customer, original_id="LEG-M11-004-REVIEWED",
            evidence_source="Synthetic prior archive",
            reviewed_at=timezone.now(), reviewer="owner",
            payment_history_unknown=False)
        before = self.state_counts()
        response = self.client.get(APRIL_REPORT_PATH)
        notice = next(
            notice for notice in response.context["coverage_notices"]["notices"]
            if notice["kind"] == REASON_LEGACY_OUTSIDE_STATEMENT_COVERAGE)
        self.assertEqual(notice["identity"]["legacy_invoice_ids"],
                         [first.pk, second.pk])
        resolution = notice["resolution"]
        self.assertEqual(resolution["mode"], "review")
        parsed = urlsplit(resolution["url"])
        self.assertEqual(parsed.path, reverse("legacy_list"))
        query = parse_qs(parsed.query)
        self.assertEqual(query["return_to"], [APRIL_REPORT_PATH])

        target = self.client.get(resolution["url"])
        self.assertEqual(target.status_code, 200)
        self.assertEqual(target.context["filter_state"]["matched_count"], 2)
        self.assertEqual(target.context["total_count"], 3)
        self.assertEqual(sorted(target.context["archives"].values_list("pk", flat=True)),
                         sorted([first.pk, second.pk]))
        self.assertNotContains(target, "LEG-M11-004-REVIEWED")
        self.assertContains(target, "LEG-M11-004-A")
        self.assertContains(target, "LEG-M11-004-B")
        self.assertContains(target, "Opening this filtered view changed nothing")
        self.assertContains(target, escape(APRIL_REPORT_PATH))

        plain = self.client.get(reverse("legacy_list"))
        self.assertEqual(plain.context["total_count"], 3)
        self.assertFalse(plain.context["filter_state"]["active"])
        self.assertContains(plain, "LEG-M11-004-REVIEWED")
        self.assertEqual(self.state_counts(), before)

    def test_stale_legacy_filter_shows_no_invoice_and_a_safe_return(self):
        before = self.state_counts()
        stale_id = LegacyInvoice.objects.count() + 5000
        response = self.client.get(
            reverse("legacy_list") + "?" + urlencode({
                "invoice_ids": str(stale_id),
                "return_to": APRIL_REPORT_PATH}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["filter_state"]["matched_count"], 0)
        self.assertEqual(list(response.context["archives"]), [])
        self.assertContains(response, "No legacy invoice named by the report notice is present")
        self.assertContains(response, "not recorded now")
        self.assertContains(response, "Return to the report")
        unsafe = self.client.get(
            reverse("legacy_list") + "?" + urlencode({
                "invoice_ids": str(stale_id),
                "return_to": "https://example.invalid/reports/"}))
        self.assertEqual(unsafe.status_code, 200)
        self.assertEqual(unsafe.context["filter_state"]["return_url"], "")
        self.assertNotContains(unsafe, "example.invalid")
        self.assertEqual(self.state_counts(), before)

    def test_oversized_or_non_ascii_ids_show_the_unreadable_state_not_a_failure(
            self):
        """An id the database cannot compare against a primary key, or one
        written in non-ASCII digits, must not turn a review screen into an error
        page or a whole-page listing. Each screen states the unreadable filter,
        shows nothing, and keeps its way back to the report; a readable id
        alongside an unreadable one still opens only its own row."""
        named = self.movement(
            self.bank, -1500, on=APRIL_START, description="Synthetic named row")
        before = self.state_counts()
        unreadable = ("9223372036854775808", "9" * 40, "\u0663", "\u00b2")
        screens = (
            ("movement_ids", reverse("account_register", args=[self.bank.pk]),
             "movements"),
            ("invoice_ids", reverse("legacy_list"), "archives"),
            ("capture_ids", reverse("expense_capture_list"), "rows"),
        )
        for param, path, rows_key in screens:
            for token in unreadable:
                with self.subTest(param=param, token=token):
                    response = self.client.get(path + "?" + urlencode({
                        param: token, "return_to": APRIL_REPORT_PATH}))
                    self.assertEqual(response.status_code, 200)
                    state = response.context["filter_state"]
                    self.assertTrue(state["active"])
                    self.assertEqual(state["ids"], [])
                    self.assertTrue(state["malformed"])
                    self.assertTrue(state["no_valid_ids"])
                    self.assertEqual(list(response.context[rows_key]), [])
                    self.assertContains(response, "unreadable")
                    self.assertContains(response, "Return to the report")

        mixed = self.client.get(
            reverse("account_register", args=[self.bank.pk]) + "?" + urlencode({
                "movement_ids": f"{named.pk},9223372036854775808",
                "return_to": APRIL_REPORT_PATH}))
        self.assertEqual(mixed.status_code, 200)
        self.assertEqual([row["movement_id"] for row in mixed.context["movements"]],
                         [named.pk])
        state = mixed.context["filter_state"]
        self.assertEqual(state["ids"], [named.pk])
        self.assertEqual(state["missing_ids"], [])
        self.assertTrue(state["malformed"])
        self.assertEqual(self.state_counts(), before)
