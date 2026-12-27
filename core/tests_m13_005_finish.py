"""M13-005 slice C focused tests: the final review, the first backup offer
and the personalized finish under DEC-ONBOARD-008 and DEC-ONBOARD-009
(ONBOARDING_ROADMAP.md step 7 and §You're ready to get started!).

Synthetic isolated data only (AGENTS.md / INFRA-001). Covers M13_TICKETS.md
M13-005 acceptance:

- the final review is the current end of STEPS: it summarizes the saved
  records, shows the operator first-backup instructions (no browser
  command, no server path, no off-site or restore claim) with Skip for now,
  and offers Finish only as an explicit POST under the revision guard;
- skip records only the guide's side of the one first_backup marker; a
  recorded (saved) marker is never rewritten; a stale skip writes nothing;
  the offer appears only at the end of the registry;
- finish requires every required step saved and every optional step saved
  or skipped, writes only BookSetup progress fields, closes the Overview
  checklist, touches no backup marker and certifies nothing;
- the Overview backup reminder is durable and separate: it survives
  restart, appears after completion or after a skip, stays when a saved
  marker's evidence cannot be read, and is cleared only by a saved marker
  with a valid timestamp; the migration reminder stays independent;
- the success screen is the redirect target of the first successful finish
  only. Its summary and links derive from saved records and the chosen path
  (guided migration lead, open week link, missing setup link, skipped
  links, Overview); the CSS fireworks appear there only and no refresh,
  retry, stale POST or refusal replays them;
- resume from the final review keeps the review and the backup decision.
"""
from django.urls import reverse
from django.utils import timezone

from .models import (BookSetup, BookSetupStep, Client, Engagement,
                     FinancialAccount, Service, WorkWeek)
from .onboarding_finish import BACKUP_KEY
from .tests_m13_001 import OWNER_PASSWORD
from .tests_m13_004 import CustomerStepBase
from .tests_m13_005_account import AccountStepBase

FINANCIAL_TABLES = ("core_journal", "core_invoice", "core_postingrecord",
                    "core_statement", "core_financialaccount", "core_client",
                    "core_service", "core_engagement", "core_effectiverate",
                    "core_workweek", "core_historical", "core_business")


def finish_screen(case):
    response = case._submit("finish")
    case.assertRedirects(response, reverse("book_setup"), fetch_redirect_response=False)
    return case.client.get(response.url)


class ReviewActionMixin:
    """Submit a review action that must be refused and read the re-shown
    wizard page with its message."""

    def _refused(self, action, **data):
        response = self._submit(action, **data)
        self.assertRedirects(response, reverse("book_setup"),
                             fetch_redirect_response=False)
        return self.client.get(response.url)


class FinalReviewBase(ReviewActionMixin, AccountStepBase):
    """A book at the end of STEPS: every step is saved, so the guide stands
    at the final review with the backup offer and Finish."""

    def setUp(self):
        super().setUp()  # saved client and week steps, standing at the account step
        self._submit("continue", **self._account_data())
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.current_step, "")
        self.assertEqual(BookSetupStep.objects.count(), 7)

    def _backup_marker(self):
        return BookSetupStep.objects.get(setup=self.setup, key=BACKUP_KEY)

    def _record_backup(self, status=BookSetupStep.STATUS_SAVED, data=None):
        """Simulate the durable marker shapes the local command records."""
        if data is None:
            data = {"completed_at": timezone.now().isoformat(timespec="seconds")}
        return BookSetupStep.objects.create(setup=self.setup, key=BACKUP_KEY,
                                            status=status, data=data)

    def _set_path(self, path):
        BookSetupStep.objects.filter(setup=self.setup, key="starting_path") \
            .update(data={"starting_path": path})

    def _open_week(self):
        return WorkWeek.objects.filter(engagement=self.engagement) \
            .order_by("service_start_date").first()

    def _home(self):
        return self.client.get(reverse("home"))


class FinalReviewTests(FinalReviewBase):
    """The end-of-STEPS review card, the offer and the skip marker."""

    def test_review_shows_saved_summary_and_the_backup_offer(self):
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Review and start")
        self.assertContains(page, "Every step available so far is saved")
        # Derived from the saved records, not invented.
        self.assertContains(page, "Guide demo book")
        self.assertContains(page, "New business")
        self.assertContains(page, "Acme Support")
        self.assertContains(page, "$85.00 an hour")
        self.assertContains(page, "First expected week")
        self.assertContains(page, "Business checking · Checking · Business")
        self.assertContains(page, "Your first Books backup")
        self.assertContains(page, "server.py first-backup NEW-ABSOLUTE-PRIVATE-PATH")
        self.assertContains(page, "not an off-site copy")
        self.assertContains(page, "proves no restore")
        self.assertContains(page, "operator action on the server")
        self.assertContains(page, 'value="finish"')
        self.assertContains(page, "Finish setup")
        self.assertContains(page, "Skip for now")
        self.assertContains(page, reverse("help_center") + "#first")
        self.assertNotContains(page, "Setup complete")
        self.assertNotContains(page, 'value="backup"')  # no browser backup control
        self.assertNotContains(page, 'type="password"')

    def test_reading_the_review_writes_nothing(self):
        self._no_writes(lambda: self.client.get(reverse("book_setup")))
        self.setup.refresh_from_db()
        self.assertNotEqual(self.setup.stage, BookSetup.STAGE_COMPLETED)

    def test_skip_backup_records_only_the_guides_marker(self):
        before = self.setup.revision
        response, writes = self._writes(lambda: self._submit("skip_backup"))
        self.assertRedirects(response, reverse("book_setup"))
        marker = self._backup_marker()
        self.assertEqual(marker.status, BookSetupStep.STATUS_SKIPPED)
        self.assertEqual(marker.data, {"skipped": True})
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.revision, before + 1)
        self.assertNotEqual(self.setup.stage, BookSetup.STAGE_COMPLETED)
        for sql in writes:
            for table in FINANCIAL_TABLES:
                self.assertNotIn(table, sql)
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "You chose Skip for now")
        self.assertNotContains(page, 'value="skip_backup"')

    def test_skip_is_repeatable_and_a_stale_skip_writes_nothing(self):
        self._submit("skip_backup")
        self._submit("skip_backup")  # fresh repeat over the same decision
        self.assertEqual(BookSetupStep.objects.filter(key=BACKUP_KEY).count(), 1)
        stale = self._post("skip_backup", 0)  # an old review page
        self.assertEqual(stale.status_code, 409)
        self.assertContains(stale, "out of date", status_code=409)
        self.assertEqual(BookSetupStep.objects.filter(key=BACKUP_KEY).count(), 1)

    def test_skip_cannot_clobber_a_recorded_backup(self):
        recorded = self._record_backup()
        page = self._refused("skip_backup")
        self.assertContains(page, "already recorded")
        marker = BookSetupStep.objects.get(pk=recorded.pk)
        self.assertEqual(marker.status, BookSetupStep.STATUS_SAVED)  # rule 5
        self.assertIn("completed_at", marker.data)

    def test_a_recorded_backup_shows_no_skip_control(self):
        self._record_backup()
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "recorded a first backup")
        self.assertNotContains(page, 'value="skip_backup"')
        self.assertNotContains(page, "Skip for now")


class NotYetAtTheReviewTests(ReviewActionMixin, AccountStepBase):
    """Mid-registry the review, the offer and Finish are not offered."""

    def test_review_actions_are_refused_before_the_end(self):
        page = self.client.get(reverse("book_setup"))
        self.assertNotContains(page, "Review and start")
        self.assertNotContains(page, 'value="finish"')
        self.assertNotContains(page, "server.py first-backup")
        review_page = self._refused("skip_backup")
        self.assertContains(review_page, "become available")
        self.assertFalse(self.setup.steps.filter(key=BACKUP_KEY).exists())
        review_page = self._refused("finish")
        self.assertContains(review_page, "become available")
        self.setup.refresh_from_db()
        self.assertNotEqual(self.setup.stage, BookSetup.STAGE_COMPLETED)
        self.assertIsNone(self.setup.completed_at)


class FinishTests(FinalReviewBase):
    """The explicit finish POST, its guards and the success screen."""

    def test_finish_completes_and_renders_the_success_screen_once(self):
        before = self.setup.revision
        weeks_before = WorkWeek.objects.count()
        response, writes = self._writes(lambda: finish_screen(self))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "You're ready to get started!")
        self.assertContains(response, "setup-fireworks")
        self.assertContains(response, 'aria-hidden="true"')
        self.assertContains(response, "prefers-reduced-motion")
        self.assertContains(response, "animation:none")  # static for reduced motion
        self.assertContains(response, "pointer-events:none")  # clear of controls
        self.assertContains(response, "Guide demo book")
        self.assertContains(response, "Go to Overview")
        week = self._open_week()
        self.assertIsNotNone(week)
        self.assertContains(response, "Record my first week")
        self.assertContains(response, reverse("workweek_detail", kwargs={"pk": week.pk}))
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.stage, BookSetup.STAGE_COMPLETED)
        self.assertIsNotNone(self.setup.completed_at)
        self.assertEqual(self.setup.revision, before + 1)
        self.assertFalse(self.setup.steps.filter(key=BACKUP_KEY).exists())
        # Only progress bookkeeping is written — never a bookkeeping table
        # and never a second step marker.
        for sql in writes:
            for table in FINANCIAL_TABLES + ("core_booksetupstep",):
                self.assertNotIn(table, sql)
        self.assertTrue(any("core_booksetup" in sql for sql in writes))
        self.assertEqual(WorkWeek.objects.count(), weeks_before)
        for week in WorkWeek.objects.all():
            self.assertEqual(week.status, "needs_confirmation")  # no hours confirmed

    def test_finish_closes_the_checklist_and_leaves_a_calm_completed_page(self):
        finish_screen(self)
        page = self._home()
        self.assertNotContains(page, "Guided setup — resume any time")
        self.assertNotContains(page, "Resume setup")
        self.assertNotContains(page, "setup-fireworks")
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Setup complete")
        self.assertNotContains(page, "setup-fireworks")
        self.assertNotContains(page, "You're ready to get started!")
        self.assertNotContains(page, 'value="finish"')

    def test_no_replay_on_a_stale_retry_or_a_fresh_retry(self):
        response = finish_screen(self)
        self.assertContains(response, "setup-fireworks")
        stale = self._post("finish", self.setup.revision)  # the pre-finish page
        self.assertEqual(stale.status_code, 409)
        self.assertContains(stale, "out of date", status_code=409)
        self.assertNotContains(stale, "setup-fireworks", status_code=409)
        self.setup.refresh_from_db()
        again = self._submit("finish")  # a fresh retry after completion
        self.assertRedirects(again, reverse("home"), fetch_redirect_response=False)
        page = self.client.get(reverse("home"))
        self.assertContains(page, "already complete")
        self.assertNotContains(page, "setup-fireworks")
        self.assertNotContains(page, "You're ready to get started!")

    def test_a_missing_step_blocks_finish_without_celebration(self):
        self.setup.steps.filter(key="payment_account").delete()
        page = self._refused("finish")
        self.assertContains(page, "become available")
        self.assertNotContains(page, "setup-fireworks")
        self.setup.refresh_from_db()
        self.assertNotEqual(self.setup.stage, BookSetup.STAGE_COMPLETED)

    def test_a_skipped_required_step_blocks_finish(self):
        BookSetupStep.objects.filter(setup=self.setup, key="network_notice") \
            .update(status=BookSetupStep.STATUS_SKIPPED)
        page = self._refused("finish")
        self.assertContains(page, "Still open")
        self.assertNotContains(page, "setup-fireworks")
        self.setup.refresh_from_db()
        self.assertNotEqual(self.setup.stage, BookSetup.STAGE_COMPLETED)
        self.assertIsNone(self.setup.completed_at)

    def test_finish_keeps_a_skipped_backup_marker_untouched(self):
        self._submit("skip_backup")
        finish_screen(self)
        marker = self._backup_marker()
        self.assertEqual(marker.status, BookSetupStep.STATUS_SKIPPED)
        self.assertEqual(marker.data, {"skipped": True})


class SuccessPathTests(FinalReviewBase):
    """The primary action derived from the saved path and records."""

    def test_switch_path_leads_with_the_guided_migration(self):
        self._set_path("switch")
        response = finish_screen(self)
        self.assertContains(response, "Continue migrating my records")
        self.assertContains(response, reverse("historical_backfill_queue"))
        self.assertContains(response, "migration reminder stays on Overview")

    def test_billing_path_links_to_the_open_week(self):
        self._set_path("billing_now")
        week = self._open_week()
        response = finish_screen(self)
        self.assertContains(response, "Record my first week")
        self.assertContains(response, reverse("workweek_detail", kwargs={"pk": week.pk}))

    def test_new_path_with_an_open_week_links_to_the_week(self):
        week = self._open_week()
        response = finish_screen(self)
        self.assertContains(response, "Record my first week")
        self.assertContains(response, reverse("workweek_detail", kwargs={"pk": week.pk}))


class NoOpenWeekFinishTests(CustomerStepBase):
    """Saved client, no scheduled week and no pending work: Overview leads."""

    def setUp(self):
        super().setUp()
        self._submit("continue", **self._customer_data())
        self.setup.refresh_from_db()
        self._submit("skip")  # first_week
        self.setup.refresh_from_db()
        self._submit("skip")  # payment_account
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.current_step, "")

    def test_nothing_pending_leads_to_overview(self):
        response = finish_screen(self)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Go to Overview", count=1)
        self.assertNotContains(response, "Record my first week")
        self.assertNotContains(response, "Add your first client")
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.stage, BookSetup.STAGE_COMPLETED)
        self.assertEqual(WorkWeek.objects.count(), 0)


class SkippedFinishTests(CustomerStepBase):
    """Completion with only the required steps saved; skipped tasks stay
    linked and nothing is invented."""

    def setUp(self):
        super().setUp()  # at first_client with steps 1-3 saved
        self._submit("skip")  # first_client
        self.setup.refresh_from_db()
        self._submit("skip")  # first_week
        self.setup.refresh_from_db()
        self._submit("skip")  # payment_account
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.current_step, "")

    def test_review_lists_skipped_tasks_with_links(self):
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Outstanding tasks")
        self.assertContains(page, reverse("client_create"))
        self.assertContains(page, reverse("engagement_list"))
        self.assertContains(page, reverse("account_list"))

    def test_finish_with_skipped_optionals_succeeds_and_creates_nothing(self):
        response = finish_screen(self)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Skipped for now")
        self.assertContains(response, "Add your first client")  # missing setup lead
        self.assertContains(response, reverse("client_create"))
        self.assertContains(response, reverse("engagement_list"))
        self.assertContains(response, reverse("account_list"))
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.stage, BookSetup.STAGE_COMPLETED)
        self.assertEqual(Client.objects.count(), 0)
        self.assertEqual(Service.objects.count(), 0)
        self.assertEqual(Engagement.objects.count(), 0)
        self.assertEqual(FinancialAccount.objects.count(), 0)
        self.assertEqual(WorkWeek.objects.count(), 0)


class OverviewReminderTests(FinalReviewBase):
    """DEC-ONBOARD-008: the separate durable Overview reminder."""

    def test_reminder_after_completion_survives_a_restart(self):
        self._submit("skip_backup")
        finish_screen(self)
        page = self._home()
        self.assertContains(page, "First backup reminder")
        self.assertNotContains(page, "Guided setup — resume any time")  # checklist closed
        self.client.logout()
        self.assertTrue(self.client.login(username="owner", password=OWNER_PASSWORD))
        page = self._home()
        self.assertContains(page, "First backup reminder")
        self.assertContains(page, "not an off-site copy")

    def test_reminder_after_completion_without_a_backup_decision(self):
        finish_screen(self)
        page = self._home()
        self.assertContains(page, "First backup reminder")
        self.assertFalse(self.setup.steps.filter(key=BACKUP_KEY).exists())

    def test_no_reminder_mid_setup_without_a_backup_decision(self):
        page = self._home()
        self.assertNotContains(page, "First backup reminder")
        self.assertContains(page, "Guided setup — resume any time")

    def test_reminder_stays_mid_setup_after_a_skip(self):
        self._submit("skip_backup")
        page = self._home()
        self.assertContains(page, "First backup reminder")
        self.assertContains(page, "Guided setup — resume any time")

    def test_a_valid_recorded_backup_clears_the_reminder(self):
        self._record_backup()
        finish_screen(self)
        page = self._home()
        self.assertNotContains(page, "First backup reminder")

    def test_an_unreadable_saved_marker_keeps_the_reminder(self):
        self._record_backup(data={"completed_at": "not-a-timestamp"})
        finish_screen(self)
        page = self._home()
        self.assertContains(page, "First backup reminder")

    def test_the_migration_reminder_stays_independent(self):
        self._set_path("billing_now")
        self._submit("skip_backup")
        finish_screen(self)
        page = self._home()
        self.assertContains(page, "Migration reminder")
        self.assertContains(page, "First backup reminder")


class ResumptionTests(FinalReviewBase):
    """Save and exit at the review, then resume."""

    def test_exit_and_resume_return_to_the_final_review(self):
        revision = self.setup.revision
        response = self._no_progress_writes(lambda: self._submit("exit"))
        self.assertRedirects(response, reverse("home"))
        page = self._home()
        self.assertContains(page, "Guided setup — resume any time")
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Review and start")
        self.assertContains(page, "Acme Support")
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.revision, revision)
        self.assertNotEqual(self.setup.stage, BookSetup.STAGE_COMPLETED)

    def test_the_backup_decision_survives_exit_and_a_restart(self):
        self._submit("skip_backup")
        self._submit("exit")
        self.client.logout()
        self.assertTrue(self.client.login(username="owner", password=OWNER_PASSWORD))
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Review and start")
        self.assertContains(page, "You chose Skip for now")
        self.assertContains(self._home(), "First backup reminder")
