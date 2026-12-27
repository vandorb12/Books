"""M13-004 slice B focused tests: the first expected week and the reminder
review under DEC-ONBOARD-006 (ONBOARDING_ROADMAP.md step 5).

Synthetic isolated data only (AGENTS.md / INFRA-001). Covers M13_TICKETS.md
004 acceptance and the accepted M10 weekly contract (core/workweeks.py):

- the week step follows first_client in the same dispatch and hands off to
  the payment account step (M13-005 slice A) without claiming completion;
- the saved client step's engagement, client, service and current rate ids
  are revalidated before any dependent work; a skipped client step leaves
  this step with nothing to schedule — no client, engagement or week row —
  and a crafted continue is refused with nothing written;
- the Monday is reviewed with the existing EngagementFirstWeekForm rule: a
  non-Monday is refused and saves nothing;
- the reviewable first week comes from the existing eligibility contract: a
  due Monday leaves a Monday-Sunday Needs Confirmation week (standard 40 h
  baseline) with a direct link, an existing week is reused rather than
  duplicated, a future Monday creates no row and the page explains when
  review opens, and nothing here confirms hours or touches another
  engagement;
- the reminder review shows the configured primary and follow-up days and
  times, the time zone and the next upcoming reminder, and the step
  preserves those settings;
- a re-saved client step naming a different engagement invalidates this
  step's saved progress marker while leaving the previous engagement, its
  first Monday and its work weeks exactly as saved (rule 5); a deactivated
  client or a superseded rate blocks the step with guidance instead of a
  silent reuse;
- stale revisions, partial POSTs and refused saves are atomic: no second
  week, no half-save, and the progress revision is unchanged.
"""
import datetime
import json
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone

from . import workweeks
from .models import (BookSetup, BookSetupStep, Client, EffectiveRate,
                     Engagement, Service, WorkWeek, WorkWeekEvent)
from .tests_m13_004 import CustomerStepBase

STEP_KEY = "first_week"


class WeekDataMixin:
    """Monday helpers shared by the saved-client and no-client bases."""

    def _monday(self, weeks=0):
        today = timezone.localdate()
        return (today - datetime.timedelta(days=today.weekday())
                + datetime.timedelta(weeks=weeks))

    def _due_monday(self):
        """A first Monday the existing rules already treat as due."""
        return (workweeks.latest_due_week(self.business, timezone.now())
                - datetime.timedelta(weeks=1))

    def _week_data(self, monday=None, **changes):
        previous = getattr(getattr(self, "engagement", None), "first_expected_week_start", None)
        data = {"first_expected_week_start": (monday or self._monday()).isoformat(),
                "previous_start": previous.isoformat() if previous else ""}
        data.update(changes)
        return data


class WeekStepBase(WeekDataMixin, CustomerStepBase):
    """A book at step 5: the client step is saved, so the guide stands at
    the first week and reminder review."""

    def setUp(self):
        super().setUp()
        self._submit("continue", **self._customer_data())
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.current_step, STEP_KEY)
        self.engagement = Engagement.objects.get()

    def _week_marker(self):
        return BookSetupStep.objects.get(setup=self.setup, key=STEP_KEY)

    def _assert_no_confirmation(self):
        for week in WorkWeek.objects.all():
            self.assertEqual(week.status, "needs_confirmation", week)
            self.assertIsNone(week.confirmed_at, week)
        self.assertEqual(WorkWeekEvent.objects.count(), 0)


class NoCustomerWeekBase(WeekDataMixin, CustomerStepBase):
    """The client step was skipped, so the dependent step must stay empty."""

    def setUp(self):
        super().setUp()
        self._submit("skip")  # Skip for now on the client step
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.current_step, STEP_KEY)


class WeekStepFlowTests(WeekStepBase):
    """Registry position, the shown week shape and the reminder review."""

    def test_arrives_after_first_client_and_offers_the_week_step(self):
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "How do you record work?")
        self.assertContains(page, "Monday to Sunday")
        self.assertContains(page, "8 h Monday to Friday")
        self.assertContains(page, "(40 h)")
        self.assertContains(page, "never confirms a week automatically")
        self.assertContains(page, reverse("work_calendar"))

    def test_reminder_review_shows_saved_settings_timezone_and_next_reminder(self):
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "First hours review")
        self.assertContains(page, "Friday at 18:00")
        self.assertContains(page, "Follow-up if still unconfirmed")
        self.assertContains(page, "Monday at 09:00")
        self.assertContains(page, "America/Los_Angeles")
        self.assertContains(page, "Next reminder")
        self.assertContains(page, reverse("business_settings"))

    def test_back_and_skip_for_now_have_formnovalidate(self):
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, 'value="back" formnovalidate')
        self.assertContains(page, 'value="skip" formnovalidate')
        self.assertContains(page, "Skip for now")

    def test_continue_saves_the_monday_and_hands_off_to_the_account_step(self):
        monday = self._due_monday()
        response = self._submit("continue", **self._week_data(monday))
        self.assertRedirects(response, reverse("book_setup"))
        self.engagement.refresh_from_db()
        self.assertEqual(self.engagement.first_expected_week_start, monday)
        self.setup.refresh_from_db()
        # M13-005 slice A landed: the payment account step follows.
        self.assertEqual(self.setup.current_step, "payment_account")
        self.assertNotEqual(self.setup.stage, BookSetup.STAGE_COMPLETED)
        self.assertIsNone(self.setup.completed_at)
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Where do customers usually send payments?")
        self.assertNotContains(page, "Setup complete")
        self.assertEqual(BookSetupStep.objects.count(), 6)

    def test_reminder_settings_survive_the_step(self):
        before = {field: getattr(self.business, field)
                  for field in ("confirmation_weekday", "confirmation_time",
                                "followup_weekday", "followup_time",
                                "billing_cadence", "review_from")}
        self._submit("continue", **self._week_data(self._due_monday()))
        self.business.refresh_from_db()
        for field, value in before.items():
            self.assertEqual(getattr(self.business, field), value, field)

    def test_the_step_writes_no_invoice_ledger_statement_or_reminder_table(self):
        response, writes = self._writes(lambda: self._submit(
            "continue", **self._week_data(self._due_monday())))
        self.assertRedirects(response, reverse("book_setup"))
        for sql in writes:
            for table in ("core_invoice", "core_journal", "core_postingrecord",
                          "core_statement", "core_historical",
                          "core_financialaccount", "core_reminder"):
                self.assertNotIn(table, sql)

    def test_exit_saves_the_week_and_keeps_place(self):
        monday = self._due_monday()
        response = self._submit("exit", **self._week_data(monday))
        self.assertRedirects(response, reverse("home"))
        self.engagement.refresh_from_db()
        self.assertEqual(self.engagement.first_expected_week_start, monday)
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.current_step, STEP_KEY)  # stayed here
        self.assertEqual(self._week_marker().status, BookSetupStep.STATUS_SAVED)


class FirstWeekTests(WeekStepBase):
    """The existing eligibility contract leaves a reviewable first week."""

    def test_due_monday_leaves_a_reviewable_first_week(self):
        monday = self._due_monday()
        self._submit("continue", **self._week_data(monday))
        week = WorkWeek.objects.get(engagement=self.engagement,
                                    service_start_date=monday)
        self.assertEqual(WorkWeek.objects.count(), 1)
        self.assertEqual(week.service_end_date, monday + datetime.timedelta(days=6))
        self.assertEqual(week.baseline_hours, Decimal("40"))
        self._submit("back")  # revisiting the saved step shows its state
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Reviewable now")
        self.assertContains(page, reverse("workweek_detail", kwargs={"pk": week.pk}))

    def test_another_tab_changed_the_first_monday(self):
        data = self._week_data(self._due_monday())
        Engagement.objects.filter(pk=self.engagement.pk).update(first_expected_week_start=self._monday())
        response = self._submit("continue", **data)
        self.assertEqual(response.status_code, 409)
        self.engagement.refresh_from_db()
        self.assertEqual(self.engagement.first_expected_week_start, self._monday())
        self.assertFalse(WorkWeek.objects.exists())

    def test_never_auto_confirms_any_created_week(self):
        self._submit("continue", **self._week_data(self._due_monday()))
        self.assertTrue(WorkWeek.objects.exists())
        for week in WorkWeek.objects.all():
            self.assertEqual(week.engagement, self.engagement)  # no unrelated rows
        self._assert_no_confirmation()

    def test_future_monday_creates_no_rows_and_explains_availability(self):
        monday = self._monday(4)
        response = self._submit("continue", **self._week_data(monday))
        self.assertRedirects(response, reverse("book_setup"))
        self.engagement.refresh_from_db()
        self.assertEqual(self.engagement.first_expected_week_start, monday)
        self.assertEqual(WorkWeek.objects.count(), 0)
        self._submit("back")  # revisiting the saved step shows its state
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Not due yet")
        opens = workweeks.confirmation_due(self.business, monday).astimezone(workweeks.PACIFIC)
        self.assertContains(page, opens.strftime("%b %d, %Y"))

    def test_existing_week_is_reused_not_duplicated(self):
        monday = self._due_monday()
        WorkWeek.objects.create(engagement=self.engagement, service_start_date=monday,
                                service_end_date=monday + datetime.timedelta(days=6),
                                baseline_hours=Decimal("40"))
        self._submit("continue", **self._week_data(monday))
        self.assertEqual(WorkWeek.objects.filter(
            engagement=self.engagement, service_start_date=monday).count(), 1)
        self._submit("back")  # revisit and save again
        self._submit("continue", **self._week_data(monday))
        self.assertEqual(WorkWeek.objects.filter(
            engagement=self.engagement, service_start_date=monday).count(), 1)
        self.assertEqual(self.setup.steps.filter(key=STEP_KEY).count(), 1)

    def test_non_monday_is_refused_by_the_existing_rule(self):
        response = self._submit("continue", **self._week_data(
            self._monday() + datetime.timedelta(days=2)))
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "must start on a Monday", status_code=422)
        self.engagement.refresh_from_db()
        self.assertIsNone(self.engagement.first_expected_week_start)
        self.assertEqual(WorkWeek.objects.count(), 0)
        self.assertFalse(self.setup.steps.filter(key=STEP_KEY).exists())

    def test_other_engagements_are_untouched(self):
        other_client = Client.objects.create(name="Other Client")
        other_service = Service.objects.create(name="Other Service")
        other = Engagement.objects.create(client=other_client, service=other_service,
                                          description="Other Service")
        monday = self._due_monday()
        WorkWeek.objects.create(engagement=other, service_start_date=monday,
                                service_end_date=monday + datetime.timedelta(days=6),
                                baseline_hours=Decimal("40"))
        self._submit("continue", **self._week_data(monday))
        other.refresh_from_db()
        self.assertIsNone(other.first_expected_week_start)
        self.assertEqual(WorkWeek.objects.filter(engagement=other).count(), 1)

    def test_saved_marker_carries_revalidated_stable_references(self):
        monday = self._due_monday()
        self._submit("continue", **self._week_data(monday))
        marker = self._week_marker()
        self.assertEqual(marker.data, {
            "engagement_id": self.engagement.pk,
            "client_id": self.engagement.client_id,
            "service_id": self.engagement.service_id,
            "rate_id": EffectiveRate.objects.get().pk,
            "first_expected_week_start": monday.isoformat()})
        self.assertNotIn("password", json.dumps(marker.data).lower())


class SkipAndNoCustomerTests(WeekStepBase):
    """Skip for now on the week step creates no work rows."""

    def test_skip_creates_no_week_rows_and_keeps_the_engagement_as_is(self):
        response, writes = self._writes(lambda: self._submit("skip"))
        self.assertRedirects(response, reverse("book_setup"))
        for sql in writes:
            self.assertNotIn("core_workweek", sql)
        self.assertEqual(WorkWeek.objects.count(), 0)
        self.assertEqual(WorkWeekEvent.objects.count(), 0)
        self.engagement.refresh_from_db()
        self.assertIsNone(self.engagement.first_expected_week_start)
        self.assertEqual(self._week_marker().status, BookSetupStep.STATUS_SKIPPED)
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.current_step, "payment_account")  # M13-005 follows

    def test_back_revisits_a_skipped_week_step(self):
        self._submit("skip")
        response = self._submit("back")
        self.assertRedirects(response, reverse("book_setup"))
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.current_step, STEP_KEY)
        self._submit("continue", **self._week_data(self._due_monday()))
        self.assertEqual(self._week_marker().status, BookSetupStep.STATUS_SAVED)
        self.assertEqual(WorkWeek.objects.get().service_start_date, self._due_monday())


class NoCustomerWeekTests(NoCustomerWeekBase):
    """A skipped client step leaves nothing dependent to create."""

    def test_skipped_customer_explains_and_creates_nothing(self):
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "No client has been saved")
        self.assertContains(page, 'value="skip" formnovalidate')
        response = self._submit("skip")  # skip the week step too
        self.assertRedirects(response, reverse("book_setup"))
        self._assert_no_records()
        self.assertEqual(WorkWeekEvent.objects.count(), 0)
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.current_step, "payment_account")  # M13-005 follows

    def test_crafted_continue_without_a_client_writes_nothing(self):
        response = self._submit("continue", **self._week_data())
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "No client has been saved", status_code=409)
        self.assertEqual(Client.objects.count(), 0)
        self.assertEqual(Engagement.objects.count(), 0)
        self.assertEqual(WorkWeek.objects.count(), 0)
        self.assertFalse(self.setup.steps.filter(key=STEP_KEY).exists())
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.revision, 1)  # only the client skip advanced it


class RevalidationTests(WeekStepBase):
    """Saved references are rechecked; stale dependents are refused, never
    silently reused; changing the engagement invalidates progress only."""

    def test_deactivated_client_blocks_the_step(self):
        Client.objects.filter(pk=self.engagement.client_id).update(is_active=False)
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "no longer active")
        response = self._submit("continue", **self._week_data(self._due_monday()))
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "did not schedule a week", status_code=409)
        self.engagement.refresh_from_db()
        self.assertIsNone(self.engagement.first_expected_week_start)
        self.assertEqual(WorkWeek.objects.count(), 0)

    def test_superseded_rate_blocks_the_step_without_rewriting_history(self):
        rate = EffectiveRate.objects.get()
        EffectiveRate.objects.filter(pk=rate.pk).update(is_current=False)  # as a Correct rate would
        EffectiveRate.objects.create(engagement=self.engagement,
                                     effective_from=self._monday(), hourly_cents=9500)
        response = self._submit("continue", **self._week_data(self._due_monday()))
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "no longer matches", status_code=409)
        rate.refresh_from_db()
        self.assertEqual(rate.hourly_cents, 8500)  # preserved, not rewritten
        self.assertEqual(WorkWeek.objects.count(), 0)

    def test_replacing_the_engagement_invalidates_week_progress_only(self):
        monday = self._due_monday()
        self._submit("continue", **self._week_data(monday))
        weeks_before = WorkWeek.objects.count()
        self._submit("back")  # from the end back to the week step ...
        self._submit("back")  # ... and back to the client step
        response = self._submit("continue", **self._customer_data(
            client_choice="", new_client_name="Beta Client",
            service_choice=str(Service.objects.get().pk), new_service_name=""))
        self.assertRedirects(response, reverse("book_setup"))
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.current_step, STEP_KEY)  # the guide asks again
        self.assertFalse(self.setup.steps.filter(key=STEP_KEY).exists())
        first = Engagement.objects.get(client__name="Acme Support")
        first.refresh_from_db()
        self.assertEqual(first.first_expected_week_start, monday)  # previous fact kept
        beta = Engagement.objects.get(client__name="Beta Client")
        self.assertIsNone(beta.first_expected_week_start)  # nothing carried over
        self.assertEqual(WorkWeek.objects.count(), weeks_before)  # weeks untouched
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Beta Client")

    def test_revisiting_the_same_engagement_keeps_the_week_progress(self):
        monday = self._due_monday()
        self._submit("continue", **self._week_data(monday))
        self._submit("back")
        self._submit("back")
        self._submit("continue", **self._chosen_data())
        self.assertEqual(self.setup.steps.filter(key=STEP_KEY).count(), 1)
        marker = self._week_marker()
        self.assertEqual(marker.status, BookSetupStep.STATUS_SAVED)
        self.assertEqual(marker.data["engagement_id"], self.engagement.pk)


class WeekGuardTests(WeekStepBase):
    """Atomic saves and stale-submission guards."""

    def test_stale_retry_cannot_duplicate_a_week(self):
        monday = self._due_monday()
        self._submit("continue", **self._week_data(monday))
        weeks_before = WorkWeek.objects.count()
        stale = self._post("continue", 0, **self._week_data(monday))  # old tab
        self.assertEqual(stale.status_code, 409)
        self.assertContains(stale, "out of date", status_code=409)
        self.assertEqual(WorkWeek.objects.count(), weeks_before)
        self.assertEqual(self.setup.steps.filter(key=STEP_KEY).count(), 1)

    def test_partial_post_is_refused_not_half_saved(self):
        response = self._submit("continue")
        self.assertRedirects(response, reverse("book_setup"),
                             fetch_redirect_response=False)
        self.assertContains(self.client.get(response.url), "did not arrive")
        self.engagement.refresh_from_db()
        self.assertIsNone(self.engagement.first_expected_week_start)
        self.assertEqual(WorkWeek.objects.count(), 0)

    def test_invalid_exit_writes_nothing(self):
        response = self._submit("exit", first_expected_week_start="")
        self.assertEqual(response.status_code, 422)
        self.engagement.refresh_from_db()
        self.assertIsNone(self.engagement.first_expected_week_start)
        self.assertEqual(WorkWeek.objects.count(), 0)
        self.assertFalse(self.setup.steps.filter(key=STEP_KEY).exists())

    def test_refused_save_is_atomic_and_leaves_the_revision(self):
        Client.objects.filter(pk=self.engagement.client_id).update(is_active=False)
        response = self._submit("continue", **self._week_data(self._due_monday()))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(WorkWeek.objects.count(), 0)
        self.assertFalse(self.setup.steps.filter(key=STEP_KEY).exists())
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.revision, 1)  # only the client save advanced it
