"""M13-002 focused tests: business details, live sender preview and
starting paths under DEC-ONBOARD-003/004.

Synthetic isolated data only (AGENTS.md / INFRA-001). Covers
M13_TICKETS.md 002 acceptance and ONBOARDING_ROADMAP.md §Business details
and invoice preview / §Save and recovery rules:

- steps 1-2 follow the network notice, prefilled from the existing book;
- the customer-visible preview mirrors the invoice From block
  (templates/core/invoice_pdf.html): name alone, or a full block with
  address, phone and mixed free-text contact details; blank optional
  fields drop out;
- previewing consumes no invoice number and changes no saved setting;
- Save and exit saves valid edits through existing validation, writes
  only the sender fields, preserves every other setting and touches no
  invoice, PDF, snapshot, ledger or coverage table;
- a stale progress revision or a stale business fingerprint is refused
  inside the atomic save instead of silently overwriting (rule 5);
- the three starting paths save as a durable non-secret choice only: no
  posting, no coverage change, unknown opening balances stay unknown;
- billing-now and switch keep a separate visible migration reminder with
  links to the existing guided review, surviving setup completion.
"""
import json

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from . import onboarding
from .models import (BookSetup, BookSetupStep, Business, Client,
                     FinancialAccount, HistoricalBackfillBatch, Invoice,
                     InvoiceNumberReservation, InvoiceNumberSequence,
                     InvoicePDF, JournalEntry, PostingRecord,
                     StatementMovement, StatementReconciliation, WorkWeek)
from .tests_m13_001 import GuideBase

# Tables the guide must never write: invoices, issued documents, numbering,
# ledger postings, statements/coverage and operational records.
UNTOUCHED_TABLES = ("core_invoice", "core_journal", "core_postingrecord",
                    "core_statement", "core_historical", "core_workweek",
                    "core_client", "core_financialaccount")


class GuideBase002(GuideBase):
    """A book already at step 1, with the notice step saved."""

    def setUp(self):
        super().setUp()
        self.setup = self._setup_row(stage=BookSetup.STAGE_IN_PROGRESS,
                                     current_step="business_details")
        BookSetupStep.objects.create(setup=self.setup, key="network_notice")

    def _business_data(self, **changes):
        self.business.refresh_from_db()
        data = {field: getattr(self.business, field)
                for field in onboarding.SENDER_FIELDS}
        data.update(changes)
        data["business_fingerprint"] = onboarding.business_fingerprint(self.business)
        return data

    def _submit(self, action, **data):
        self.setup.refresh_from_db()
        return self._post(action, self.setup.revision, **data)

    def _writes(self, call):
        with CaptureQueriesContext(connection) as queries:
            response = call()
        writes = [q["sql"] for q in queries
                  if q["sql"].startswith(("UPDATE", "INSERT", "DELETE"))]
        return response, writes

    def _assert_no_bookkeeping_writes(self, writes):
        for sql in writes:
            for table in UNTOUCHED_TABLES:
                self.assertNotIn(table, sql)

    def _assert_no_bookkeeping_records(self):
        for model in (Invoice, InvoicePDF, InvoiceNumberReservation,
                      InvoiceNumberSequence, JournalEntry, PostingRecord,
                      StatementMovement, StatementReconciliation,
                      HistoricalBackfillBatch, WorkWeek, Client,
                      FinancialAccount):
            self.assertEqual(model.objects.count(), 0, model.__name__)


class BusinessDetailsTests(GuideBase002):
    """Step 1 under DEC-ONBOARD-003: prefilled fields, live preview,
    existing validation and durable saves."""

    def test_rejected_edits_can_be_corrected_without_a_false_conflict(self):
        data = self._business_data(name="Renamed", phone="5" * 41)
        response = self._submit("continue", **data)
        self.assertEqual(response.status_code, 422)
        data.update(phone="555-0140", business_fingerprint=response.context["business_fingerprint"])
        self.assertRedirects(self._submit("continue", **data), reverse("book_setup"))
        self.business.refresh_from_db()
        self.assertEqual(self.business.name, "Renamed")

    def test_step_prefills_saved_details_and_defaults(self):
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Tell us about your business")
        self.assertContains(page, 'value="Guide demo book"')
        # Currency and time zone are prefilled displays, not new choices.
        self.assertContains(page, "US dollar (USD)")
        self.assertContains(page, "America/Los_Angeles")
        self.assertNotContains(page, 'name="currency"')
        self.assertNotContains(page, 'name="payment_to"')

    def test_no_invented_tax_or_accounting_fields(self):
        page = self.client.get(reverse("book_setup"))
        self.assertNotContains(page, "Tax ID")
        self.assertNotContains(page, 'name="default_payment_term"')
        self.assertNotContains(page, 'name="late_payment_wording"')
        self.assertNotContains(page, 'type="password"')

    def test_preview_matches_the_invoice_sender_block(self):
        """templates/core/invoice_pdf.html renders: name, address lines,
        'Phone: …' and contact detail lines; blanks drop out."""
        self.business.postal_address = "123 Sample Street\nOakland, CA 94612"
        self.business.phone = "555-0100"
        self.business.contact_details = "books@example.test\nMon-Fri 9-5"
        self.business.save()
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, 'id="sender-preview"')
        self.assertContains(page, "Guide demo book")
        self.assertContains(page, "123 Sample Street\nOakland, CA 94612")
        self.assertContains(page, "Phone: 555-0100")
        self.assertContains(page, "books@example.test\nMon-Fri 9-5")
        self.assertContains(page, "What your customer will see")

    def test_name_only_preview_drops_blank_optional_rows(self):
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, '<div id="preview-address" hidden>')
        self.assertContains(page, '<div id="preview-phone" hidden>')
        self.assertContains(page, '<div id="preview-contact" hidden>')
        self.assertContains(page, '<div id="preview-phone" hidden></div>')

    def test_preview_visits_consume_no_number_and_save_nothing(self):
        self._no_writes(lambda: self.client.get(reverse("book_setup")))
        self._no_writes(lambda: self.client.get(reverse("book_setup")))
        self.business.refresh_from_db()
        self.assertEqual(self.business.name, "Guide demo book")
        self.assertEqual(self.business.postal_address, "")
        self._assert_no_bookkeeping_records()

    def test_save_and_exit_saves_valid_edits_and_keeps_other_settings(self):
        self.business.payment_to = "Pay by check to the mailing address"
        self.business.late_payment_wording = "Net 30 please."
        self.business.save()
        before = (self.business.currency, self.business.payment_to,
                  self.business.late_payment_wording,
                  self.business.confirmation_weekday,
                  self.business.confirmation_time)
        response, writes = self._writes(
            lambda: self._submit("exit", **self._business_data(
                name="Renamed Guide Co",
                postal_address="9 Test Row\nOakland, CA",
                phone="555-0142",
                contact_details="Mon-Fri")))
        self.assertRedirects(response, reverse("home"))
        self._assert_no_bookkeeping_writes(writes)
        self.business.refresh_from_db()
        self.assertEqual(self.business.name, "Renamed Guide Co")
        self.assertEqual(self.business.postal_address, "9 Test Row\nOakland, CA")
        self.assertEqual(self.business.phone, "555-0142")
        self.assertEqual(self.business.contact_details, "Mon-Fri")
        after = (self.business.currency, self.business.payment_to,
                 self.business.late_payment_wording,
                 self.business.confirmation_weekday,
                 self.business.confirmation_time)
        self.assertEqual(before, after)  # every other setting preserved
        self._assert_no_bookkeeping_records()

    def test_saved_marker_carries_only_non_secret_reference_data(self):
        self._submit("exit", **self._business_data(name="Renamed Guide Co"))
        marker = BookSetupStep.objects.get(setup=self.setup, key="business_details")
        self.assertEqual(marker.status, BookSetupStep.STATUS_SAVED)
        self.business.refresh_from_db()
        self.assertEqual(marker.data,
                         {"fingerprint": onboarding.business_fingerprint(self.business)})
        self.assertNotIn("password", json.dumps(marker.data).lower())

    def test_invalid_edit_is_refused_and_nothing_is_saved(self):
        response = self._submit("exit", **self._business_data(name=""))
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "Please fix the highlighted fields",
                            status_code=422)
        self.assertContains(response, "This field is required", status_code=422)
        self.business.refresh_from_db()
        self.assertEqual(self.business.name, "Guide demo book")
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.revision, 0)
        self.assertEqual(
            BookSetupStep.objects.filter(key="business_details").count(), 0)

    def test_too_long_phone_uses_the_existing_field_validation(self):
        response = self._submit("exit", **self._business_data(phone="5" * 41))
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "at most 40 characters", status_code=422)
        self.business.refresh_from_db()
        self.assertEqual(self.business.phone, "")

    def test_stale_business_fingerprint_refuses_the_overwrite(self):
        # Another page (the settings route) saved different details first:
        # this form still carries the fingerprint its page was built from.
        stale_fingerprint = onboarding.business_fingerprint(self.business)
        Business.objects.filter(pk=self.business.pk).update(name="Changed Elsewhere")
        data = self._business_data(name="Old Tab Name")
        data["business_fingerprint"] = stale_fingerprint
        response = self._submit("exit", **data)
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "changed since this page was opened",
                            status_code=409)
        self.business.refresh_from_db()
        self.assertEqual(self.business.name, "Changed Elsewhere")  # never overwritten
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.revision, 0)
        self.assertEqual(
            BookSetupStep.objects.filter(key="business_details").count(), 0)

    def test_stale_revision_save_is_refused_without_writes(self):
        self.setup.revision = 3
        self.setup.save()
        response = self.client.post(reverse("book_setup"),
                                    {"action": "exit", "revision": "0",
                                     **self._business_data(name="Too Late")})
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "out of date", status_code=409)
        self.business.refresh_from_db()
        self.assertEqual(self.business.name, "Guide demo book")

    def test_resume_revisits_the_saved_step_prefilled(self):
        self._submit("exit", **self._business_data(name="Renamed Guide Co"))
        page = self.client.get(reverse("book_setup"))  # position stays here
        self.assertContains(page, 'value="Renamed Guide Co"')
        self.business.refresh_from_db()
        self.assertContains(
            page, onboarding.business_fingerprint(self.business))
        # Continuing over the saved step updates the one marker and advances.
        response = self._submit("continue", **self._business_data())
        self.assertRedirects(response, reverse("book_setup"))
        self.assertEqual(
            BookSetupStep.objects.filter(key="business_details").count(), 1)
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.current_step, "starting_path")


class StartingPathTests(GuideBase002):
    """Step 2 under DEC-ONBOARD-004: three real choices, durable and
    non-secret, with a separate migration reminder for the paths that
    leave history unimported."""

    def setUp(self):
        super().setUp()
        BookSetupStep.objects.create(setup=self.setup, key="business_details",
                                     data={"fingerprint": "saved-marker"})

    def _at_starting_path(self):
        self.setup.current_step = "starting_path"
        self.setup.save()

    def test_three_paths_are_offered(self):
        self._at_starting_path()
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Where are you starting?")
        self.assertContains(page, 'value="new"')
        self.assertContains(page, 'value="switch"')
        self.assertContains(page, 'value="billing_now"')
        self.assertContains(page, "starting a new business")
        self.assertContains(page, "switching from another system")
        self.assertContains(page, "I want to start billing now")
        self._assert_no_bookkeeping_records()

    def _choose(self, path):
        self._at_starting_path()
        return self._submit("exit", starting_path=path)

    def test_new_business_saves_the_choice_only(self):
        response = self._choose("new")
        self.assertRedirects(response, reverse("home"))
        marker = BookSetupStep.objects.get(setup=self.setup, key="starting_path")
        self.assertEqual(marker.data, {"starting_path": "new"})
        self.setup.refresh_from_db()
        self.assertNotEqual(self.setup.stage, BookSetup.STAGE_COMPLETED)
        page = self.client.get(reverse("home"))
        self.assertNotContains(page, "Migration reminder")
        self.business.refresh_from_db()
        self.assertEqual(self.business.name, "Guide demo book")
        self._assert_no_bookkeeping_records()  # no posting, no coverage change

    def test_billing_now_keeps_a_separate_visible_migration_reminder(self):
        response = self._choose("billing_now")
        self.assertRedirects(response, reverse("home"))
        page = self.client.get(reverse("home"))
        self.assertContains(page, "Migration reminder")
        self.assertContains(page, reverse("historical_backfill_queue"))
        self.assertContains(page, reverse("opening_checkpoint"))
        self._assert_no_bookkeeping_records()
        # The reminder is separate from the checklist: closing the checklist
        # later (a completion a later slice performs) keeps it visible.
        self.setup.refresh_from_db()
        self.setup.stage = BookSetup.STAGE_COMPLETED
        self.setup.save()
        page = self.client.get(reverse("home"))
        self.assertNotContains(page, "Guided setup — resume any time")
        self.assertContains(page, "Migration reminder")
        self.assertContains(page, reverse("historical_backfill_queue"))

    def test_switch_shows_the_guided_migration_links(self):
        response = self._choose("switch")
        self.assertRedirects(response, reverse("home"))
        page = self.client.get(reverse("home"))
        self.assertContains(page, "Migration — guided review")
        self.assertContains(page, reverse("historical_backfill_queue"))
        self.assertContains(page, reverse("opening_checkpoint"))
        self._assert_no_bookkeeping_records()

    def test_unknown_choice_is_refused_without_a_marker(self):
        response = self._choose("not-a-path")
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "Select a valid choice", status_code=422)
        self.assertEqual(
            BookSetupStep.objects.filter(key="starting_path").count(), 0)
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.revision, 0)

    def test_resume_rechecks_the_saved_choice(self):
        self._choose("switch")
        page = self.client.get(reverse("book_setup"))  # exit kept us here
        self.assertContains(page, 'value="switch"')
        self.assertContains(page, "checked")

    def test_revisiting_and_rechoosing_updates_the_single_marker(self):
        self._choose("new")
        response = self._submit("continue", starting_path="billing_now")
        self.assertRedirects(response, reverse("book_setup"))
        markers = BookSetupStep.objects.filter(key="starting_path")
        self.assertEqual(markers.count(), 1)
        self.assertEqual(markers.get().data, {"starting_path": "billing_now"})
        page = self.client.get(reverse("home"))
        self.assertContains(page, "Migration reminder")

    def test_step_save_through_continue_advances_and_keeps_one_marker(self):
        self._at_starting_path()
        response = self._submit("continue", starting_path="new")
        self.assertRedirects(response, reverse("book_setup"))
        self.setup.refresh_from_db()
        # M13-003 landed: the guide now advances to the invoice essentials
        # step instead of reporting the end of the registry here.
        self.assertEqual(self.setup.current_step, "invoice_essentials")
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Set up invoices")
        self.assertNotContains(page, "Setup complete")
        self.assertEqual(BookSetupStep.objects.count(), 3)

    def test_continue_without_the_step_fields_is_refused_not_faked(self):
        self._at_starting_path()
        response = self._submit("continue")
        self.assertRedirects(response, reverse("book_setup"),
                             fetch_redirect_response=False)
        page = self.client.get(response.url)
        self.assertContains(page, "did not arrive")
        self.assertEqual(
            BookSetupStep.objects.filter(key="starting_path").count(), 0)
