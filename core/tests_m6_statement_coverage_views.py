"""M6-005 owner coverage page: tests for the account statement-coverage screen.

The coverage page is the owner-facing half of the accepted
``core.statement_coverage`` read-model handoff. These tests drive the real
page through the test client against periods confirmed through the real
preview/confirmation services and the crafted stored states the read-model
fixtures already stand for, and check that the page:

* requires a signed-in owner — an anonymous visit redirects to login;
* on a plain GET shows the empty date form and judges nothing: no range is
  prefilled from the checkpoint and no coverage is invented;
* with a valid inclusive pair reports the requested dates, the verified
  checkpoint as an anchor only, the verified ranges with their classes, the
  bounded gaps with kind labels and reasons, and the exact day summary —
  including that a reconstructed period and a forward period are shown as
  separate classes and that the earliest/latest dates are bounds that can
  contain a gap;
* shows a stale review as reviewed-but-stale with its reason and a review
  with no saved lineage as unknown, never as verified and never as never
  reviewed;
* warns when two saved verified ranges name the same days;
* refuses missing, malformed and reversed dates with a normal form error and
  shows no coverage — it never widens, fills in or guesses a range;
* is account-scoped: a missing account is a 404, and one account's page
  never counts another account's periods or sources as its coverage;
* refuses a POST with 405 before anything is read;
* escapes stored text so it is never rendered as markup, states plainly that
  source files are not reverified by this view, and writes nothing at all —
  no period, review, snapshot, lineage, evidence, import, movement, period
  impact, opening revision or ledger row changes across valid, invalid,
  foreign-account and anonymous visits.

Synthetic accounts, synthetic PDFs and synthetic statements only, on the
isolated test database and the isolated ``DJANGO_DATA_DIR`` document storage
inherited from the environment. The crafted fixtures stand in for stored
records an accepted confirmation could have produced; the page itself only
reads.
"""

from __future__ import annotations

from datetime import date

from django.contrib.auth.models import User

from core.models import StatementReconciliationReview

from .tests_m6_statement_coverage import (
    ANCHOR,
    APRIL_END,
    APRIL_START,
    CoverageReadModelTestBase,
    MAY_END,
    MAY_START,
)

APRIL_15 = date(2026, 4, 15)
JUNE_END = date(2026, 6, 30)


class CoveragePageTestBase(CoverageReadModelTestBase):
    """The coverage read-model fixtures plus a signed-in synthetic owner."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user("synthetic-owner",
                                             password="synthetic-only")
        self.client.force_login(self.user)

    def page(self, account=None, *, start=None, end=None):
        url = f"/accounts/financial/{(account or self.bank).pk}/coverage/"
        params = {}
        if start is not None:
            params["range_start"] = start
        if end is not None:
            params["range_end"] = end
        if params:
            url += "?" + "&".join(f"{key}={value}" for key, value in params.items())
        return self.client.get(url)


class PageAccessTests(CoveragePageTestBase):
    def test_the_page_requires_a_signed_in_owner(self):
        self.client.logout()
        response = self.page(start=APRIL_START, end=APRIL_END)
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])

    def test_a_plain_get_shows_the_form_and_invents_no_range(self):
        before = self.book_counts()
        response = self.page()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].is_bound is False)
        self.assertNotIn("coverage", response.context)
        self.assertContains(response, "Coverage from (inclusive)")
        self.assertContains(response, "Coverage through (inclusive)")
        self.assertContains(response, "Show coverage (reads only)")
        # Nothing is prefilled from the verified anchor the fixture created.
        self.assertNotContains(response, ANCHOR.isoformat())
        self.assertEqual(self.book_counts(), before)

    def test_a_post_is_refused_before_anything_is_read(self):
        before = self.book_counts()
        response = self.client.post(
            f"/accounts/financial/{self.bank.pk}/coverage/",
            {"range_start": APRIL_START.isoformat(),
             "range_end": APRIL_END.isoformat()})
        self.assertEqual(response.status_code, 405)
        self.assertIn("GET", response["Allow"])
        self.assertEqual(self.book_counts(), before)

    def test_the_reconciliation_page_links_to_coverage(self):
        response = self.client.get(
            f"/accounts/financial/{self.bank.pk}/reconcile/")
        self.assertContains(
            response, f'href="/accounts/financial/{self.bank.pk}/coverage/"')


class VerifiedCoverageTests(CoveragePageTestBase):
    def test_all_reported_ranges_and_gaps_remain_visible(self):
        from core.statement_reconciliation_views import _coverage_context

        self.confirm_period(APRIL_START, APRIL_END)
        coverage = self.read(APRIL_START, JUNE_END)
        coverage["verified_ranges"] *= 101
        coverage["gaps"] *= 101
        context = _coverage_context(coverage)
        self.assertEqual(len(context["verified_ranges"]), 101)
        self.assertEqual(len(context["gaps"]), 101)
        self.assertFalse(context["verified_ranges_truncated"])
        self.assertFalse(context["gaps_truncated"])

    def test_verified_forward_coverage_and_bounded_gaps_are_shown(self):
        period = self.confirm_period(APRIL_START, APRIL_END)
        response = self.page(start=date(2026, 3, 1), end=JUNE_END)
        coverage = response.context["coverage"]
        self.assertEqual(coverage["account"]["id"], self.bank.pk)
        self.assertEqual(coverage["requested_range"]["start"], "2026-03-01")
        self.assertEqual(coverage["requested_range"]["end"], "2026-06-30")
        self.assertEqual(coverage["requested_range"]["days"], 122)

        self.assertEqual(response.context["verified_ranges"], [
            {"start": "2026-04-01", "end": "2026-04-30", "days": 30,
             "coverage_classes": ["verified_forward"],
             "class_labels": ["verified forward"]}])
        self.assertEqual(
            [(gap["start"], gap["end"], gap["kind"], gap["kind_label"])
             for gap in response.context["gaps"]],
            [("2026-03-01", "2026-03-31", "before_verified_checkpoint",
              "on or before the verified checkpoint's closing date"),
             ("2026-05-01", "2026-06-30", "after_reviewed_coverage",
              "after the last reviewed coverage")])
        summary = coverage["day_summary"]
        self.assertEqual((summary["verified_days"],
                          summary["verified_forward_days"]), (30, 30))
        self.assertEqual((summary["unreviewed_days"], summary["gap_count"]),
                         (92, 2))
        self.assertFalse(coverage["claims"]["requested_range_fully_covered"])

        self.assertContains(response, "2026-04-01 → 2026-04-30")
        self.assertContains(response, "verified forward")
        self.assertContains(response, "after the last reviewed coverage")
        self.assertContains(response, "verified coverage stops at 2026-04-30")
        row, = response.context["period_rows"]
        self.assertEqual(row["reconciliation_id"], period.pk)
        self.assertEqual(row["stored_status_label"], "Reconciled")
        self.assertEqual(row["coverage_class_label"], "verified forward")
        self.assertTrue(row["lineage_counts_today"])

    def test_the_opening_anchor_alone_establishes_no_covered_dates(self):
        self.confirm_period(APRIL_START, APRIL_END)
        response = self.page(start=ANCHOR, end=ANCHOR)
        coverage = response.context["coverage"]
        self.assertEqual(coverage["day_summary"]["verified_days"], 0)
        self.assertEqual(coverage["day_summary"]["checkpoint_anchor_days"], 0)
        self.assertFalse(coverage["claims"]["checkpoint_anchor_counted_in_range"])
        self.assertEqual([gap["kind"] for gap in coverage["gaps"]],
                         ["before_verified_checkpoint"])
        self.assertContains(response, "does not itself establish covered dates")
        self.assertContains(response, "anchor only")

    def test_reconstructed_history_and_forward_coverage_are_separate_classes(self):
        self.confirm_period(date(2026, 3, 1), ANCHOR, historical_opening=100000)
        self.confirm_period(APRIL_START, APRIL_END)
        response = self.page(start=date(2026, 3, 1), end=APRIL_END)
        coverage = response.context["coverage"]
        self.assertEqual([row["class_labels"]
                          for row in response.context["verified_ranges"]],
                         [["reconstructed history"], ["verified forward"]])
        self.assertEqual((coverage["day_summary"]["reconstructed_days"],
                          coverage["day_summary"]["verified_forward_days"]),
                         (31, 30))
        self.assertEqual(coverage["day_summary"]["gap_count"], 0)
        self.assertTrue(coverage["claims"]["requested_range_fully_covered"])
        self.assertContains(response, "reconstructed history")
        self.assertContains(response, "never counted as verified forward coverage")

    def test_earliest_and_latest_dates_are_bounds_that_can_contain_gaps(self):
        april = self.craft_period(APRIL_START, APRIL_END, lineage="partial")
        self.craft_period(MAY_START, MAY_END,
                          snapshot_extra={"prior_review": self.bridge_link(april)})
        response = self.page(start=APRIL_START, end=MAY_END)
        coverage = response.context["coverage"]
        self.assertEqual(coverage["claims"]["earliest_verified_forward_date"],
                         "2026-04-01")
        self.assertEqual(coverage["claims"]["latest_verified_forward_date"],
                         "2026-05-31")
        self.assertFalse(coverage["claims"]["requested_range_fully_covered"])
        self.assertEqual([(gap["start"], gap["end"], gap["kind"])
                          for gap in response.context["gaps"]],
                         [("2026-04-16", "2026-04-30",
                           "between_reviewed_coverage")])
        self.assertContains(response, "gaps can sit between them")

    def test_two_verified_ranges_naming_the_same_days_are_warned(self):
        self.craft_period(APRIL_START, APRIL_15)
        self.craft_period(APRIL_START, APRIL_END)
        response = self.page(start=APRIL_START, end=APRIL_END)
        overlaps = response.context["coverage"]["verified_range_overlaps"]
        self.assertEqual(len(overlaps), 1)
        self.assertEqual((overlaps[0]["start"], overlaps[0]["end"],
                          overlaps[0]["days"]),
                         ("2026-04-01", "2026-04-15", 15))
        self.assertContains(response,
                            "named by more than one verified coverage range")
        self.assertContains(response, "never a silent merge")


class StaleAndUnknownTests(CoveragePageTestBase):
    def test_a_stale_review_is_shown_reviewed_but_stale_not_verified(self):
        self.confirm_period(APRIL_START, APRIL_END)
        self.reanchor_root()
        response = self.page(start=APRIL_START, end=APRIL_END)
        coverage = response.context["coverage"]
        self.assertEqual(coverage["day_summary"]["verified_days"], 0)
        self.assertEqual(coverage["day_summary"]["stale_review_days"], 30)
        gap, = response.context["gaps"]
        self.assertEqual(gap["kind"], "stale_review_coverage")
        self.assertEqual(gap["kind_label"], "reviewed but stale")
        self.assertIn("root checkpoint changed", gap["reason"])
        self.assertContains(response, "reviewed but stale")
        self.assertContains(response, "root checkpoint changed")
        row, = response.context["period_rows"]
        self.assertEqual(row["stored_status_label"], "Reconciled")
        self.assertEqual(row["effective_label"],
                         "Reconciled in storage — lineage stale, review needed")
        self.assertFalse(row["lineage_counts_today"])

    def test_a_review_with_no_saved_lineage_is_shown_as_unknown(self):
        self.craft_period(APRIL_START, APRIL_END, lineage="empty")
        response = self.page(start=APRIL_START, end=APRIL_END)
        coverage = response.context["coverage"]
        self.assertEqual(coverage["day_summary"]["verified_days"], 0)
        self.assertEqual(coverage["day_summary"]["unknown_lineage_days"], 30)
        gap, = response.context["gaps"]
        self.assertEqual(gap["kind"], "unknown_lineage")
        self.assertEqual(gap["kind_label"], "unknown saved lineage")
        self.assertContains(response, "unknown saved lineage")
        self.assertContains(response, "preserves no saved evidence lineage")
        self.assertContains(response, "never silently current")

    def test_a_needs_recheck_period_is_shown_as_not_current_coverage(self):
        period = self.confirm_period(APRIL_START, APRIL_END)
        self.move_to_recheck(period)
        response = self.page(start=APRIL_START, end=APRIL_END)
        coverage = response.context["coverage"]
        self.assertEqual(coverage["day_summary"]["verified_days"], 0)
        self.assertEqual(coverage["day_summary"]["stale_review_days"], 30)
        row, = response.context["period_rows"]
        self.assertEqual(row["stored_status_label"],
                         "Needs Recheck (prior review retained)")
        self.assertFalse(row["lineage_counts_today"])
        self.assertContains(response, "Needs Recheck")


class InvalidRangeTests(CoveragePageTestBase):
    def test_a_missing_date_is_a_form_error_and_no_range_is_invented(self):
        before = self.book_counts()
        response = self.page(start=APRIL_START)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].is_bound)
        self.assertIn("range_end", response.context["form"].errors)
        self.assertNotIn("coverage", response.context)
        self.assertContains(response, "This field is required")
        self.assertEqual(self.book_counts(), before)

    def test_a_malformed_date_is_a_form_error_and_no_coverage_is_shown(self):
        before = self.book_counts()
        response = self.page(start="not-a-date", end=APRIL_END)
        self.assertEqual(response.status_code, 200)
        self.assertIn("range_start", response.context["form"].errors)
        self.assertNotIn("coverage", response.context)
        self.assertEqual(self.book_counts(), before)

    def test_a_reversed_range_is_refused_without_guessing_a_fix(self):
        before = self.book_counts()
        response = self.page(start=APRIL_END, end=APRIL_START)
        self.assertEqual(response.status_code, 200)
        self.assertIn("range_end", response.context["form"].errors)
        self.assertNotIn("coverage", response.context)
        self.assertContains(response, "cannot end before it starts")
        self.assertEqual(self.book_counts(), before)

    def test_blank_dates_submit_a_bound_form_with_errors_not_a_default_range(self):
        before = self.book_counts()
        response = self.client.get(
            f"/accounts/financial/{self.bank.pk}/coverage/",
            {"range_start": "", "range_end": ""})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].is_bound)
        self.assertEqual(set(response.context["form"].errors),
                         {"range_start", "range_end"})
        self.assertNotIn("coverage", response.context)
        self.assertEqual(self.book_counts(), before)


class AccountScopeTests(CoveragePageTestBase):
    def test_a_missing_account_is_404(self):
        response = self.client.get("/accounts/financial/999999/coverage/")
        self.assertEqual(response.status_code, 404)

    def test_one_account_never_counts_another_accounts_periods_or_sources(self):
        bank_period = self.confirm_period(APRIL_START, APRIL_END)
        card_period = self.craft_period(APRIL_START, APRIL_END, account=self.card,
                                        lineage="other_account")

        card_response = self.page(self.card, start=APRIL_START, end=APRIL_END)
        card_coverage = card_response.context["coverage"]
        self.assertEqual([row["reconciliation_id"]
                          for row in card_coverage["reviewed_periods"]],
                         [card_period.pk])
        self.assertEqual(card_coverage["day_summary"]["verified_days"], 0)
        self.assertEqual(card_coverage["checkpoint_status"], "absent")
        self.assertContains(card_response,
                            f"not preserved for account {self.card.pk}")
        self.assertContains(card_response, "no opening checkpoint lineage")

        bank_response = self.page(start=APRIL_START, end=APRIL_END)
        self.assertEqual([row["reconciliation_id"]
                          for row in bank_response.context["coverage"]["reviewed_periods"]],
                         [bank_period.pk])
        self.assertEqual(bank_response.context["coverage"]["day_summary"]
                         ["verified_forward_days"], 30)


class HonestyAndNoWritesTests(CoveragePageTestBase):
    def test_the_page_states_that_source_files_are_not_reverified(self):
        self.confirm_period(APRIL_START, APRIL_END)
        response = self.page(start=APRIL_START, end=APRIL_END)
        self.assertFalse(response.context["coverage"]["source_files_reverified"])
        self.assertContains(response, "not re-read, re-opened or re-hashed")
        self.assertContains(response, "file availability and bytes are not")

    def test_stored_text_is_escaped_and_never_rendered_as_markup(self):
        self.bank.name = "Synthetic <script>alert(1)</script>"
        self.bank.save(update_fields=["name"])
        self.confirm_period(APRIL_START, APRIL_END)
        response = self.page(start=APRIL_START, end=APRIL_END)
        content = response.content.decode()
        self.assertIn("Synthetic &lt;script&gt;alert(1)&lt;/script&gt;", content)
        self.assertNotIn("<script>alert(1)", content)

    def test_the_page_writes_nothing_across_valid_invalid_and_foreign_visits(self):
        self.confirm_period(date(2026, 3, 1), ANCHOR, historical_opening=100000)
        self.confirm_period(APRIL_START, APRIL_END)
        may = self.confirm_period(MAY_START, MAY_END)
        self.craft_period(date(2026, 6, 1), JUNE_END, lineage="malformed")
        self.lock(may)
        before_periods, before_reviews, before_evidence = self.stored_facts()
        before_counts = self.book_counts()
        before_review_rows = StatementReconciliationReview.objects.count()

        self.page(start=date(2026, 1, 1), end=JUNE_END)
        self.page(start=APRIL_START, end=APRIL_END)
        self.page(start=APRIL_END, end=APRIL_START)          # reversed
        self.page(start=APRIL_START)                          # missing end
        self.page(start="not-a-date", end=APRIL_END)         # malformed
        self.page()                                           # form only
        self.page(self.card, start=APRIL_START, end=APRIL_END)
        self.client.logout()                                  # anonymous visit
        self.page(start=APRIL_START, end=APRIL_END)
        self.client.force_login(self.user)
        self.client.post(f"/accounts/financial/{self.bank.pk}/coverage/",
                         {"range_start": APRIL_START.isoformat(),
                          "range_end": APRIL_END.isoformat()})

        after_periods, after_reviews, after_evidence = self.stored_facts()
        self.assertEqual(after_periods, before_periods)
        self.assertEqual(after_reviews, before_reviews)
        self.assertEqual(after_evidence, before_evidence)
        self.assertEqual(self.book_counts(), before_counts)
        self.assertEqual(StatementReconciliationReview.objects.count(),
                         before_review_rows)
