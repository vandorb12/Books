"""M10-005 read-only Work calendar tests (disposable synthetic books only).

Covers M10_005_TICKET.md "Verification and exclusions": March 30–April 5,
year changes, a 40-hour week plus Saturday hours, unknown days, no rows, two
clients, invalid filters, skipped / reserved / issued / partially paid / paid /
overdue states, no writes on calendar GET, existing deep links, return
navigation and help. Keyboard and narrow-screen checks are template/CSS
structure (real links, native controls, responsive grid) verified in the
browser pass by Codex.
"""

import datetime
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from . import payments
from .finalize import finalize_invoice, mark_submitted
from .invoices import add_allocation, create_draft
from .models import (
    Client, ClientPayment, EffectiveRate, Engagement, FinancialAccount,
    Invoice, InvoiceWorkAllocation, JournalEntry, LegacyCoverage,
    PaymentApplication, PostingRecord, ReminderOccurrence, WeekChangeReceipt,
    WorkAdjustment, WorkWeek, WorkWeekEvent,
)
from .tests_m2_001 import _make_base, _make_owner
from .workweeks import (
    PACIFIC, add_adjustment, confirm_week, skip_week, start_correction,
)

CAL = "work_calendar"


def _monday(d):
    return d - datetime.timedelta(days=d.weekday())


class CalendarBase(TestCase):
    def setUp(self):
        self.business, self.acme, self.service, self.engagement = _make_base()
        self.owner = _make_owner()
        self.client.force_login(self.owner)

    def week(self, engagement, monday, end_offset=6, hours=Decimal("40"),
             confirm=False):
        ww = WorkWeek.objects.create(
            engagement=engagement, service_start_date=monday,
            service_end_date=monday + datetime.timedelta(days=end_offset),
            baseline_hours=hours)
        if confirm:
            confirm_week(ww, actor="owner")
        return ww

    def cal(self, **params):
        from urllib.parse import urlencode
        return self.client.get(f"{reverse(CAL)}?{urlencode(params)}")


class AccessAndLandingTest(CalendarBase):
    def test_anonymous_visit_requires_sign_in(self):
        self.client.logout()
        response = self.client.get(reverse(CAL))
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response["Location"])

    def test_work_nav_link_opens_the_calendar(self):
        response = self.client.get(reverse("home"))
        self.assertContains(response, 'href="/work/calendar/"')

    def test_existing_queue_and_review_urls_stay_valid(self):
        ww = self.week(self.engagement, datetime.date(2026, 9, 14), 4, confirm=True)
        self.assertEqual(self.client.get(reverse("workweek_pending_list")).status_code, 200)
        self.assertEqual(self.client.get(reverse("workweek_unbilled_list")).status_code, 200)
        self.assertEqual(self.client.get(reverse("workweek_detail", args=[ww.pk])).status_code, 200)

    def test_get_only_post_is_refused_without_writes(self):
        before = WorkWeek.objects.count()
        response = self.client.post(reverse(CAL), {"date": "2026-03-30"})
        self.assertEqual(response.status_code, 405)
        self.assertEqual(WorkWeek.objects.count(), before)

    def test_page_help_covers_the_calendar(self):
        self.assertContains(self.cal(view="month"), "Help with work calendar")


class NoWritesOnBrowsingTest(CalendarBase):
    """Browsing a month, week or day never materializes weeks or writes books."""

    def setUp(self):
        super().setUp()
        self.engagement.first_expected_week_start = datetime.date(2026, 9, 7)
        self.engagement.save(update_fields=["first_expected_week_start"])
        self.week(self.engagement, datetime.date(2026, 10, 5), 6, confirm=True)

    def counts(self):
        return {m.__name__: m.objects.count() for m in (
            WorkWeek, WorkAdjustment, WorkWeekEvent, WeekChangeReceipt,
            ReminderOccurrence, Invoice, InvoiceWorkAllocation, ClientPayment,
            PaymentApplication, JournalEntry, PostingRecord)}

    def test_calendar_gets_change_nothing(self):
        before = self.counts()
        week = WorkWeek.objects.first()
        for url in (reverse(CAL),
                    f"{reverse(CAL)}?view=month&date=2026-09-15",
                    f"{reverse(CAL)}?view=week&date=2026-09-16",
                    f"{reverse(CAL)}?view=day&date=2026-09-16",
                    f"{reverse(CAL)}?view=month&date=2026-12-15&client={self.acme.pk}"):
            self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.counts(), before)
        week.refresh_from_db()
        self.assertEqual(week.status, "confirmed")
        self.assertEqual(week.revision, 1)
        self.assertEqual(week.events.count(), 1)


class MonthReadModelTest(CalendarBase):
    """Mar 30–Apr 5 2026: 40 standard hours + 3 Saturday hours = 43 billed
    to April; 16 h of actual activity land in March, 27 h in April."""

    def setUp(self):
        super().setUp()
        self.week_obj = self.week(self.engagement, datetime.date(2026, 3, 30))
        add_adjustment(self.week_obj, datetime.date(2026, 4, 4),
                       "Extra work", Decimal("3"))
        confirm_week(self.week_obj, actor="owner")

    def test_april_sees_27_worked_and_43_billed(self):
        response = self.cal(view="month", date="2026-04-15")
        self.assertContains(response, "27.00 h")
        self.assertContains(response, "43.00 h")
        self.assertContains(response, "Ready to bill")

    def test_march_shows_16_worked_and_names_the_april_billing_month(self):
        response = self.cal(view="month", date="2026-03-15")
        self.assertContains(response, "16.00 h")
        self.assertContains(response, "assigned to April 2026")
        self.assertNotContains(response, "billed to this month")

    def test_week_view_keeps_actual_dates_and_weekend_hours(self):
        response = self.cal(view="week", date="2026-04-02")
        self.assertContains(response, "Mar 30 – Apr 5")
        self.assertContains(response, "43.00 h")
        self.assertContains(response, "2026-04-04")  # the Saturday is a real date
        self.assertContains(response, "3 h")         # compact grid cell
        self.assertContains(response, "0 h")         # Sunday defaults to zero

    def test_day_view_shows_the_saturday_hours(self):
        response = self.cal(view="day", date="2026-04-04")
        self.assertContains(response, "3.00 h")
        self.assertContains(response, "recorded for this day")


class UnknownAndEmptyTest(CalendarBase):
    def test_legacy_weekly_total_is_never_spread_into_days(self):
        self.week(self.engagement, datetime.date(2026, 9, 14), 4, confirm=True)
        response = self.cal(view="week", date="2026-09-16")
        self.assertContains(response, "40.00 h")
        self.assertContains(response, "no daily evidence")
        self.assertContains(response, "40 h wk")
        # The weekly total is never invented as eight-hour day cells.
        self.assertNotContains(response, "8 h")

    def test_legacy_week_does_not_invent_weekend_days(self):
        self.week(self.engagement, datetime.date(2026, 9, 14), 4, confirm=True)
        response = self.cal(view="day", date="2026-09-19")  # the Saturday
        self.assertContains(response, "No hours recorded for this day.")

    def test_empty_month_links_every_date_to_that_week(self):
        response = self.cal(view="month", date="2020-06-15")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No work records in this month.")
        for day in (1, 15, 30):
            self.assertContains(response, f"view=week&amp;date=2020-06-{day:02d}")

    def test_expected_week_without_a_record_is_named_as_a_gap(self):
        self.engagement.first_expected_week_start = datetime.date(2026, 9, 7)
        self.engagement.save(update_fields=["first_expected_week_start"])
        response = self.cal(view="month", date="2026-09-15")
        self.assertContains(response, "Expected · no record")
        self.assertContains(response, "Review queue")
        self.assertEqual(WorkWeek.objects.count(), 0)  # browsing created nothing


class StatusTextTest(CalendarBase):
    def setUp(self):
        super().setUp()
        self.today = datetime.datetime.now(PACIFIC).date()
        self.account = FinancialAccount.objects.create(
            name="Business Checking", account_type="bank", ownership="business")

    def issued_week(self, monday, due_date):
        ww = self.week(self.engagement, monday, 4, confirm=True)
        EffectiveRate.objects.get_or_create(
            engagement=self.engagement, effective_from=datetime.date(2026, 1, 1),
            defaults={"hourly_cents": 10000})
        draft = create_draft(self.acme)
        add_allocation(draft, ww)
        invoice = finalize_invoice(draft, due_date)
        mark_submitted(invoice, "CAL-TEST")
        return ww, invoice

    def received(self, invoice, cents, request_id, on):
        payment = payments.record_payment(self.acme, cents, request_id=request_id)
        payment = payments.confirm_payment(payment, on, self.account, actor="owner")
        payments.apply_payment(
            payment, [{"invoice": invoice, "amount_cents": cents,
                       "effective_date": on}], actor="owner")

    def test_scheduled_proposed_hours_are_named_as_proposed(self):
        self.week(self.engagement, datetime.date(2026, 9, 14), 6)
        response = self.cal(view="week", date="2026-09-16")
        self.assertContains(response, "Scheduled")
        self.assertContains(response, "8 h")
        self.assertContains(response, "proposed — confirm")

    def test_confirmed_free_week_is_ready_to_bill(self):
        self.week(self.engagement, datetime.date(2026, 9, 14), 6, confirm=True)
        response = self.cal(view="week", date="2026-09-16")
        self.assertContains(response, "Ready to bill")
        self.assertNotContains(response, "proposed — confirm")

    def test_correction_in_progress_needs_review(self):
        ww = self.week(self.engagement, datetime.date(2026, 9, 14), 6, confirm=True)
        start_correction(ww, actor="owner", reason="Two hours wrong")
        response = self.cal(view="week", date="2026-09-16")
        self.assertContains(response, "Needs review")

    def test_skipped_week_is_named_skipped(self):
        ww = self.week(self.engagement, datetime.date(2026, 9, 14), 6)
        skip_week(ww, actor="owner", reason="No work")
        response = self.cal(view="week", date="2026-09-16")
        self.assertContains(response, "Skipped")

    def test_draft_hold_is_named_as_a_hold_not_an_invoice(self):
        EffectiveRate.objects.create(engagement=self.engagement,
                                     effective_from=datetime.date(2026, 1, 1),
                                     hourly_cents=10000)
        ww = self.week(self.engagement, datetime.date(2026, 9, 14), 4, confirm=True)
        draft = create_draft(self.acme)
        add_allocation(draft, ww)
        response = self.cal(view="week", date="2026-09-16")
        self.assertContains(response, "Held in a draft")
        self.assertContains(response, reverse("invoice_draft_detail", args=[draft.pk]))

    def test_finalized_unsubmitted_invoice_awaits_submission(self):
        EffectiveRate.objects.create(engagement=self.engagement,
                                     effective_from=datetime.date(2026, 1, 1),
                                     hourly_cents=10000)
        ww = self.week(self.engagement, datetime.date(2026, 9, 14), 4, confirm=True)
        draft = create_draft(self.acme)
        add_allocation(draft, ww)
        finalize_invoice(draft, self.today + datetime.timedelta(days=30))
        response = self.cal(view="week", date="2026-09-16")
        self.assertContains(response, "awaiting submission")

    def test_submitted_unpaid_invoice_is_invoiced(self):
        self.issued_week(datetime.date(2026, 9, 14),
                         self.today + datetime.timedelta(days=30))
        response = self.cal(view="week", date="2026-09-16")
        self.assertContains(response, "Invoiced")

    def test_past_due_invoice_is_overdue(self):
        self.issued_week(datetime.date(2026, 9, 14),
                         self.today - datetime.timedelta(days=10))
        response = self.cal(view="week", date="2026-09-16")
        self.assertContains(response, "Overdue")

    def test_partial_application_is_partially_paid(self):
        _, invoice = self.issued_week(datetime.date(2026, 9, 14),
                                      self.today + datetime.timedelta(days=30))
        self.received(invoice, 100000, "cal-partial", self.today)
        response = self.cal(view="week", date="2026-09-16")
        self.assertContains(response, "Partially paid")

    def test_full_application_is_paid(self):
        _, invoice = self.issued_week(datetime.date(2026, 9, 14),
                                      self.today + datetime.timedelta(days=30))
        self.received(invoice, 400000, "cal-paid", self.today)
        response = self.cal(view="week", date="2026-09-16")
        self.assertContains(response, "Paid")

    def test_reviewed_legacy_coverage_is_named_distinctly(self):
        ww = self.week(self.engagement, datetime.date(2026, 9, 14), 4, confirm=True)
        LegacyCoverage.objects.create(week=ww, is_reviewed=True)
        response = self.cal(view="week", date="2026-09-16")
        self.assertContains(response, "Legacy coverage")
        self.assertNotContains(response, "Invoiced")


class FilterTest(CalendarBase):
    def setUp(self):
        super().setUp()
        self.beta = Client.objects.create(name="Beta LLC")
        self.beta_engagement = Engagement.objects.create(
            client=self.beta, service=self.service,
            description="Helpdesk", expected_weekly_hours=Decimal("20"))
        self.week(self.engagement, datetime.date(2026, 9, 14), 6, confirm=True)
        self.week(self.beta_engagement, datetime.date(2026, 9, 14), 6, confirm=True)

    def test_client_filter_shows_only_that_client(self):
        response = self.cal(view="month", date="2026-09-15", client=self.beta.pk)
        self.assertContains(response, "Beta LLC — Helpdesk")
        # Only Beta's week card carries a status badge.
        self.assertContains(response, "Ready to bill", count=1)

    def test_engagement_filter_narrows_to_one_engagement(self):
        response = self.cal(view="month", date="2026-09-15",
                            engagement=self.beta_engagement.pk)
        self.assertContains(response, "Beta LLC — Helpdesk")
        self.assertContains(response, "Ready to bill", count=1)

    def test_invalid_filters_return_the_page_with_a_notice(self):
        for bad in ("abc", "0", "-3", "999999"):
            response = self.cal(view="month", date="2026-09-15", client=bad)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "client filter")
        response = self.cal(view="month", date="2026-09-15", engagement="not-an-id")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "engagement filter")


class DateAndNavigationTest(CalendarBase):
    def test_invalid_date_falls_back_with_a_plain_notice(self):
        for bad in ("2026-13-99", "not-a-date", "March 30"):
            response = self.cal(view="month", date=bad)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "YYYY-MM-DD")

    def test_invalid_view_falls_back_with_a_notice(self):
        response = self.cal(view="quarter", date="2026-09-15")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Month, Week or Day")

    def test_year_changes_in_month_week_and_day_links(self):
        response = self.cal(view="month", date="2026-12-15")
        self.assertContains(response, "date=2027-01-15")  # next month
        response = self.cal(view="month", date="2027-01-05")
        self.assertContains(response, "date=2026-12-05")  # previous month
        response = self.cal(view="week", date="2026-12-31")
        self.assertContains(response, "date=2027-01-07")  # next week
        response = self.cal(view="day", date="2026-12-31")
        self.assertContains(response, "date=2027-01-01")  # next day

    def test_calendar_edges_do_not_500(self):
        for view in ("month", "week", "day"):
            response = self.cal(view=view, date="9999-12-31")
            self.assertEqual(response.status_code, 200)
            response = self.cal(view=view, date="0001-01-01")
            self.assertEqual(response.status_code, 200)


class ReturnNavigationTest(CalendarBase):
    def setUp(self):
        super().setUp()
        self.week_obj = self.week(self.engagement, datetime.date(2026, 3, 30),
                                  confirm=True)

    def test_calendar_links_to_the_existing_week_review(self):
        response = self.cal(view="month", date="2026-03-15")
        self.assertContains(response, reverse("workweek_detail",
                                              args=[self.week_obj.pk]))

    def test_week_page_links_back_to_the_calendar(self):
        response = self.client.get(reverse("workweek_detail",
                                           args=[self.week_obj.pk]))
        self.assertContains(response, 'href="/work/calendar/"')

    def test_view_and_filters_survive_the_round_trip(self):
        response = self.cal(view="week", date="2026-03-30", client=self.acme.pk)
        self.assertContains(response, 'value="week"')
        # The remembered selection is a small validated cookie, not a
        # redirect target: a later plain visit restores it.
        self.assertIn("books_work_calendar", response.cookies)
        restored = self.client.get(reverse(CAL))
        self.assertContains(restored, 'name="view" value="week"')
        self.assertContains(restored, 'name="date" value="2026-03-30"')
        self.assertContains(restored, 'value="week"')

    def test_remembered_view_is_used_without_query_params(self):
        self.cal(view="day", date="2026-03-31")
        restored = self.client.get(reverse(CAL))
        self.assertContains(restored, 'name="view" value="day"')

    def test_garbage_cookie_falls_back_to_the_month(self):
        self.client.cookies["books_work_calendar"] = "view=totally-bogus&date=nope"
        response = self.client.get(reverse(CAL))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="view" value="month"')


class HolidayAdviceTest(CalendarBase):
    def test_holidays_are_advisory_and_visible(self):
        self.week(self.engagement, datetime.date(2026, 12, 21), 6, confirm=True)
        response = self.cal(view="week", date="2026-12-23")
        self.assertContains(response, "Christmas Day")
        self.assertContains(response, "advice only")
        # Advice never changes the recorded hours.
        self.assertContains(response, "40.00 h")


class ExplicitReturnTest(CalendarBase):
    """The review round trip carries its own explicit params; the cookie only
    serves the plain Work-nav visit, so another tab browsing later cannot
    strand an open review."""

    def setUp(self):
        super().setUp()
        self.week_obj = self.week(self.engagement, datetime.date(2026, 3, 30),
                                  confirm=True)

    def test_review_link_carries_its_own_calendar_return(self):
        page = self.cal(view="day", date="2026-04-01", client=self.acme.pk,
                        engagement=self.engagement.pk)
        self.assertContains(
            page,
            f"{reverse('workweek_detail', args=[self.week_obj.pk])}"
            f"?cal_view=day&amp;cal_date=2026-04-01&amp;cal_client={self.acme.pk}"
            f"&amp;cal_engagement={self.engagement.pk}")

    def test_back_link_restores_the_selection_after_another_browse(self):
        detail = self.client.get(
            reverse("workweek_detail", args=[self.week_obj.pk])
            + f"?cal_view=day&cal_date=2026-04-01&cal_client={self.acme.pk}"
              f"&cal_engagement={self.engagement.pk}")
        self.assertContains(detail,
                            "/work/calendar/?view=day&amp;date=2026-04-01")
        # A different browse afterwards (which rewrites the cookie) does not
        # change what this page's back link restores.
        self.cal(view="month", date="2026-05-10")
        back = self.client.get(
            f"/work/calendar/?view=day&date=2026-04-01"
            f"&client={self.acme.pk}&engagement={self.engagement.pk}")
        self.assertEqual(back.context["view"], "day")
        self.assertEqual(back.context["sel_date"], datetime.date(2026, 4, 1))
        self.assertEqual(back.context["engagement_id"], self.engagement.pk)

    def test_back_link_params_are_validated_not_followed(self):
        # An invalid date falls back to the plain Work-nav link.
        detail = self.client.get(
            reverse("workweek_detail", args=[self.week_obj.pk])
            + "?cal_view=week&cal_date=bogus")
        self.assertContains(detail, 'href="/work/calendar/"')
        # An invalid view falls back to month on the fixed calendar path;
        # nothing external is ever emitted.
        detail = self.client.get(
            reverse("workweek_detail", args=[self.week_obj.pk])
            + "?cal_view=javascript:alert(1)&cal_date=2026-04-01")
        self.assertContains(detail,
                            "/work/calendar/?view=month&amp;date=2026-04-01")


class FilterCompatibilityTest(CalendarBase):
    def setUp(self):
        super().setUp()
        self.beta = Client.objects.create(name="Beta LLC")
        self.beta_engagement = Engagement.objects.create(
            client=self.beta, service=self.service,
            description="Helpdesk", expected_weekly_hours=Decimal("20"))

    def test_switching_client_resets_an_incompatible_engagement(self):
        response = self.cal(view="month", date="2026-09-15",
                            client=self.beta.pk, engagement=self.engagement.pk)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Engagement filter reset")
        self.assertIsNone(response.context["engagement_id"])
        self.assertEqual(response.context["client_id"], self.beta.pk)

    def test_compatible_pair_is_kept(self):
        response = self.cal(view="month", date="2026-09-15",
                            client=self.beta.pk,
                            engagement=self.beta_engagement.pk)
        self.assertEqual(response.context["engagement_id"],
                         self.beta_engagement.pk)
        self.assertNotContains(response, "Engagement filter reset")


class WeekGapTest(CalendarBase):
    """Missing, pending and not-yet-due weeks read differently."""

    def setUp(self):
        super().setUp()
        self.engagement.first_expected_week_start = datetime.date(2026, 9, 7)
        self.engagement.save(update_fields=["first_expected_week_start"])

    def test_future_week_says_not_due_yet(self):
        response = self.cal(view="week", date="2027-12-15")
        self.assertContains(response, "not due for confirmation yet")

    def test_week_before_records_begin_is_named(self):
        response = self.cal(view="week", date="2026-08-10")
        self.assertContains(response, "before the first expected week")

    def test_due_missing_week_is_named_missing(self):
        response = self.cal(view="week", date="2026-09-14")
        self.assertContains(response, "Expected · no record")
        self.assertEqual(WorkWeek.objects.count(), 0)
