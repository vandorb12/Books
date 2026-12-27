"""Independent M10-005 checks for the calendar read boundary."""
from datetime import date
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from .models import Engagement
from .tests_work_calendar import CalendarBase


class Links(HTMLParser):
    def __init__(self, response):
        super().__init__()
        self.destinations = []
        self.feed(response.content.decode())

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.destinations.append(urlsplit(dict(attrs).get("href", "")))


class CalendarReviewTests(CalendarBase):
    def test_new_year_and_weekend_hours_reconcile_in_both_month_views(self):
        from decimal import Decimal
        from .workweeks import add_adjustment, confirm_week

        week = self.week(self.engagement, date(2025, 12, 29))
        add_adjustment(week, date(2026, 1, 3), "Extra work", Decimal("3.25"))
        confirm_week(week, actor="owner")
        # Unconfirmed time must stay out of both sets of confirmed totals.
        self.week(self.engagement, date(2026, 1, 5))
        for mode in ("worked", "billing"):
            amounts = []
            for month in ("2025-12-31", "2026-01-01"):
                with CaptureQueriesContext(connection) as queries:
                    response = self.cal(view="month", date=month, mode=mode,
                                        client=self.acme.pk, engagement=self.engagement.pk)
                self.assertFalse(any(q["sql"].startswith(("INSERT", "UPDATE", "DELETE"))
                                     for q in queries))
                summary = response.context["summary"]
                amounts.append((summary["worked"], summary["assigned"]))
            self.assertEqual(amounts, [(24, Decimal("43.25")), (Decimal("19.25"), 0)])

    def test_same_day_keeps_confirmed_and_proposed_work_distinct(self):
        other = Engagement.objects.create(client=self.acme, service=self.service,
                                          description="Second", expected_weekly_hours=40)
        monday = date(2026, 4, 6)
        self.week(self.engagement, monday, confirm=True)
        self.week(other, monday)
        page = self.cal(view="week", date=monday)
        cell = page.context["grid"][0]
        self.assertContains(page, 'aria-label="Monday, April 6 — 8 h, +8 h proposed"')
        self.assertEqual(cell["hours"], "8 h")
        self.assertIn("8 h proposed", cell["note"])

    def test_unfiltered_link_stays_unfiltered_after_another_tab_filters(self):
        page = self.cal(view="month", date="2028-02-07")
        week = next(link for link in Links(page).destinations
                    if parse_qs(link.query).get("view") == ["week"])
        self.cal(client=self.acme.pk, engagement=self.engagement.pk)
        returned = self.client.get(week.geturl())
        self.assertIsNone(returned.context["client_id"])
        self.assertIsNone(returned.context["engagement_id"])

    def test_empty_month_reaches_every_date_without_writes(self):
        with CaptureQueriesContext(connection) as queries:
            page = self.cal(view="month", date="2028-02-07")
        self.assertFalse(any(q["sql"].startswith(("UPDATE", "INSERT", "DELETE")) for q in queries))
        dates = {parse_qs(link.query).get("date", [""])[0] for link in Links(page).destinations
                 if link.path == reverse("work_calendar") and parse_qs(link.query).get("view") == ["week"]}
        self.assertLessEqual({f"2028-02-{day:02d}" for day in range(1, 30)}, dates)

    def test_proposed_week_does_not_inflate_worked_hours(self):
        self.week(self.engagement, date(2026, 3, 30), confirm=True)
        self.week(self.engagement, date(2026, 4, 6))
        page = self.cal(view="month", date="2026-04-01")
        summary = page.context["summary"]
        self.assertEqual(summary["worked"], 24)
        self.assertEqual(summary["proposed"], 40)
        self.assertNotContains(page, "billed to this month")

    def test_return_to_original_calendar_even_after_another_tab_browses(self):
        week = self.week(self.engagement, date(2026, 3, 30), confirm=True)
        selection = dict(view="day", date="2026-04-01", client=str(self.acme.pk),
                         engagement=str(self.engagement.pk))
        calendar = self.cal(**selection)
        review = next(link for link in Links(calendar).destinations
                      if link.path == reverse("workweek_detail", args=[week.pk]))
        detail = self.client.get(review.geturl())
        self.cal(view="month", date="2026-05-10")
        back = next(link for link in Links(detail).destinations
                    if link.path == reverse("work_calendar") and link.query)
        self.assertFalse(back.netloc)
        page = self.client.get(back.geturl())
        self.assertEqual(page.context["sel_date"], date(2026, 4, 1))
        self.assertEqual(page.context["view"], "day")
        self.assertEqual(page.context["engagement_id"], self.engagement.pk)

    def test_calendar_range_and_identifiers_are_bounded(self):
        for view in ("week", "month", "day"):
            for day in ("0001-01-01", "9999-12-31"):
                with self.subTest(view=view, day=day):
                    self.assertEqual(self.cal(view=view, date=day).status_code, 200)
        self.assertEqual(self.cal(client="9" * 100, engagement="9" * 100).status_code, 200)
