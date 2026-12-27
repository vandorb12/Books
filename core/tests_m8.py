"""Synthetic Books automation checks."""
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

from django.test import Client as Browser
from django.test import TestCase

from . import tests_m7_003 as fixtures
from . import tests_m7_006 as parity
from . import workweeks
from .invoices import abandon_draft, add_allocation, create_draft
from .models import ReminderDecision, ReminderOccurrence, ReminderRun, WorkWeek
from .overview import overview_groups
from .reminders import dashboard, decide, scan
from .tests_m2_001 import _make_base
from .workweeks import (PACIFIC, confirmation_due, latest_due_week,
                        materialize_eligible_weeks, pending_sources)


class ScheduleTests(TestCase):
    def setUp(self):
        self.biz, self.customer, _, self.eng = _make_base()
        self.eng.first_expected_week_start = date(2026, 9, 28)
        self.eng.save()

    def test_threshold_and_materialization_agree(self):
        for monday in [date(2026, 3, 2), date(2026, 3, 9),
                       date(2026, 10, 26), date(2026, 11, 2)]:
            fri = monday + timedelta(days=4)
            at = datetime.combine(fri, time(18), PACIFIC)
            self.assertEqual(confirmation_due(self.biz, monday), at)
            self.assertLess(latest_due_week(self.biz, at-timedelta(minutes=1)), monday)
            self.assertEqual(latest_due_week(self.biz, at), monday)
        now = datetime(2026, 10, 2, 18, tzinfo=PACIFIC)
        self.assertFalse(list(pending_sources(now-timedelta(minutes=1))))
        self.assertEqual(len(list(pending_sources(now))), 1)
        self.assertFalse(WorkWeek.objects.exists())
        materialize_eligible_weeks(self.eng, now)
        self.assertEqual(len(list(pending_sources(now+timedelta(days=1)))), 1)
        self.eng.is_active = False
        self.eng.save()
        self.assertEqual(len(list(pending_sources(now+timedelta(days=28)))), 1)

    def test_sunday_gap_and_fold(self):
        self.biz.confirmation_weekday = "sun"
        self.biz.confirmation_time = time(2, 30)
        self.assertEqual(confirmation_due(self.biz, date(2026, 3, 2)),
                         datetime(2026, 3, 8, 10, tzinfo=timezone.utc))
        self.biz.confirmation_time = time(1, 30)
        self.assertEqual(confirmation_due(self.biz, date(2026, 10, 26)),
                         datetime(2026, 11, 1, 8, 30, tzinfo=timezone.utc))

    def test_prior_due_weeks_survive_change_and_long_outage(self):
        now = datetime(2026, 10, 2, 18, tzinfo=PACIFIC)
        self.biz.confirmation_due_through = latest_due_week(self.biz, now)
        self.biz.confirmation_weekday = "mon"
        self.biz.save()
        self.assertEqual(len(list(pending_sources(now))), 1)
        self.assertEqual(confirmation_due(self.biz, date(2026, 9, 28)),
                         datetime(2026, 10, 5, 18, tzinfo=PACIFIC))
        self.assertEqual(len(list(pending_sources(now+timedelta(weeks=525)))), 525)


class BillingTests(fixtures.LoggedInBookTestBase):
    def test_draft_and_free_work_survive_refresh_then_release(self):
        weeks = [self.unbilled_week] + [
            self._confirmed_week(date(2026, 4, 20) + timedelta(weeks=i)) for i in range(3)]
        weeks[1].baseline_hours = 32
        weeks[1].save()
        draft = create_draft(self.billing_client)
        for week in weeks[:3]:
            add_allocation(draft, week)
        before = self.ledger_counts()
        for _ in range(2):
            page = self.client.get("/")
            self.assertContains(page, "112.00 h reserved", count=1)
            self.assertContains(page, "40.00 h available", count=1)
            self.assertContains(page, "Choose first week")
            self.assertEqual([i["kind"] for i in dict(page.context["groups"])["Billing"]],
                             ["draft", "bill"])
        self.assertEqual(self.ledger_counts(), before)
        abandon_draft(draft)
        page = self.client.get("/")
        self.assertContains(page, "152.00 h available")
        self.assertNotContains(page, "Continue draft")

    def test_unsubmitted_has_one_submission_link(self):
        inv = fixtures.finalize_invoice(self.make_draft(), date(2026, 4, 28))
        items = dict(overview_groups(datetime.now(timezone.utc)))["Billing"]
        self.assertEqual([i["key"] for i in items], [f"submit:{inv.pk}"])

    def make_draft(self):
        draft = create_draft(self.billing_client)
        add_allocation(draft, self.unbilled_week)
        return draft


class ReminderTests(fixtures.LoggedInBookTestBase):
    now = datetime(2026, 5, 5, 10, tzinfo=PACIFIC)

    def test_repeat_runs_and_missed_cycles(self):
        before = self.ledger_counts()
        scan(self.now)
        ids = list(ReminderOccurrence.objects.values_list("pk", flat=True))
        self.assertTrue(ids)
        scan(self.now)
        self.assertEqual(ids, list(ReminderOccurrence.objects.values_list("pk", flat=True)))
        scan(self.now + timedelta(weeks=4))
        scan(self.now)
        self.assertEqual(ReminderOccurrence.objects.filter(source__startswith="bill:").count(), 2)
        self.assertEqual(self.ledger_counts(), before)

    def test_snooze_replay_undo_and_stale_source(self):
        def first():
            return dict(dashboard(self.now)["groups"])["Billing"][0]
        a, b = first(), first()
        self.assertTrue(decide(a["token"], self.now))
        self.assertTrue(decide(a["token"], self.now))
        self.assertFalse(decide(b["token"], self.now))
        self.assertEqual(ReminderDecision.objects.count(), 1)
        quiet = first()
        self.assertFalse(quiet["emphasis"])
        self.assertEqual(quiet["quiet_until"].astimezone(PACIFIC).hour, 9)
        self.assertTrue(decide(quiet["token"], self.now))
        self.assertTrue(first()["emphasis"])
        stale = first()
        add_allocation(create_draft(self.billing_client), self.unbilled_week)
        self.assertFalse(decide(stale["token"], self.now))
        self.assertTrue(first()["emphasis"])

    def test_failed_run_retries_without_marking_success(self):
        with patch("core.reminders.overview_groups", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                scan(self.now)
        self.assertTrue(ReminderRun.objects.get().failed)
        scan(self.now)
        self.assertEqual(ReminderRun.objects.filter(finished__isnull=False).count(), 1)

    def test_permission_and_csrf(self):
        self.assertEqual(Browser().post("/reminders/change/").status_code, 302)
        browser = Browser(enforce_csrf_checks=True)
        browser.force_login(self.owner)
        self.assertEqual(browser.post("/reminders/change/").status_code, 403)
        self.assertEqual(browser.get("/reminders/change/").status_code, 405)
        self.assertEqual(browser.get("/reminders/").status_code, 200)
        self.assertFalse(ReminderDecision.objects.exists())


class CollectionTests(fixtures.LoggedInBookTestBase):
    received_payment = fixtures.DatedAgingBookTests.received_payment
    applied_payment = fixtures.DatedAgingBookTests.applied_payment

    def collections(self, day):
        return dict(overview_groups(datetime.combine(day, time(12), PACIFIC)))["Collections"]

    def test_exact_balance_through_settlement_and_reversal(self):
        due = date(2026, 4, 25)
        self.assertFalse(self.collections(due)[0]["highlight"])
        self.assertTrue(self.collections(due + timedelta(days=1))[0]["highlight"])
        self.applied_payment(self.invoice, 40000, due, due, "partial")
        self.assertEqual(self.collections(due)[0]["balance_cents"], 360000)
        may = date(2026, 5, 2)
        _, application = self.applied_payment(self.invoice, 360000, may, may, "settled")
        self.assertFalse(self.collections(may))
        april = fixtures.mr.month_close_readiness(date(2026, 4, 1))
        self.assertEqual(next(i["outstanding_cents"] for i in april["followups"]
                              if i["kind"] == "unpaid_invoices"), 360000)
        fixtures.reverse_application(application, "Wrong invoice", actor="owner")
        self.assertEqual(self.collections(may)[0]["balance_cents"], 360000)


    def test_funded_replacement_gets_one_correction_action(self):
        from . import tests_m3_004 as funded
        day = date(2026, 4, 20)
        self.applied_payment(self.invoice, 40000, day, day, "partial")
        self.invoice.refresh_from_db()
        funded.record_retraction(self.invoice, datetime(2026, 4, 26, tzinfo=timezone.utc), "BILL-RETRACT")
        proposal = funded.funded_corrections.propose_funded_correction(
            self.invoice, mode=funded.FUNDED_CORRECTION_MODE_REPLACEMENT,
            reason="Correct hours", actor="owner", due_date=date(2026, 5, 15),
            request_id="m8-replacement")
        groups = dict(overview_groups(datetime.now(timezone.utc)))
        self.assertFalse(groups["Collections"])
        self.assertEqual([i["key"] for i in groups["Billing"] if i["kind"] != "bill"],
                         [f"funded:{proposal.pk}"])


class ReviewTests(fixtures.LoggedInBookTestBase):
    def months(self, now):
        rows = dict(overview_groups(now))["Bookkeeping"]
        return [i for i in rows if i["kind"] == "month"]

    def test_first_day_threshold_and_review_then_recheck(self):
        from .models import Business
        Business.objects.update(review_from=fixtures.APRIL_START)
        now = datetime(2026, 5, 1, 9, tzinfo=PACIFIC)
        self.assertFalse(self.months(now-timedelta(minutes=1)))
        month, = self.months(now)
        self.assertIn("Ready to review", month["detail"])
        self.signoff()
        self.assertFalse(self.months(now))
        Business.objects.update(review_from=date(2026, 5, 1))
        self.correct(self.card_charge, funding=self.card, business_cents=20000,
                     personal_cents=5000, on=fixtures.JUNE_MID)
        row, = self.months(now)
        self.assertIn("Needs Recheck", row["title"])
        self.assertNotEqual(month["version"], row["version"])
        self.assertTrue(dict(overview_groups(now))["Billing"])

    def test_staged_personal_row_keeps_details_private(self):
        from .tests_m6_statement_match import _stage_row
        from .models import Business
        Business.objects.update(review_from=fixtures.APRIL_START)
        _stage_row(self.personal_bank, -2000, fixtures.APRIL_START)
        now = datetime(2026, 5, 2, 9, tzinfo=PACIFIC)
        row, = self.months(now)
        self.assertIn("Blocked", row["detail"])
        rows = dict(overview_groups(now))["Bookkeeping"]
        self.assertEqual(1, sum(r["kind"] == "imports" for r in rows))
        self.assertNotIn(self.personal_bank.name, str(rows))


    def test_purchases_and_trips_are_separate_from_free_hours(self):
        fixtures.ReimbursablePurchase.objects.create(
            client=self.billing_client, purchase_date=fixtures.APRIL_START,
            description="Client router", amount_cents=5000)
        fixtures.MileageTrip.objects.create(
            client=self.billing_client, trip_date=fixtures.APRIL_START,
            start_location="Office", destination="Client", entered_miles=12)
        items = dict(overview_groups(datetime.now(timezone.utc)))["Bookkeeping"]
        self.assertEqual({"purchases", "trips"}, {i["kind"] for i in items}
                         .intersection({"purchases", "trips", "blocked"}))


class ReminderParityTests(parity.IntegratedParityBook):
    def test_local_state_cannot_alter_approved_export_or_business_rows(self):
        from django.apps import apps

        def records():
            return {m.__name__: list(m.objects.order_by("pk").values_list())
                    for m in apps.get_app_config("core").get_models()
                    if m not in (ReminderRun, ReminderOccurrence, ReminderDecision)}

        now = datetime.now(timezone.utc)
        request = self.export_request()
        archive = self.download(request=request)
        before = records()
        groups = dict(dashboard(now)["groups"])
        item = next(i for i in groups["Collections"] if i["key"] == f"collect:{self.invoice.pk}")
        self.assertEqual(item["balance_cents"], 281000)
        self.assertTrue(decide(item["token"], now))
        scan(now)
        self.assertEqual(before, records())
        self.assertEqual(archive["bytes"], self.download(request=request)["bytes"])


class CatchUpTests(TestCase):
    def test_missing_materialized_skipped_reopened_and_zero(self):
        biz, client, service, eng = _make_base()
        eng.first_expected_week_start = date(2026, 9, 28)
        eng.save()
        now = datetime(2026, 10, 6, 10, tzinfo=PACIFIC)

        def hours():
            return dict(dashboard(now)["groups"])["Hours"]

        scan(now)
        self.assertFalse(WorkWeek.objects.exists())
        self.assertTrue(decide(hours()[0]["token"], now))
        row, = materialize_eligible_weeks(eng, now)
        self.assertTrue(hours()[0]["quiet_until"])
        workweeks.skip_week(row, "owner", "Away")
        self.assertFalse(hours())
        workweeks.reopen_week(row, "owner", "Check time")
        self.assertTrue(hours()[0]["emphasis"])
        workweeks.add_adjustment(row, row.service_start_date, "Leave", Decimal("-40"))
        self.assertEqual(len(hours()), 1)
        workweeks.confirm_week(row, "owner")
        self.assertFalse(hours())
        self.assertFalse(dict(overview_groups(now))["Billing"])

    def test_batch_failure_and_retry(self):
        biz, client, service, eng = _make_base()
        now = datetime.now(timezone.utc)
        eng.first_expected_week_start = latest_due_week(biz, now) - timedelta(weeks=120)
        eng.save()
        with patch("core.reminders.data_version", side_effect=[1, 1, RuntimeError()]):
            with self.assertRaises(RuntimeError):
                scan(now)
        self.assertEqual(ReminderOccurrence.objects.filter(source__startswith="confirm:").count(), 100)
        self.assertTrue(dashboard(now)["scan_failed"])
        scan(now)
        self.assertEqual(ReminderOccurrence.objects.filter(source__startswith="confirm:").count(), 121)
        self.assertFalse(dashboard(now)["scan_failed"])



class PreferenceTests(fixtures.LoggedInBookTestBase):
    def test_weekly_and_monthly_edges(self):
        from .models import Business
        from .reminders import timing
        business = Business.objects.first()
        for cadence, day in [("weekly", date(2026, 5, 4)), ("monthly", date(2026, 5, 1))]:
            response = self.client.post("/reminders/", {"billing_cadence": cadence,
                                                        "review_from": "2026-04-01"})
            self.assertRedirects(response, "/")
            business.refresh_from_db()
            self.assertEqual(business.billing_cadence, cadence)
            now = datetime.combine(day, time(9), PACIFIC)
            cycle, due = timing({"kind": "bill"}, now, business)
            self.assertEqual(cycle, day)
            self.assertEqual(due, now)
            for offset, expected in [(-1, False), (0, True)]:
                groups = dict(dashboard(now+timedelta(minutes=offset))["groups"])
                self.assertEqual(groups["Billing"][0]["emphasis"], expected)

    def test_stale_scan_and_invalid_token(self):
        now = datetime.now(timezone.utc)
        self.assertIsNone(dashboard(now)["last_scan"])
        scan(now)
        self.assertTrue(dashboard(now+timedelta(minutes=31))["stale"])
        self.assertRedirects(self.client.post("/reminders/change/", {"token": "invalid"}), "/")
        self.assertFalse(ReminderDecision.objects.exists())

    def test_schedule_edit_keeps_already_due_friday(self):
        from .models import Business
        from .forms import BusinessForm
        from django.forms.models import model_to_dict
        business = Business.objects.first()
        fields = model_to_dict(business, fields=BusinessForm.Meta.fields)
        fields.update(confirmation_weekday="mon", confirmation_time="17:15")
        now = datetime(2026, 10, 2, 19, tzinfo=PACIFIC)
        with patch("django.utils.timezone.now", return_value=now):
            self.assertEqual(self.client.post("/business/", fields).status_code, 302)
        business.refresh_from_db()
        self.assertEqual(business.confirmation_due_through, date(2026, 9, 28))
        self.assertEqual(confirmation_due(business, date(2026, 10, 5)),
                         datetime(2026, 10, 12, 17, 15, tzinfo=PACIFIC))

    def test_non_conflict_is_propagated(self):
        from django.db import OperationalError
        with patch("core.reminders.overview_groups", side_effect=OperationalError("no such table")) as read:
            with self.assertRaises(OperationalError):
                scan()
            read.assert_called_once()



class OverviewResilienceTests(fixtures.LoggedInBookTestBase):
    def test_partial_failure_never_reports_empty_or_hides_billing(self):
        with patch("core.overview.review_actions", side_effect=RuntimeError("private text")):
            with self.assertLogs("core.overview", level="ERROR") as events:
                response = self.client.get("/")
            self.assertNotIn("private text", str(events.output))
            self.assertContains(response, "Unavailable")
            self.assertContains(response, "Bill confirmed work")
            self.assertNotContains(response, "0 in Needs Review")
            with self.assertRaises(RuntimeError):
                scan()

    def test_page_two_links_and_snooze_return(self):
        from .models import Business
        today = datetime(2027, 3, 9, 10, tzinfo=PACIFIC)
        clock = patch("django.utils.timezone.now", return_value=today)
        clock.start()
        self.addCleanup(clock.stop)
        self.client.force_login(self.owner)
        last = latest_due_week(Business.objects.first(), today)
        self.engagement.first_expected_week_start = last - timedelta(weeks=13)
        self.engagement.save()
        first = self.client.get("/")
        self.assertContains(first, "?Hours=2#hours")
        hours = dict(self.client.get("/?Hours=2").context["groups"])["Hours"]
        self.assertEqual(hours.paginator.count, 14)
        self.assertEqual(len(hours), 2)
        result = self.client.post("/reminders/change/", {
            "token": hours[0]["token"], "section": "Hours", "page": "2"})
        self.assertRedirects(result, "/?Hours=2#hours", fetch_redirect_response=False)
        self.assertContains(self.client.get("/?Hours=2"), "Undo snooze")

    def test_deleted_draft_link_explains_where_to_look(self):
        from django.urls import reverse
        draft = create_draft(self.billing_client)
        add_allocation(draft, self.unbilled_week)
        link = reverse("invoice_draft_detail", args=[draft.pk]) + "?via=overview"
        abandon_draft(draft)
        self.assertContains(self.client.get(link, follow=True), "changed or been removed")
