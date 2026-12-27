"""M13-004 slice A focused tests: first client and work under DEC-ONBOARD-006.

Synthetic isolated data only (AGENTS.md / INFRA-001). Covers
M13_TICKETS.md 004 acceptance and ONBOARDING_ROADMAP.md step 4 /
§Save and recovery rules (slice B — the first week and reminders — is
covered in tests_m13_004_week.py; the terminal-step assertions below were
adapted when that step landed):

- step 4 follows invoice_essentials in the same dispatch and hands off to
  the first week step (M13-004 slice B, tested in tests_m13_004_week.py);
- choose or add client and service with the existing reviewed rules (choose
  or add, not both; a case-insensitive name match points back at the menu;
  no arbitrary first match — nothing is chosen or guessed for the owner);
- the engagement is handled internally: no engagement screen or fields, and
  an ambiguous client+service pair goes to the existing engagement review
  instead of a guess;
- precise hourly rate in integer cents with an effective date; a matching
  saved rate is reused, a new date appends a rate version, and a same-date
  different amount is refused with guidance to the existing Correct rate
  review — saved rates are never replaced or rewritten (rule 5);
- Skip for now creates nothing, the checklist shows it skipped on Overview
  and in the wizard, and a later revisit can complete the same single
  marker; a saved step cannot be re-skipped;
- retries, stale revisions, partial or invalid POSTs write nothing at all
  (atomic all-or-nothing), and revisits prefill from BookSetupStep.data with
  active/current references rechecked — a deactivated saved client is not
  silently reused;
- nothing here creates a WorkWeek, confirms hours, posts, or touches an
  invoice or issued document.
"""
from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from .models import (BookSetup, BookSetupStep, Client, EffectiveRate,
                     Engagement, Invoice, JournalEntry, PostingRecord, Service,
                     WorkWeek)
from .tests_m13_003 import InvoiceStepBase

STEP_KEY = "first_client"


class CustomerStepBase(InvoiceStepBase):
    """A book already at step 4, with steps 1-3 saved."""

    def setUp(self):
        super().setUp()  # at invoice_essentials with steps 1-2 markers
        BookSetupStep.objects.create(setup=self.setup, key="invoice_essentials",
                                     data={"fingerprint": "saved-marker"})
        self.setup.current_step = STEP_KEY
        self.setup.save()

    def _date(self, offset=0):
        return (timezone.localdate() + timedelta(days=offset)).isoformat()

    def _customer_data(self, **changes):
        data = {"client_choice": "", "new_client_name": "Acme Support",
                "service_choice": "", "new_service_name": "IT support",
                "hourly_rate": "85.00", "effective_from": self._date(),
                "weekend_rate": ""}
        data.update(changes)
        return data

    def _chosen_data(self, **changes):
        """Resubmission over the records this step already saved: the form
        comes back with the saved client and service selected, exactly as a
        revisit renders it."""
        data = self._customer_data()
        data.update(client_choice=str(Client.objects.get().pk),
                    new_client_name="",
                    service_choice=str(Service.objects.get().pk),
                    new_service_name="")
        data.update(changes)
        return data

    def _assert_no_records(self):
        for model in (Client, Service, Engagement, EffectiveRate, WorkWeek,
                      Invoice, JournalEntry, PostingRecord):
            self.assertEqual(model.objects.count(), 0, model.__name__)

    def _saved_marker(self):
        return BookSetupStep.objects.get(setup=self.setup, key=STEP_KEY)


class CustomerStepFlowTests(CustomerStepBase):
    """Registry position, internal engagement handling, collapsed advanced."""

    def test_arrives_after_invoice_essentials_and_hands_off_to_the_week_step(self):
        response = self._submit("continue", **self._customer_data())
        self.assertRedirects(response, reverse("book_setup"))
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.current_step, "first_week")  # slice B follows
        self.assertNotEqual(self.setup.stage, BookSetup.STAGE_COMPLETED)
        self.assertIsNone(self.setup.completed_at)
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "How do you record work?")
        self.assertNotContains(page, "Setup complete")
        self.assertEqual(BookSetupStep.objects.count(), 5)

    def test_continue_creates_client_service_engagement_and_rate_once(self):
        response, writes = self._writes(lambda: self._submit(
            "continue", **self._customer_data()))
        self.assertRedirects(response, reverse("book_setup"))
        # The step may write its own client/service/engagement/rate rows,
        # but never an invoice, numbering, ledger, statement or week table.
        for sql in writes:
            for table in ("core_invoice", "core_journal", "core_postingrecord",
                          "core_statement", "core_historical", "core_workweek",
                          "core_financialaccount"):
                self.assertNotIn(table, sql)
        self.assertEqual(Client.objects.count(), 1)
        self.assertEqual(Service.objects.count(), 1)
        engagement = Engagement.objects.get()
        self.assertEqual(engagement.client.name, "Acme Support")
        self.assertEqual(engagement.service.name, "IT support")
        self.assertEqual(engagement.description, "IT support")  # internal snapshot
        rate = EffectiveRate.objects.get()
        self.assertEqual(rate.engagement, engagement)
        self.assertEqual(rate.hourly_cents, 8500)  # integer cents, never float
        self.assertTrue(rate.is_current)
        self.assertIsNone(rate.weekend_hourly_cents)
        self.assertEqual(WorkWeek.objects.count(), 0)  # hours are never confirmed

    def test_the_step_offers_no_engagement_screen_or_fields(self):
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Who do you work for?")
        self.assertContains(page, "separate engagement page")
        self.assertNotContains(page, "New engagement")
        self.assertNotContains(page, 'name="engagement')
        self.assertNotContains(page, 'name="description"')
        self.assertNotContains(page, 'type="password"')

    def test_advanced_weekend_rate_starts_collapsed(self):
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "<summary>Advanced settings (optional)</summary>")
        self.assertContains(page, 'name="weekend_rate"')
        self.assertNotContains(page, "<details open")

    def test_visible_skip_button(self):
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, 'value="skip" formnovalidate')
        self.assertContains(page, 'value="back" formnovalidate')
        self.assertContains(page, "Skip for now")


class ChooseOrAddTests(CustomerStepBase):
    """Existing records reused, explicit adds, no arbitrary first match."""

    def test_existing_client_and_service_are_reused_not_duplicated(self):
        client = Client.objects.create(name="Acme Support")
        service = Service.objects.create(name="IT support")
        Client.objects.create(name="Other Client")  # must not be "first-matched"
        response = self._submit("continue", **self._customer_data(
            client_choice=str(client.pk), new_client_name="",
            service_choice=str(service.pk), new_service_name=""))
        self.assertRedirects(response, reverse("book_setup"))
        self.assertEqual(Client.objects.count(), 2)  # the pre-existing two only
        self.assertEqual(Service.objects.count(), 1)
        self.assertEqual(Engagement.objects.count(), 1)
        engagement = Engagement.objects.get()
        self.assertEqual(engagement.client, client)
        self.assertEqual(engagement.service, service)

    def test_adding_a_name_that_already_exists_is_refused_not_duplicated(self):
        Client.objects.create(name="Acme Support")
        response = self._submit("continue", **self._customer_data(
            new_client_name="acme support"))  # case-insensitive match
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "already exists", status_code=422)
        self.assertEqual(Client.objects.count(), 1)  # no duplicate added
        self.assertEqual(Engagement.objects.count(), 0)
        self.assertEqual(EffectiveRate.objects.count(), 0)
        self.assertFalse(self.setup.steps.filter(key=STEP_KEY).exists())

    def test_choosing_and_adding_at_once_is_refused(self):
        client = Client.objects.create(name="Acme Support")
        response = self._submit("continue", **self._customer_data(
            client_choice=str(client.pk), new_client_name="Second Acme"))
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "not both", status_code=422)
        self.assertEqual(Client.objects.count(), 1)
        self.assertEqual(Engagement.objects.count(), 0)
        self.assertEqual(EffectiveRate.objects.count(), 0)

    def test_no_selection_is_refused_and_nothing_is_chosen_for_the_owner(self):
        Client.objects.create(name="Some Client")
        Service.objects.create(name="Some Service")
        response = self._submit("continue", **self._customer_data(
            new_client_name="", new_service_name=""))
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "Choose a client", status_code=422)
        self.assertEqual(Engagement.objects.count(), 0)
        self.assertEqual(EffectiveRate.objects.count(), 0)

    def test_ambiguous_engagements_refuse_instead_of_guessing(self):
        client = Client.objects.create(name="Acme Support")
        service = Service.objects.create(name="IT support")
        Engagement.objects.create(client=client, service=service, description="A")
        Engagement.objects.create(client=client, service=service, description="B")
        response = self._submit("continue", **self._customer_data(
            client_choice=str(client.pk), new_client_name="",
            service_choice=str(service.pk), new_service_name=""))
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "more than one active engagement",
                            status_code=409)
        self.assertEqual(Engagement.objects.count(), 2)
        self.assertEqual(EffectiveRate.objects.count(), 0)
        self.assertFalse(self.setup.steps.filter(key=STEP_KEY).exists())


class RatePolicyTests(CustomerStepBase):
    """Precise rate, append-only history, conflicts to the existing review."""

    def test_precise_amounts_store_exact_cents(self):
        self._submit("continue", **self._customer_data(
            hourly_rate="112.34", weekend_rate="150.05"))
        rate = EffectiveRate.objects.get()
        self.assertEqual(rate.hourly_cents, 11234)
        self.assertEqual(rate.weekend_hourly_cents, 15005)

    def test_imprecise_or_zero_rate_is_refused(self):
        for bad in ("85.005", "0"):
            response = self._submit("continue", **self._customer_data(
                hourly_rate=bad))
            self.assertEqual(response.status_code, 422, bad)
        self._assert_no_records()
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.revision, 0)

    def test_missing_effective_date_is_refused(self):
        response = self._submit("continue", **self._customer_data(
            effective_from=""))
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "This field is required", status_code=422)
        self._assert_no_records()

    def test_matching_saved_rate_is_reused_on_revisit(self):
        self._submit("continue", **self._customer_data())
        self._submit("back")  # revisit the saved step
        response = self._submit("continue", **self._chosen_data())
        self.assertRedirects(response, reverse("book_setup"))
        self.assertEqual(Client.objects.count(), 1)
        self.assertEqual(Service.objects.count(), 1)
        self.assertEqual(Engagement.objects.count(), 1)
        self.assertEqual(EffectiveRate.objects.count(), 1)
        self.assertEqual(self.setup.steps.filter(key=STEP_KEY).count(), 1)

    def test_same_date_different_rate_is_refused_and_history_preserved(self):
        self._submit("continue", **self._customer_data())
        original = EffectiveRate.objects.get()
        self._submit("back")
        response = self._submit("continue", **self._chosen_data(
            hourly_rate="95.00"))  # same effective date, different amount
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "did not replace or rewrite", status_code=409)
        self.assertContains(response, "Correct rate", status_code=409)
        original.refresh_from_db()
        self.assertEqual(original.hourly_cents, 8500)
        self.assertTrue(original.is_current)
        self.assertEqual(EffectiveRate.objects.count(), 1)

    def test_a_new_effective_date_appends_a_version_without_rewriting(self):
        self._submit("continue", **self._customer_data())
        original = EffectiveRate.objects.get()
        self._submit("back")
        response = self._submit("continue", **self._chosen_data(
            hourly_rate="95.00", effective_from=self._date(7)))
        self.assertRedirects(response, reverse("book_setup"))
        self.assertEqual(EffectiveRate.objects.count(), 2)
        original.refresh_from_db()
        self.assertEqual(original.hourly_cents, 8500)
        self.assertTrue(original.is_current)  # history preserved, not superseded

    def test_saved_rates_are_shown_for_review_with_the_existing_link(self):
        self._submit("continue", **self._customer_data())
        self._submit("back")
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Rates already saved in this book")
        self.assertContains(page, "$85.00/hour")
        self.assertContains(page, reverse("engagement_detail",
                                          kwargs={"pk": Engagement.objects.get().pk}))


class SaveGuardTests(CustomerStepBase):
    """Atomic all-or-nothing, stale retries, marker data, skip semantics."""

    def test_save_and_exit_writes_all_and_keeps_place(self):
        response = self._submit("exit", **self._customer_data())
        self.assertRedirects(response, reverse("home"))
        self.assertEqual(Client.objects.count(), 1)
        self.assertEqual(Engagement.objects.count(), 1)
        self.assertEqual(EffectiveRate.objects.count(), 1)
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.current_step, STEP_KEY)  # stayed here
        self.assertEqual(self._saved_marker().status, BookSetupStep.STATUS_SAVED)

    def test_invalid_exit_writes_nothing(self):
        response = self._submit("exit", **self._customer_data(new_service_name=""))
        self.assertEqual(response.status_code, 422)
        self._assert_no_records()
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.revision, 0)
        self.assertFalse(self.setup.steps.filter(key=STEP_KEY).exists())

    def test_partial_post_is_refused_not_half_saved(self):
        response = self._submit("continue", hourly_rate="85.00")
        self.assertRedirects(response, reverse("book_setup"),
                             fetch_redirect_response=False)
        self.assertContains(self.client.get(response.url), "did not arrive")
        self._assert_no_records()

    def test_stale_retry_cannot_duplicate_client_rate_or_engagement(self):
        response = self._submit("continue", **self._customer_data())
        self.assertRedirects(response, reverse("book_setup"))
        stale = self._post("continue", 0, **self._customer_data())  # old tab
        self.assertEqual(stale.status_code, 409)
        self.assertContains(stale, "out of date", status_code=409)
        self.assertEqual(Client.objects.count(), 1)
        self.assertEqual(Service.objects.count(), 1)
        self.assertEqual(Engagement.objects.count(), 1)
        self.assertEqual(EffectiveRate.objects.count(), 1)
        self.assertEqual(self.setup.steps.filter(key=STEP_KEY).count(), 1)

    def test_saved_marker_carries_stable_non_secret_references(self):
        import json
        self._submit("continue", **self._customer_data())
        marker = self._saved_marker()
        client, service = Client.objects.get(), Service.objects.get()
        engagement, rate = Engagement.objects.get(), EffectiveRate.objects.get()
        self.assertEqual(marker.data, {
            "client_id": client.pk, "client_name": client.name,
            "service_id": service.pk, "service_name": service.name,
            "engagement_id": engagement.pk, "rate_id": rate.pk,
            "hourly_cents": 8500, "effective_from": self._date(),
            "weekend_hourly_cents": None})
        self.assertNotIn("password", json.dumps(marker.data).lower())

    def test_revisit_prefills_from_saved_references(self):
        self._submit("continue", **self._customer_data())
        self._submit("back")
        page = self.client.get(reverse("book_setup"))
        client = Client.objects.get()
        self.assertContains(page, f'<option value="{client.pk}" selected>Acme Support</option>')
        self.assertContains(page, 'value="85.00"')
        self.assertContains(page, self._date())  # effective date revisited

    def test_deactivated_saved_reference_is_not_silently_reused(self):
        self._submit("continue", **self._customer_data())
        client = Client.objects.get()
        Client.objects.filter(pk=client.pk).update(is_active=False)
        self._submit("back")
        page = self.client.get(reverse("book_setup"))
        self.assertNotContains(page, f'<option value="{client.pk}" selected>Acme Support</option>')
        self.assertContains(page, '<option value="" selected>Choose an existing client</option>')
        response = self._submit("continue", **self._chosen_data(
            client_choice=str(client.pk)))
        self.assertEqual(response.status_code, 422)  # active choices verified
        self.assertContains(response, "Select a valid choice", status_code=422)


class SkipStepTests(CustomerStepBase):
    """Skip for now: creates nothing, shows skipped, revisitable once."""

    def test_skip_creates_nothing_and_advances_once(self):
        response = self._submit("skip")
        self.assertRedirects(response, reverse("book_setup"))
        self._assert_no_records()
        marker = self._saved_marker()
        self.assertEqual(marker.status, BookSetupStep.STATUS_SKIPPED)
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.current_step, "first_week")
        self.assertNotEqual(self.setup.stage, BookSetup.STAGE_COMPLETED)

    def test_checklist_shows_the_step_skipped_in_wizard_and_overview(self):
        self._submit("skip")
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "skipped for now")
        self.assertContains(page, "How do you record work?")  # guide moved on
        page = self.client.get(reverse("home"))
        self.assertContains(page, "Who do you work for? · skipped for now")
        self._submit("skip")  # the week step too
        self._submit("skip")  # the account step too: the registry is now complete
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "saved or skipped")

    def test_repeated_skip_is_idempotent_and_stale_skip_is_refused(self):
        self._submit("skip")   # first_client skipped; the guide moves to first_week
        self._submit("back")   # revisit the skipped step
        response = self._submit("skip")  # skipping again updates the one marker
        self.assertRedirects(response, reverse("book_setup"))
        self.assertEqual(self.setup.steps.filter(key=STEP_KEY).count(), 1)
        self._assert_no_records()
        stale = self._post("skip", 0)  # a stale tab cannot skip again
        self.assertEqual(stale.status_code, 409)
        self.assertContains(stale, "out of date", status_code=409)
        self.assertEqual(self.setup.steps.filter(key=STEP_KEY).count(), 1)

    def test_back_from_the_end_revisits_and_saving_replaces_the_skip(self):
        self._submit("skip")
        response = self._submit("back")
        self.assertRedirects(response, reverse("book_setup"))
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.current_step, STEP_KEY)
        self._submit("continue", **self._customer_data())
        markers = self.setup.steps.filter(key=STEP_KEY)
        self.assertEqual(markers.count(), 1)
        self.assertEqual(markers.get().status, BookSetupStep.STATUS_SAVED)
        self.assertEqual(Client.objects.count(), 1)
        self.assertEqual(EffectiveRate.objects.count(), 1)

    def test_a_saved_step_cannot_be_re_skipped(self):
        self._submit("continue", **self._customer_data())
        self._submit("back")  # revisit the saved step (the guide is at first_week)
        response = self._submit("skip")
        self.assertRedirects(response, reverse("book_setup"),
                             fetch_redirect_response=False)
        self.assertContains(self.client.get(response.url), "already saved")
        marker = self._saved_marker()
        self.assertEqual(marker.status, BookSetupStep.STATUS_SAVED)
        self.assertEqual(Client.objects.count(), 1)
