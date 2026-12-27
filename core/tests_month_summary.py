"""M10-008 month summary tests (disposable synthetic books only).

Covers M10_008_TICKET.md: the selectable service-date vs billing-cycle
Month totals, the Mar 30–Apr 5 2026 proof (16 March / 27 April worked,
43 April billing), cross-month explanations, separate proposals / missing
weeks / undated history, year change, zero day, holiday, multiple clients,
corrected and partially paid multiweek invoices (balance listed once),
overdue, paid, draft hold and no-write GET. Payment math is reused
unchanged from core.receivables; payments never mark days.
"""

import datetime
from decimal import Decimal

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from . import payments
from .finalize import finalize_invoice, mark_submitted
from .invoices import add_allocation, create_draft
from .models import (
    Client, Engagement, EffectiveRate, FinancialAccount, Invoice,
    InvoiceWorkAllocation, JournalEntry, PaymentApplication, PostingRecord,
    ReminderOccurrence, WorkAdjustment, WorkWeek, WorkWeekEvent,
)
from .tests_work_calendar import CalendarBase
from .workweeks import PACIFIC, add_adjustment, confirm_week, start_correction


class MonthSummaryBase(CalendarBase):
    def issued(self, mondays, due_date, request_id=None, cents=None):
        """One invoice holding every given week — the multiweek case."""
        EffectiveRate.objects.get_or_create(
            engagement=self.engagement, effective_from=datetime.date(2026, 1, 1),
            defaults={"hourly_cents": 10000})
        draft = create_draft(self.acme)
        for monday in mondays:
            add_allocation(draft, self.week(self.engagement, monday,
                                            confirm=True))
        invoice = finalize_invoice(draft, due_date)
        mark_submitted(invoice, "MONTH-TEST")
        if cents is not None:
            account = FinancialAccount.objects.get_or_create(
                name="Business Checking", account_type="bank",
                ownership="business")[0]
            payment = payments.record_payment(self.acme, cents,
                                              request_id=request_id)
            payment = payments.confirm_payment(payment, self.today, account,
                                               actor="owner")
            payments.apply_payment(
                payment, [{"invoice": invoice, "amount_cents": cents,
                           "effective_date": self.today}], actor="owner")
        return invoice


class BillingProofTest(MonthSummaryBase):
    """Mar 30–Apr 5 2026 with three Saturday hours: 16 h March and 27 h
    April service dates, 43 h assigned to the April billing cycle."""

    def setUp(self):
        super().setUp()
        self.today = datetime.datetime.now(PACIFIC).date()
        week = self.week(self.engagement, datetime.date(2026, 3, 30))
        add_adjustment(week, datetime.date(2026, 4, 4), "Extra work",
                       Decimal("3"))
        confirm_week(week, actor="owner")

    def test_april_service_dates_total_27(self):
        page = self.cal(view="month", date="2026-04-15", mode="worked")
        self.assertEqual(page.context["summary"]["worked"], Decimal("27"))
        self.assertContains(page, "27.00 h")

    def test_april_billing_cycle_totals_43(self):
        page = self.cal(view="month", date="2026-04-15", mode="billing")
        self.assertEqual(page.context["summary"]["assigned"], Decimal("43"))
        self.assertContains(page, "43.00 h")

    def test_march_service_dates_total_16_and_explain_the_split(self):
        page = self.cal(view="month", date="2026-03-15", mode="worked")
        self.assertEqual(page.context["summary"]["worked"], Decimal("16"))
        self.assertEqual(page.context["summary"]["assigned"], Decimal(0))
        self.assertContains(page, "April 2026 billing includes 16 h worked in March.")
        self.assertNotContains(page, "billed to this month")

    def test_mode_choice_never_changes_a_number(self):
        worked = self.cal(view="month", date="2026-04-15",
                          mode="worked").context["summary"]
        billing = self.cal(view="month", date="2026-04-15",
                           mode="billing").context["summary"]
        self.assertEqual(worked["worked"], billing["worked"])
        self.assertEqual(worked["assigned"], billing["assigned"])


class ModeSelectionTest(MonthSummaryBase):
    def test_mode_choice_preserves_month_client_and_engagement(self):
        page = self.cal(view="month", date="2026-04-15", client=self.acme.pk,
                        engagement=self.engagement.pk, mode="billing")
        self.assertEqual(page.context["mode"], "billing")
        self.assertEqual(page.context["client_id"], self.acme.pk)
        self.assertEqual(page.context["engagement_id"], self.engagement.pk)
        # Both mode links carry the active month and filters unchanged.
        self.assertContains(
            page, f"view=month&amp;date=2026-04-15&amp;client={self.acme.pk}"
                  f"&amp;engagement={self.engagement.pk}&amp;mode=worked")

    def test_mode_survives_month_navigation_and_the_filter_form(self):
        page = self.cal(view="month", date="2026-12-15", mode="billing")
        self.assertContains(page, "date=2027-01-15")  # year change, mode kept
        self.assertContains(page, "mode=billing")
        self.assertContains(page, 'name="mode" value="billing"')
        restored = self.client.get(reverse("work_calendar"))
        self.assertEqual(restored.context["mode"], "billing")

    def test_invalid_or_garbage_mode_falls_back_to_worked(self):
        page = self.cal(view="month", date="2026-04-15", mode="quarter")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["mode"], "worked")
        self.assertContains(page, "Hours worked or Billing cycle")
        self.client.cookies["books_work_calendar"] = "mode=totally-bogus"
        self.assertEqual(
            self.client.get(reverse("work_calendar")).context["mode"],
            "worked")


class YearChangeAndAttributionTest(MonthSummaryBase):
    """Dec 28 2026 – Jan 3 2027: 32 h land in December, 8 h in January;
    the whole week is assigned once, to the month containing Wednesday."""

    def setUp(self):
        super().setUp()
        self.week(self.engagement, datetime.date(2026, 12, 28), confirm=True)

    def test_december_counts_the_week_once_in_its_billing_cycle(self):
        page = self.cal(view="month", date="2026-12-15", mode="billing")
        self.assertEqual(page.context["summary"]["assigned"], Decimal("40"))
        self.assertEqual(page.context["summary"]["worked"], Decimal("32"))
        self.assertContains(page, "December billing includes 8 h worked in January 2027.")

    def test_january_shows_its_service_hours_without_double_counting(self):
        page = self.cal(view="month", date="2027-01-15", mode="worked")
        self.assertEqual(page.context["summary"]["worked"], Decimal("8"))
        self.assertEqual(page.context["summary"]["assigned"], Decimal(0))
        self.assertContains(page, "December 2026 billing includes 8 h worked in January.")

    def test_holiday_does_not_move_billing_attribution(self):
        self.week(self.engagement, datetime.date(2026, 12, 21), confirm=True)
        page = self.cal(view="month", date="2026-12-15", mode="billing")
        # Christmas Day is inside the week; Wednesday Dec 23 still owns it.
        # The Dec 28 week keeps 8 of its hours on January dates.
        self.assertEqual(page.context["summary"]["assigned"], Decimal("80"))
        self.assertEqual(page.context["summary"]["worked"], Decimal("72"))

    def test_zero_hour_week_is_confirmed_and_adds_nothing(self):
        self.week(self.engagement, datetime.date(2026, 9, 14),
                  hours=Decimal("0"), confirm=True)
        page = self.cal(view="month", date="2026-09-15")
        self.assertContains(page, "Confirmed · no hours")
        self.assertEqual(page.context["summary"]["worked"], Decimal(0))


class UnknownHistoryTest(MonthSummaryBase):
    def setUp(self):
        super().setUp()
        self.engagement.first_expected_week_start = datetime.date(2026, 9, 7)
        self.engagement.save(update_fields=["first_expected_week_start"])
        # Legacy weekly total with no daily facts (Mon–Fri span).
        self.week(self.engagement, datetime.date(2026, 9, 21), 4, confirm=True)
        # Scheduled week: proposed hours only.
        self.week(self.engagement, datetime.date(2026, 9, 14))

    def test_proposals_missing_weeks_and_undated_history_stay_separate(self):
        page = self.cal(view="month", date="2026-09-15")
        summary = page.context["summary"]
        self.assertEqual(summary["worked"], Decimal(0))
        self.assertEqual(summary["proposed"], Decimal("40"))
        self.assertEqual(summary["undated"], Decimal("40"))
        self.assertGreaterEqual(summary["missing"], 1)
        self.assertContains(page, "40.00 h proposed")
        self.assertContains(page, "40.00 h without daily evidence")
        self.assertContains(page, "with no record")

    def test_undated_history_is_never_spread_into_service_days(self):
        page = self.cal(view="month", date="2026-09-15")
        self.assertContains(page, "40 h with no recorded service date.")
        # The legacy week's total is marked on its Monday only; Tuesday
        # through Friday carry no invented eight-hour days.
        cells = {cell["date"]: cell for cell in page.context["grid"]}
        self.assertEqual(cells[datetime.date(2026, 9, 21)]["hours"], "40 h wk")
        for day in range(22, 26):
            self.assertEqual(
                cells[datetime.date(2026, 9, day)]["hours"], "")


class InvoiceStripTest(MonthSummaryBase):
    def setUp(self):
        super().setUp()
        self.today = datetime.datetime.now(PACIFIC).date()

    def test_multiweek_invoice_balance_is_listed_once(self):
        invoice = self.issued([datetime.date(2026, 9, 14),
                               datetime.date(2026, 9, 21)],
                              self.today + datetime.timedelta(days=30),
                              request_id="month-partial", cents=30000)
        page = self.cal(view="month", date="2026-09-15", mode="billing")
        self.assertContains(page, "balance $7,700.00 of $8,000.00", count=1)
        self.assertContains(page, "2 linked weeks in this month")
        self.assertContains(page, "Partially paid")
        self.assertContains(page,
                            reverse("invoice_detail", args=[invoice.pk]))
        # The two week cards link to the same invoice; the strip lists it once.
        self.assertContains(page, "Linked invoice", count=2)

    def test_payment_never_marks_individual_days_paid(self):
        invoice = self.issued([datetime.date(2026, 9, 14),
                               datetime.date(2026, 9, 21)],
                              self.today + datetime.timedelta(days=30))
        before = self.cal(view="month", date="2026-09-15").context["summary"]
        account = FinancialAccount.objects.get_or_create(
            name="Business Checking", account_type="bank",
            ownership="business")[0]
        payment = payments.record_payment(self.acme, 800000,
                                          request_id="month-paid")
        payment = payments.confirm_payment(payment, self.today, account,
                                           actor="owner")
        payments.apply_payment(
            payment, [{"invoice": invoice, "amount_cents": 800000,
                       "effective_date": self.today}], actor="owner")
        page = self.cal(view="month", date="2026-09-15")
        after = page.context["summary"]
        self.assertEqual(before["worked"], after["worked"])
        self.assertEqual(before["assigned"], after["assigned"])
        self.assertContains(page, "Paid — balance $0.00 of $8,000.00")
        self.assertContains(page,
                            "A payment never marks individual days as paid.")

    def test_overdue_invoice_names_the_next_action(self):
        invoice = self.issued([datetime.date(2026, 9, 14)],
                              self.today - datetime.timedelta(days=10))
        page = self.cal(view="month", date="2026-09-15")
        self.assertContains(page, "Overdue — balance $4,000.00 of $4,000.00 "
                                  "(10 days past due)")
        self.assertContains(page, reverse("invoice_detail", args=[invoice.pk]))

    def test_draft_hold_is_named_as_a_hold_not_an_issued_bill(self):
        EffectiveRate.objects.create(engagement=self.engagement,
                                     effective_from=datetime.date(2026, 1, 1),
                                     hourly_cents=10000)
        draft = create_draft(self.acme)
        add_allocation(draft, self.week(self.engagement,
                                        datetime.date(2026, 9, 14),
                                        confirm=True))
        page = self.cal(view="month", date="2026-09-15")
        self.assertContains(page, "Held in a draft — nothing is issued yet.")
        self.assertContains(page, "Open draft")
        self.assertContains(page, "Draft hold")
        self.assertContains(page,
                            reverse("invoice_draft_detail", args=[draft.pk]))
        self.assertNotContains(page, "Open invoice")

    def test_corrected_week_leads_to_the_existing_review_page(self):
        week = self.week(self.engagement, datetime.date(2026, 9, 14),
                         confirm=True)
        start_correction(week, actor="owner", reason="One hour wrong")
        page = self.cal(view="month", date="2026-09-15")
        self.assertContains(page, "Needs review")
        self.assertContains(page,
                            reverse("workweek_detail", args=[week.pk]))

    def test_ready_to_bill_week_leads_to_unbilled_work(self):
        self.week(self.engagement, datetime.date(2026, 9, 14), confirm=True)
        page = self.cal(view="month", date="2026-09-15")
        self.assertContains(page, "Ready to bill")
        self.assertContains(page, reverse("workweek_unbilled_list"))


class MultipleClientsTest(MonthSummaryBase):
    def setUp(self):
        super().setUp()
        self.today = datetime.datetime.now(PACIFIC).date()
        self.beta = Client.objects.create(name="Beta LLC")
        self.beta_engagement = Engagement.objects.create(
            client=self.beta, service=self.service,
            description="Helpdesk", expected_weekly_hours=Decimal("20"))
        self.week(self.engagement, datetime.date(2026, 9, 14), confirm=True)
        self.week(self.beta_engagement, datetime.date(2026, 9, 14),
                  confirm=True)

    def test_client_filter_narrows_the_month_totals(self):
        page = self.cal(view="month", date="2026-09-15", client=self.beta.pk)
        self.assertEqual(page.context["summary"]["assigned"], Decimal("40"))
        self.assertContains(page, "Beta LLC — Helpdesk")
        self.assertContains(page, "Ready to bill", count=1)

    def test_filter_form_and_mode_links_keep_the_client(self):
        page = self.cal(view="month", date="2026-09-15", client=self.beta.pk,
                        mode="billing")
        self.assertContains(page, 'name="mode" value="billing"')
        self.assertContains(page, f"client={self.beta.pk}&amp;mode=worked")


class MonthReadsOnlyTest(MonthSummaryBase):
    def setUp(self):
        super().setUp()
        self.today = datetime.datetime.now(PACIFIC).date()
        self.issued([datetime.date(2026, 9, 14), datetime.date(2026, 9, 21)],
                    self.today + datetime.timedelta(days=30),
                    request_id="month-readonly", cents=10000)

    def counts(self):
        return {m.__name__: m.objects.count() for m in (
            WorkWeek, WorkAdjustment, WorkWeekEvent, ReminderOccurrence,
            Invoice, InvoiceWorkAllocation, PaymentApplication, JournalEntry,
            PostingRecord)}

    def test_month_viewing_writes_nothing_in_either_mode(self):
        before = self.counts()
        for mode in ("worked", "billing"):
            with CaptureQueriesContext(connection) as queries:
                page = self.cal(view="month", date="2026-09-15", mode=mode)
            self.assertEqual(page.status_code, 200)
            self.assertFalse(any(q["sql"].startswith(
                ("UPDATE", "INSERT", "DELETE")) for q in queries))
        self.assertEqual(self.counts(), before)
        for week in WorkWeek.objects.all():
            self.assertEqual(week.status, "confirmed")
            self.assertEqual(week.revision, 1)
        for invoice in Invoice.objects.all():
            self.assertEqual(invoice.status, "submitted")
