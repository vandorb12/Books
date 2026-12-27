"""M13-001 slice A focused tests: entry, exploration and durable resume.

Synthetic isolated data only (AGENTS.md / INFRA-001). Covers
M13_TICKETS.md 001 acceptance examples and ONBOARDING_ROADMAP.md
§Where the guide starts / §Save and recovery rules:

- a fresh native pairing atomically marks the new book for the first
  sign-in invitation (Set up your books / Explore Books first);
- pairing stays closed and existing books are opted in on demand with no
  invitation, reset or record change;
- per-book durable progress with Back, Continue, Save and exit and the
  Overview resume checklist, removed on completion;
- stale or repeated submissions cannot duplicate a record or advance the
  guide twice;
- the administration notice reads the effective Personal/Managed policy
  safely (DEC-NET-006) with DHCP advice and the IP default, and offers no
  policy control;
- nothing here creates a business, client, rate, week, invoice or posting
  record, and no completion is claimed before the later slices.

M13-002 landed steps 1-2, M13-003 landed step 3, M13-004 landed steps 4-5
and M13-005 slice A landed step 6 in the same registry; the flow tests below
walk the full implemented registry, with the terminal-step assertions
adapted to the now-longer registry.
"""
import hashlib
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from .models import BookSetup, BookSetupStep, Business, Client
from . import onboarding

OWNER_PASSWORD = "guide-holder-7"
PAIRING_CODE = "sample-guide-code"

STATUS = {"policy": "personal", "web": True, "revision": "rev-4",
          "pending": [], "approved": [{"interface": "eth0", "subnet": "192.168.1.0/24"}],
          "denied": []}


def _owner():
    return get_user_model().objects.create_user("owner", password=OWNER_PASSWORD)


def _book(name="Guide demo book"):
    return Business.objects.create(name=name)


class GuideBase(TestCase):
    """One synthetic owner and book, optionally with a progress row."""

    def setUp(self):
        self.owner = _owner()
        self.business = _book()
        self.client.force_login(self.owner)

    def _setup_row(self, **changes):
        return BookSetup.objects.create(business=self.business, **changes)

    def _post(self, action, revision, **data):
        return self.client.post(reverse("book_setup"),
                                {"action": action, "revision": revision, **data})

    def _no_writes(self, call):
        with CaptureQueriesContext(connection) as queries:
            response = call()
        self.assertFalse(any(q["sql"].startswith(("UPDATE", "INSERT", "DELETE"))
                             for q in queries))
        return response

    def _no_progress_writes(self, call):
        """Session bookkeeping (messages) is not guide progress: assert no
        write touches the guide's own tables."""
        with CaptureQueriesContext(connection) as queries:
            response = call()
        self.assertFalse(any(q["sql"].startswith(("UPDATE", "INSERT", "DELETE"))
                             and "core_booksetup" in q["sql"] for q in queries))
        return response


@override_settings(ROOT_URLCONF="config.native_urls",
                   BOOKS_PAIRING_HASH=hashlib.sha256(PAIRING_CODE.encode()).hexdigest())
class FreshPairingTests(TestCase):
    """DEC-ONBOARD-002 / M13_TICKETS.md 001: the claim and the invitation
    mark are one atomic act, and pairing stays closed."""

    def setUp(self):
        self.fields = {"code": PAIRING_CODE, "business": "Fresh guide book",
                       "new_password1": "guide-horse-7-only-test",
                       "new_password2": "guide-horse-7-only-test"}

    def test_pairing_marks_the_new_book_atomically(self):
        response = self.client.post("/setup/", self.fields)
        self.assertRedirects(response, "/accounts/login/")
        setup = BookSetup.objects.get()
        self.assertEqual(setup.business, Business.objects.get())
        self.assertEqual(setup.stage, BookSetup.STAGE_INVITED)
        self.assertEqual(setup.revision, 0)
        self.assertIsNone(setup.first_choice_at)
        self.assertIsNone(setup.completed_at)
        self.assertEqual(BookSetupStep.objects.count(), 0)

    def test_first_sign_in_offers_the_two_entry_choices(self):
        self.client.post("/setup/", self.fields)
        self.assertTrue(self.client.login(username="owner",
                                          password=self.fields["new_password1"]))
        page = self.client.get("/")
        self.assertContains(page, "Welcome — set up your books")
        self.assertContains(page, "Set up your books")
        self.assertContains(page, "Explore Books first")

    def test_setup_row_failure_rolls_back_the_whole_claim(self):
        with patch.object(BookSetup.objects, "create", side_effect=RuntimeError("full disk")):
            with self.assertRaises(RuntimeError):
                self.client.post("/setup/", self.fields)
        self.assertFalse(get_user_model().objects.exists())
        self.assertFalse(Business.objects.exists())
        self.assertFalse(BookSetup.objects.exists())

    def test_pairing_stays_closed_after_the_claim(self):
        self.client.post("/setup/", self.fields)
        self.assertEqual(self.client.post("/setup/", self.fields).status_code, 404)
        self.assertEqual(self.client.get("/setup/").status_code, 404)
        self.assertEqual(get_user_model().objects.count(), 1)
        self.assertEqual(Business.objects.count(), 1)
        self.assertEqual(BookSetup.objects.count(), 1)


class InvitationAndExplorationTests(GuideBase):
    """Immediate exploration, the durable choice, and the resume checklist."""

    def test_get_pages_write_nothing(self):
        setup = self._setup_row()
        self._no_writes(lambda: self.client.get(reverse("home")))
        self._no_writes(lambda: self.client.get(reverse("book_setup")))
        setup.refresh_from_db()
        self.assertEqual(setup.stage, BookSetup.STAGE_INVITED)
        self.assertEqual(setup.revision, 0)

    def test_explore_choice_is_durable_and_idempotent(self):
        setup = self._setup_row()
        response = self._post("explore", setup.revision)
        self.assertRedirects(response, reverse("home"))
        setup.refresh_from_db()
        self.assertEqual(setup.stage, BookSetup.STAGE_EXPLORING)
        self.assertIsNotNone(setup.first_choice_at)
        self.assertEqual(setup.revision, 1)
        # A fresh repeat (matching revision) is a no-op, not a second record.
        response = self._post("explore", setup.revision)
        self.assertRedirects(response, reverse("home"))
        setup.refresh_from_db()
        self.assertEqual(setup.stage, BookSetup.STAGE_EXPLORING)
        self.assertEqual(setup.revision, 1)
        self.assertEqual(BookSetup.objects.count(), 1)

    def test_explore_then_overview_shows_the_resume_checklist(self):
        setup = self._setup_row()
        self._post("explore", setup.revision)
        page = self.client.get(reverse("home"))
        self.assertContains(page, "Guided setup — resume any time")
        self.assertContains(page, "Resume setup")
        self.assertNotContains(page, "Explore Books first")
        self.assertNotContains(page, "Welcome — set up your books")

    def test_start_opens_the_wizard_at_the_notice_step(self):
        setup = self._setup_row()
        response = self._post("start", setup.revision)
        self.assertRedirects(response, reverse("book_setup"))
        setup.refresh_from_db()
        self.assertEqual(setup.stage, BookSetup.STAGE_IN_PROGRESS)
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Your Books address and who controls it")
        self.assertContains(page, "Continue")
        self.assertContains(page, "Save and exit")
        # Back is not offered at the first step of this update.
        self.assertNotContains(page, 'value="back"')

    def test_stale_invitation_choice_is_refused_without_a_second_record(self):
        setup = self._setup_row()
        self._post("explore", setup.revision)  # revision 0 -> 1
        stale = self._post("start", 0)         # an old Overview card
        self.assertEqual(stale.status_code, 409)
        self.assertContains(stale, "This page is out of date", status_code=409)
        setup.refresh_from_db()
        self.assertEqual(setup.stage, BookSetup.STAGE_EXPLORING)
        self.assertEqual(setup.revision, 1)
        self.assertEqual(BookSetup.objects.count(), 1)
        self.assertEqual(BookSetupStep.objects.count(), 0)

    def test_progress_survives_a_restart(self):
        setup = self._setup_row()
        self._post("explore", setup.revision)
        self.client.logout()
        self.assertTrue(self.client.login(username="owner", password=OWNER_PASSWORD))
        page = self.client.get(reverse("home"))
        self.assertContains(page, "Guided setup — resume any time")
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "you are here")

    def test_anonymous_visitors_are_sent_to_sign_in(self):
        self.client.logout()
        response = self.client.get(reverse("book_setup"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response["Location"])
        self.assertEqual(self.client.post(reverse("book_setup"),
                                          {"action": "start", "revision": "0"}).status_code, 302)
        self.assertEqual(BookSetup.objects.count(), 0)


class ExistingBookOptInTests(GuideBase):
    """M13_TICKETS.md 001: existing books opt in without a reset."""

    def setUp(self):
        super().setUp()
        self.client.post(reverse("client_create"), {"name": "Kept client"})

    def test_existing_book_is_not_invited(self):
        page = self.client.get(reverse("home"))
        self.assertNotContains(page, "Welcome — set up your books")
        self.assertNotContains(page, "Guided setup — resume any time")
        self.assertContains(page, "Start guided setup")
        self.assertEqual(BookSetup.objects.count(), 0)

    def test_opt_in_creates_exactly_one_row_and_keeps_existing_records(self):
        response = self._post("start", 0)
        self.assertRedirects(response, reverse("book_setup"))
        setup = BookSetup.objects.get()
        self.assertEqual(setup.business, self.business)
        self.assertEqual(setup.stage, BookSetup.STAGE_IN_PROGRESS)
        response = self._post("start", 0)  # a repeated old click
        self.assertIn(response.status_code, (302, 409))
        self.assertEqual(BookSetup.objects.count(), 1)
        self.assertEqual(Business.objects.count(), 1)
        self.assertEqual(Client.objects.filter(name="Kept client").count(), 1)

    def test_guide_without_a_row_refuses_wizard_actions(self):
        response = self._post("continue", 0)
        self.assertRedirects(response, reverse("home"))
        self.assertEqual(BookSetup.objects.count(), 0)
        response = self.client.get(reverse("book_setup"))
        self.assertContains(response, "Start guided setup")
        self.assertEqual(BookSetup.objects.count(), 0)


class AdministrationNoticeTests(GuideBase):
    """M13-001 under DEC-NET-006: read the effective policy safely."""

    def setUp(self):
        super().setUp()
        setup = self._setup_row(stage=BookSetup.STAGE_IN_PROGRESS)
        self.url = reverse("book_setup")

    def _page(self, status=None, secure=True, mode="builtin"):
        with self.settings(BOOKS_SERVE_MODE=mode):
            if status is None:
                with patch("core.network_client.exchange", return_value=dict(STATUS)) as exchange:
                    page = self.client.get(self.url, secure=secure)
            elif isinstance(status, Exception):
                with patch("core.network_client.exchange", side_effect=status) as exchange:
                    page = self.client.get(self.url, secure=secure)
            else:
                with patch("core.network_client.exchange", return_value=status) as exchange:
                    page = self.client.get(self.url, secure=secure)
        return page, exchange

    def test_personal_policy_names_the_owner_controls(self):
        page, exchange = self._page()
        exchange.assert_called_once()
        self.assertContains(page, "Network administration on this installation: Personal")
        self.assertContains(page, "revocable permission for network administration")
        self.assertContains(page, "The server operator can grant or revoke this permission")

    def test_managed_policy_names_the_operator_controls(self):
        page, _ = self._page(status=dict(STATUS, policy="managed", web=False))
        self.assertContains(page, "Network administration on this installation: Managed")
        self.assertContains(page, "system operator controls network settings")
        self.assertContains(page, "terminal menu or commands")
        # A live operator override (web grant off under Personal) is visible.
        page, _ = self._page(status=dict(STATUS, web=False))
        self.assertContains(page, "Browser network decisions are currently closed by the operator")

    def test_a_failed_lookup_claims_nothing_and_stays_usable(self):
        page, _ = self._page(status=OSError("socket closed"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Live network status unavailable")
        self.assertContains(page, "Continue")
        self.assertNotContains(page, "Network administration on this installation")

    def test_a_proxy_installation_routes_controls_to_the_operator(self):
        page, exchange = self._page(mode="proxy")
        exchange.assert_not_called()
        self.assertContains(page, "Network settings stay with your server operator")

    def test_plain_http_on_builtin_claims_no_policy(self):
        page, exchange = self._page(secure=False)
        exchange.assert_not_called()
        self.assertContains(page, "Live network status unavailable")

    def test_the_notice_offers_no_policy_or_network_control(self):
        page, _ = self._page()
        self.assertContains(page, "reserving this IP address for Books in your router")
        self.assertContains(page, "a static IP works too")
        self.assertContains(page, "You can skip this step and keep using automatic addressing")
        self.assertContains(page, "the IP address as a fallback")
        self.assertNotContains(page, "<select")
        for action in ("policy", "approve", "deny", "network"):
            self.assertNotContains(page, f'value="{action}"')
        self.assertNotContains(page, "/network/")
        self.assertNotContains(page, "type=\"password\"")

    def test_reading_the_notice_writes_nothing(self):
        self._no_writes(lambda: self._page()[0])
        self.assertEqual(BookSetupStep.objects.count(), 0)


class ProgressFlowTests(GuideBase):
    """Continue, Back, Save and exit, stale guards and no fake completion."""

    def setUp(self):
        super().setUp()
        setup = self._setup_row(stage=BookSetup.STAGE_EXPLORING)
        self.setup = setup

    def _continue(self, **data):
        self.setup.refresh_from_db()
        return self._post("continue", self.setup.revision, **data)

    def _business_data(self, **changes):
        """Valid step-1 data carrying the current fingerprint, as the wizard
        form submits it."""
        self.business.refresh_from_db()
        data = {field: getattr(self.business, field)
                for field in onboarding.SENDER_FIELDS}
        data.update(changes)
        data["business_fingerprint"] = onboarding.business_fingerprint(self.business)
        return data

    def _invoice_data(self, **changes):
        """Valid step-3 data carrying the current invoice fingerprint."""
        self.business.refresh_from_db()
        data = {field: getattr(self.business, field)
                for field in onboarding.INVOICE_FIELDS}
        data.update(changes)
        data["invoice_fingerprint"] = onboarding.invoice_fingerprint(self.business)
        return data

    def test_continue_saves_one_step_marker_and_advances_once(self):
        response = self._continue()
        self.assertRedirects(response, reverse("book_setup"))
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.stage, BookSetup.STAGE_IN_PROGRESS)
        # M13-002 landed: the guide advances to the business details step.
        self.assertEqual(self.setup.current_step, "business_details")
        self.assertEqual(self.setup.revision, 1)
        marker = BookSetupStep.objects.get()
        self.assertEqual(marker.setup, self.setup)
        self.assertEqual(marker.key, "network_notice")
        self.assertEqual(marker.status, BookSetupStep.STATUS_SAVED)
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Tell us about your business")
        self.assertNotContains(page, "Setup complete")

    def test_repeated_stale_continue_cannot_duplicate_the_marker(self):
        self._continue()
        stale = self._post("continue", 0)  # the pre-continue form, second click
        self.assertEqual(stale.status_code, 409)
        self.assertContains(stale, "This page is out of date", status_code=409)
        self.assertEqual(BookSetupStep.objects.count(), 1)
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.revision, 1)

    def test_fresh_continue_after_the_last_step_is_refused_not_faked(self):
        self._continue()  # network_notice
        self._continue(**self._business_data())  # business_details
        self._continue(starting_path="new")  # starting_path
        self._continue(**self._invoice_data())  # invoice_essentials
        # M13-004 landed: the client step hands off to the first week step.
        self._continue(client_choice="", new_client_name="Registry Client",
                       service_choice="", new_service_name="Registry Service",
                       hourly_rate="85.00", effective_from="2026-12-01",
                       weekend_rate="")
        today = timezone.localdate()
        self._continue(previous_start="", first_expected_week_start=(
            today - timedelta(days=today.weekday())).isoformat())  # first_week
        # M13-005 slice A landed: the payment account step follows.
        self._continue(account_choice="", new_account_name="Registry Checking",
                       account_type="checking", ownership="business")
        response = self._continue()  # nothing left in this update
        self.assertRedirects(response, reverse("book_setup"), fetch_redirect_response=False)
        self.assertContains(self.client.get(response.url), "Nothing is left to continue")
        self.assertEqual(BookSetupStep.objects.count(), 7)
        self.setup.refresh_from_db()
        self.assertNotEqual(self.setup.stage, BookSetup.STAGE_COMPLETED)
        self.assertIsNone(self.setup.completed_at)

    def test_back_revisits_the_saved_step_without_duplicates(self):
        self._continue()
        self.setup.refresh_from_db()
        response = self._post("back", self.setup.revision)
        self.assertRedirects(response, reverse("book_setup"))
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Your Books address and who controls it")
        self.assertContains(page, "saved")
        # Re-continuing over an already-saved step keeps exactly one marker.
        self._continue()
        self.assertEqual(BookSetupStep.objects.count(), 1)
        self.assertEqual(BookSetup.objects.count(), 1)

    def test_back_at_the_first_step_is_refused(self):
        response = self._post("back", self.setup.revision)
        self.assertRedirects(response, reverse("book_setup"), fetch_redirect_response=False)
        self.assertContains(self.client.get(response.url), "first step")
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.revision, 0)
        self.assertEqual(BookSetupStep.objects.count(), 0)

    def test_save_and_exit_keeps_place_and_writes_nothing(self):
        self._continue()
        self.setup.refresh_from_db()
        revision = self.setup.revision
        response = self._no_progress_writes(lambda: self._post("exit", revision))
        self.assertRedirects(response, reverse("home"))
        page = self.client.get(reverse("home"))
        self.assertContains(page, "Guided setup — resume any time")
        self.assertContains(page, "saved")
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.revision, revision)
        self.assertNotEqual(self.setup.stage, BookSetup.STAGE_COMPLETED)

    def test_unknown_action_or_missing_revision_is_refused_without_writes(self):
        before = self.setup.revision
        with CaptureQueriesContext(connection) as queries:
            response = self.client.post(reverse("book_setup"), {"action": "complete",
                                                                "revision": str(before)})
        self.assertRedirects(response, reverse("book_setup"))
        self.assertFalse(any(q["sql"].startswith(("UPDATE", "INSERT", "DELETE"))
                             for q in queries))
        response = self.client.post(reverse("book_setup"), {"action": "continue"})
        self.assertRedirects(response, reverse("book_setup"))
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.revision, before)
        self.assertEqual(BookSetupStep.objects.count(), 0)

    def test_the_guide_creates_no_bookkeeping_record(self):
        self._continue()
        self.setup.refresh_from_db()
        self._post("exit", self.setup.revision)
        self.assertEqual(Business.objects.count(), 1)
        self.assertEqual(Client.objects.count(), 0)
        from .models import Engagement, Invoice, WorkWeek
        self.assertEqual(Engagement.objects.count(), 0)
        self.assertEqual(WorkWeek.objects.count(), 0)
        self.assertEqual(Invoice.objects.count(), 0)

    def test_the_wizard_carries_the_help_sidebar_and_no_password_field(self):
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, 'id="week-help"', count=1)
        self.assertContains(page, 'id="week-panel"', count=1)
        # M13-006 gave the guide its own manual topic (Setup), so the
        # sidebar now points at that section rather than the Start section.
        self.assertContains(page, "/help/#setup")
        self.assertNotContains(page, 'type="password"')


class ChecklistCompletionTests(GuideBase):
    """The checklist disappears on completion — completion itself is a
    later slice (M13-005), so this test sets the stored state directly."""

    def test_completed_setup_closes_the_checklist(self):
        setup = self._setup_row(stage=BookSetup.STAGE_IN_PROGRESS)
        self.client.post(reverse("book_setup"), {"action": "continue", "revision": "0"})
        setup.stage = BookSetup.STAGE_COMPLETED
        setup.completed_at = timezone.now()
        setup.save()
        page = self.client.get(reverse("home"))
        self.assertNotContains(page, "Guided setup — resume any time")
        self.assertNotContains(page, "Resume setup")
        self.assertNotContains(page, "Welcome — set up your books")
        self.assertNotContains(page, "Start guided setup")
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Setup complete")
        self.assertNotContains(page, 'value="continue"')

    def test_slice_a_never_completes_the_setup_itself(self):
        setup = self._setup_row(stage=BookSetup.STAGE_EXPLORING)
        self.client.post(reverse("book_setup"), {"action": "continue", "revision": "0"})
        setup.refresh_from_db()
        self.assertEqual(setup.stage, BookSetup.STAGE_IN_PROGRESS)
        self.assertIsNone(setup.completed_at)
        page = self.client.get(reverse("home"))
        self.assertContains(page, "Guided setup — resume any time")
        # Saving one step of a now-longer registry is not a completion.
        self.assertNotContains(page, "Every step available so far is saved")
        self.assertNotContains(page, "Setup complete")


class SimultaneousSetupTests(TransactionTestCase):
    def test_two_tabs_submit_the_same_step(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from django.db import connections
        from .onboarding import apply_action, SetupRefused

        business = _book()
        setup = BookSetup.objects.create(business=business, stage=BookSetup.STAGE_IN_PROGRESS)
        barrier = Barrier(2)

        def submit():
            try:
                barrier.wait(timeout=10)
                apply_action(business, "continue", 0)
                return 200
            except SetupRefused as exc:
                return exc.status
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(submit) for _ in range(2)]
            self.assertCountEqual([r.result(timeout=20) for r in results], [200, 409])
        setup.refresh_from_db()
        self.assertEqual(setup.revision, 1)
        self.assertEqual(setup.steps.get().key, "network_notice")


class NoBookGuidanceTests(TestCase):
    def test_an_owner_without_a_book_gets_guidance_not_a_wizard(self):
        owner = _owner()
        self.client.force_login(owner)
        page = self.client.get(reverse("book_setup"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "no book yet")
        response = self.client.post(reverse("book_setup"), {"action": "start", "revision": "0"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(BookSetup.objects.count(), 0)
