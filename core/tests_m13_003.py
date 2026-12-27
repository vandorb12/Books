"""M13-003 focused tests: invoice essentials under DEC-ONBOARD-005.

Synthetic isolated data only (AGENTS.md / INFRA-001). Covers
M13_TICKETS.md 003 acceptance and ONBOARDING_ROADMAP.md step 3:

- step 3 follows starting_path in the same form/verify/apply dispatch;
- currency is a read-only display, never a field the guide can change;
- the existing Business defaults (default_payment_term, payment_to,
  late_payment_wording) are edited through their own validation, advanced
  settings start collapsed, and no automatic late fee is offered;
- a live sample invoice uses fictional customer and service details with
  the existing sender layout (templates/core/invoice_pdf.html); editing or
  clearing wording shows in the saved re-render;
- numbering is a read-only preview from core/finalize.py
  get_next_number_preview; conflicts (legacy numbers already used, a
  counter ahead of records) are visible with guidance to the existing
  numbering_setup review page;
- repeated previews, Back and stale retries consume no number, save no
  fictional client or service, create no invoice, PDF, reservation,
  sequence or ledger record, and preserve issued documents;
- the save is atomic with an invoice-default fingerprint recheck, so a
  stale tab cannot silently overwrite (rule 5), and a rejected edit can be
  corrected with the reissued token without a false conflict.

The terminal-step flow test was adapted when M13-004 landed: continuing
step 3 now hands off to the first client step instead of ending the
registry.
"""
from django.urls import reverse
from django.utils import timezone

from . import onboarding
from .models import (BookSetup, BookSetupStep, Business, Client, Engagement,
                     Invoice, InvoiceNumberReservation, InvoiceNumberSequence,
                     InvoicePDF, JournalEntry, LegacyInvoice, PostingRecord,
                     Service)
from .tests_m13_002 import GuideBase002

# Fictional sample values and preview numbering must never reach the
# database (ticket 003: "save no fictional clients or services").
NO_FICTION_OR_NUMBERING = (Client, Service, Engagement, Invoice, InvoicePDF,
                           InvoiceNumberSequence, InvoiceNumberReservation,
                           JournalEntry, PostingRecord)


class InvoiceStepBase(GuideBase002):
    """A book already at step 3, with steps 1-2 saved."""

    def setUp(self):
        super().setUp()  # at business_details with the notice saved
        BookSetupStep.objects.create(setup=self.setup, key="business_details",
                                     data={"fingerprint": "saved-marker"})
        BookSetupStep.objects.create(setup=self.setup, key="starting_path",
                                     data={"starting_path": "new"})
        self.setup.current_step = "invoice_essentials"
        self.setup.save()

    def _invoice_data(self, **changes):
        self.business.refresh_from_db()
        data = {field: getattr(self.business, field)
                for field in onboarding.INVOICE_FIELDS}
        data.update(changes)
        data["invoice_fingerprint"] = onboarding.invoice_fingerprint(self.business)
        return data

    def _assert_clean(self):
        for model in NO_FICTION_OR_NUMBERING:
            self.assertEqual(model.objects.count(), 0, model.__name__)


class InvoiceStepFlowTests(InvoiceStepBase):
    """Registry position, terminal handling and the no-fake-completion rule."""

    def test_arrives_after_starting_path_and_hands_off_to_the_client_step(self):
        self.setup.current_step = "starting_path"
        self.setup.save()
        response = self._submit("continue", starting_path="billing_now")
        self.assertRedirects(response, reverse("book_setup"))
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.current_step, "invoice_essentials")
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Set up invoices")
        # Continuing step 3 saves it and hands off to the M13-004 client
        # step (adapted when that step landed) without claiming completion.
        response = self._submit("continue", **self._invoice_data())
        self.assertRedirects(response, reverse("book_setup"))
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.current_step, "first_client")
        self.assertNotEqual(self.setup.stage, BookSetup.STAGE_COMPLETED)
        self.assertIsNone(self.setup.completed_at)
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Who do you work for?")
        self.assertNotContains(page, "Setup complete")
        self.assertEqual(BookSetupStep.objects.count(), 4)
        self._assert_clean()

    def test_partial_form_cannot_clear_saved_payment_instructions(self):
        self.business.payment_to = "Send a check"
        self.business.save()
        data = self._invoice_data()
        del data["payment_to"]
        response = self._submit("continue", **data)
        self.assertRedirects(response, reverse("book_setup"), fetch_redirect_response=False)
        self.assertContains(self.client.get(response.url), "did not arrive")
        self.business.refresh_from_db()
        self.assertEqual(self.business.payment_to, "Send a check")
        self.assertFalse(self.setup.steps.filter(key="invoice_essentials").exists())

    def test_continue_without_the_step_fields_is_refused_not_faked(self):
        response = self._submit("continue")
        self.assertRedirects(response, reverse("book_setup"),
                             fetch_redirect_response=False)
        self.assertContains(self.client.get(response.url), "did not arrive")
        self.assertEqual(
            BookSetupStep.objects.filter(key="invoice_essentials").count(), 0)
        self._assert_clean()

    def test_back_revisits_starting_path_then_returns_without_duplicates(self):
        response = self._submit("back")
        self.assertRedirects(response, reverse("book_setup"))
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Where are you starting?")
        self.setup.refresh_from_db()
        response = self._submit("continue", starting_path="new")
        self.assertRedirects(response, reverse("book_setup"))
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Set up invoices")
        self.assertEqual(BookSetupStep.objects.filter(key="starting_path").count(), 1)
        self.assertEqual(BookSetupStep.objects.filter(key="invoice_essentials").count(), 0)


class InvoiceStepFormTests(InvoiceStepBase):
    """Currency read-only, existing fields and validation, collapsed advanced."""

    def test_currency_is_a_read_only_display(self):
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Set up invoices")
        self.assertContains(page, "US dollar (USD)")
        self.assertContains(page, "Read-only for this book")
        self.assertNotContains(page, 'name="currency"')

    def test_existing_invoice_defaults_are_the_edited_fields(self):
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, 'name="default_payment_term"')
        self.assertContains(page, 'name="payment_to"')
        self.assertContains(page, 'name="late_payment_wording"')
        self.assertContains(page, "Net 15")  # the saved business default
        self.assertNotContains(page, 'type="password"')

    def test_advanced_settings_start_collapsed(self):
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "<summary>Advanced settings (optional)</summary>")
        self.assertNotContains(page, "<details open")

    def test_no_automatic_late_fee_is_offered(self):
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "never calculates or adds late fees automatically")
        self.assertNotContains(page, "5%")  # M0 contract omits the old overdue sentence

    def test_invalid_term_choice_is_refused_without_a_save(self):
        response = self._submit("exit", **self._invoice_data(
            default_payment_term="not-a-term", payment_to="Pay by check"))
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "Select a valid choice", status_code=422)
        self.business.refresh_from_db()
        self.assertEqual(self.business.payment_to, "")
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.revision, 0)
        self.assertEqual(
            BookSetupStep.objects.filter(key="invoice_essentials").count(), 0)

    def test_rejected_edits_can_be_corrected_without_a_false_conflict(self):
        # The copy-bound form and the reissued fingerprint token (002 pattern).
        data = self._invoice_data(default_payment_term="not-a-term")
        response = self._submit("exit", **data)
        self.assertEqual(response.status_code, 422)
        data["invoice_fingerprint"] = response.context["invoice_fingerprint"]
        data["default_payment_term"] = "net_30"
        self.assertRedirects(self._submit("exit", **data), reverse("home"))
        self.business.refresh_from_db()
        self.assertEqual(self.business.default_payment_term, "net_30")


class SampleInvoicePreviewTests(InvoiceStepBase):
    """Fictional customer and service, existing sender layout, live wording."""

    def _with_sender_block(self):
        self.business.postal_address = "123 Sample Street\nOakland, CA 94612"
        self.business.phone = "555-0100"
        self.business.contact_details = "books@example.test\nMon-Fri 9-5"
        self.business.save()

    def test_sample_shows_fictional_party_over_the_saved_sender_block(self):
        self._with_sender_block()
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Sample invoice")
        self.assertContains(page, "Fictional customer and service")
        self.assertContains(page, onboarding.SAMPLE_CUSTOMER)
        self.assertContains(page, onboarding.SAMPLE_SERVICE)
        self.assertContains(page, "From")
        self.assertContains(page, "Bill To")
        self.assertContains(page, "Guide demo book")
        self.assertContains(page, "123 Sample Street\nOakland, CA 94612")
        self.assertContains(page, "Phone: 555-0100")
        self.assertContains(page, 'id="sample-terms-label"')
        self._assert_clean()  # the sample saves no client or service

    def test_blank_optional_sample_rows_drop_out(self):
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, '<div id="sample-payment" hidden>')
        self.assertContains(page, '<div id="sample-late" hidden>')

    def test_wording_edits_save_and_render_in_the_sample(self):
        response = self._submit("exit", **self._invoice_data(
            payment_to="Pay by check to the mailing address",
            late_payment_wording="Please pay within the stated term.",
            default_payment_term="net_30"))
        self.assertRedirects(response, reverse("home"))
        page = self.client.get(reverse("book_setup"))  # exit kept us here
        self.assertContains(page, "Payment to: Pay by check to the mailing address")
        self.assertContains(page, "Please pay within the stated term.")
        self.assertContains(page, "Net 30")
        self.assertContains(page, 'id="sample-payment"')  # no longer hidden
        self.business.refresh_from_db()
        self.assertEqual(self.business.late_payment_wording,
                         "Please pay within the stated term.")

    def test_clearing_optional_wording_removes_it_from_the_sample(self):
        self.business.payment_to = "Pay by bank transfer"
        self.business.late_payment_wording = "Old wording."
        self.business.save()
        response = self._submit("exit", **self._invoice_data(
            payment_to="", late_payment_wording=""))
        self.assertRedirects(response, reverse("home"))
        self.business.refresh_from_db()
        self.assertEqual(self.business.payment_to, "")
        self.assertEqual(self.business.late_payment_wording, "")
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, '<div id="sample-payment" hidden>')
        self.assertContains(page, '<div id="sample-late" hidden>')


class NumberingPreviewTests(InvoiceStepBase):
    """Read-only preview, visible conflicts, review link, no reservation."""

    def test_preview_shows_the_next_number_and_consumes_nothing(self):
        year = timezone.localdate().year
        page = self._no_writes(lambda: self.client.get(reverse("book_setup")))
        self.assertContains(page, f"{year}-001")
        self.assertContains(page, "has not reserved or used this number")
        self.assertContains(page, "number not reserved")
        self.assertEqual(InvoiceNumberSequence.objects.count(), 0)
        self.assertEqual(InvoiceNumberReservation.objects.count(), 0)

    def test_legacy_numbers_already_in_use_are_visible_as_a_conflict(self):
        year = timezone.localdate().year
        client = Client.objects.create(name="Historical Client")
        LegacyInvoice.objects.create(
            client=client, original_id="L-7", number=f"{year}-007",
            evidence_source="synthetic test archive")
        page = self._no_writes(lambda: self.client.get(reverse("book_setup")))
        self.assertContains(page, f"{year}-008")  # continues past the archive
        self.assertContains(page, "Numbering conflict checked")
        self.assertContains(page, f"already use numbers up to {year}-007")
        self.assertEqual(InvoiceNumberSequence.objects.count(), 0)

    def test_a_counter_ahead_of_records_is_visible(self):
        year = timezone.localdate().year
        InvoiceNumberSequence.objects.create(year=year, last_number=9)
        page = self._no_writes(lambda: self.client.get(reverse("book_setup")))
        self.assertContains(page, f"{year}-010")
        self.assertContains(page, "Numbering conflict checked")
        self.assertContains(page, "will not be reused")

    def test_review_guidance_leads_to_the_existing_numbering_setup(self):
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, reverse("invoice_numbering_setup"))
        self.assertContains(page, "Review invoice numbering")

    def test_preview_visits_repeated_never_reserve_a_number(self):
        self._no_writes(lambda: self.client.get(reverse("book_setup")))
        self._no_writes(lambda: self.client.get(reverse("book_setup")))
        self._assert_clean()


class InvoiceSaveGuardTests(InvoiceStepBase):
    """Atomic save, fingerprint stale guard, marker data, no side effects."""

    def _settings_before(self):
        self.business.refresh_from_db()
        return (self.business.name, self.business.postal_address,
                self.business.phone, self.business.contact_details,
                self.business.currency, self.business.confirmation_weekday,
                self.business.confirmation_time, self.business.billing_cadence)

    def test_save_writes_only_the_invoice_fields_and_preserves_the_rest(self):
        self.business.postal_address = "9 Test Row\nOakland, CA"
        self.business.confirmation_weekday = "tue"
        self.business.save()
        before = self._settings_before()
        response, writes = self._writes(lambda: self._submit(
            "exit", **self._invoice_data(
                default_payment_term="net_30",
                payment_to="Pay by check",
                late_payment_wording="Review wording.")))
        self.assertRedirects(response, reverse("home"))
        self._assert_no_bookkeeping_writes(writes)
        self.business.refresh_from_db()
        self.assertEqual(self.business.default_payment_term, "net_30")
        self.assertEqual(self.business.payment_to, "Pay by check")
        self.assertEqual(self.business.late_payment_wording, "Review wording.")
        after = self._settings_before()
        self.assertEqual(before[:5], after[:5])  # sender block and currency
        self.assertEqual(before[5:], after[5:])  # schedule settings
        self._assert_clean()

    def test_stale_invoice_fingerprint_refuses_the_overwrite(self):
        stale_fingerprint = onboarding.invoice_fingerprint(self.business)
        Business.objects.filter(pk=self.business.pk).update(
            payment_to="Changed Elsewhere")
        data = self._invoice_data(payment_to="Old Tab Wording")
        data["invoice_fingerprint"] = stale_fingerprint
        response = self._submit("exit", **data)
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "changed since this page was opened",
                            status_code=409)
        self.business.refresh_from_db()
        self.assertEqual(self.business.payment_to, "Changed Elsewhere")
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.revision, 0)
        self.assertEqual(
            BookSetupStep.objects.filter(key="invoice_essentials").count(), 0)
        self._assert_clean()

    def test_stale_progress_revision_save_is_refused_without_writes(self):
        self.setup.revision = 4
        self.setup.save()
        response = self.client.post(reverse("book_setup"),
                                    {"action": "exit", "revision": "0",
                                     **self._invoice_data(payment_to="Too Late")})
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "out of date", status_code=409)
        self.business.refresh_from_db()
        self.assertEqual(self.business.payment_to, "")

    def test_saved_marker_carries_only_non_secret_reference_data(self):
        import json
        self._submit("exit", **self._invoice_data(payment_to="Pay by check"))
        marker = BookSetupStep.objects.get(setup=self.setup,
                                           key="invoice_essentials")
        self.assertEqual(marker.status, BookSetupStep.STATUS_SAVED)
        self.business.refresh_from_db()
        self.assertEqual(marker.data,
                         {"fingerprint": onboarding.invoice_fingerprint(self.business)})
        self.assertNotIn("password", json.dumps(marker.data).lower())

    def test_revisiting_and_rechoosing_updates_the_single_marker(self):
        self._submit("exit", **self._invoice_data(payment_to="First wording"))
        response = self._submit("exit", **self._invoice_data(payment_to="Second wording"))
        self.assertRedirects(response, reverse("home"))
        markers = BookSetupStep.objects.filter(key="invoice_essentials")
        self.assertEqual(markers.count(), 1)
        self.business.refresh_from_db()
        self.assertEqual(self.business.payment_to, "Second wording")

    def test_repeated_previews_back_and_retry_create_no_records(self):
        self.client.get(reverse("book_setup"))
        self._submit("back")
        self.client.get(reverse("book_setup"))
        stale = self._post("exit", 0, **self._invoice_data(payment_to="Stale"))
        self.assertEqual(stale.status_code, 409)
        self._assert_clean()
        self.business.refresh_from_db()
        self.assertEqual(self.business.payment_to, "")
