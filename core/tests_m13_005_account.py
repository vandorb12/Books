"""M13-005 slice A focused tests: the one optional payment account under
DEC-ONBOARD-007 (ONBOARDING_ROADMAP.md step 6).

Synthetic isolated data only (AGENTS.md / INFRA-001). Covers M13_TICKETS.md
005 acceptance for the account step:

- the account step follows first_week in the same dispatch and ends this
  update's registry without claiming completion;
- both ownership choices save with the existing account taxonomy
  (nickname, type, business or personal ownership) on the existing
  FinancialAccount definition record — the same record the Accounts pages
  manage — with no new accounting behavior;
- an existing active account is reused exactly as it is, never edited,
  re-typed or duplicated; a deactivated account is absent from the menu
  and fails a crafted choice; choose-and-add at once and a case-insensitive
  name match are refused without a second record;
- no credentials, account number, institution, last-4, opening balance or
  import field exists on the step, and no journal entry, posting, implicit
  opening zero, statement or coverage change happens; existing account
  records, balances-as-evidence and history are preserved;
- the marker stores only the stable account id with its labels, revisits
  prefill from it, and a saved account deactivated later is explained,
  not silently reused;
- Skip for now creates no account and records status skipped; a saved step
  cannot be re-skipped; stale revisions, partial POSTs and refused saves
  write nothing at all.
"""
import json

from django.urls import reverse

from .models import (BookSetup, BookSetupStep, FinancialAccount,
                     JournalEntry, PostingRecord)
from .tests_m13_004_week import WeekStepBase

STEP_KEY = "payment_account"


class AccountStepBase(WeekStepBase):
    """A book at step 6: steps 1-5 are saved, so the guide stands at the
    payment account step."""

    def setUp(self):
        super().setUp()  # at first_week with the client step saved
        self._submit("continue", **self._week_data(self._due_monday()))
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.current_step, STEP_KEY)

    def _account_data(self, **changes):
        data = {"account_choice": "", "new_account_name": "Business checking",
                "account_type": "checking", "ownership": "business"}
        data.update(changes)
        return data

    def _chosen_data(self, account, **changes):
        """Resubmission over the account this step already saved: the form
        comes back with the saved account selected, exactly as a revisit
        renders it."""
        data = self._account_data(account_choice=str(account.pk),
                                  new_account_name="")
        data.update(changes)
        return data

    def _account_marker(self):
        return BookSetupStep.objects.get(setup=self.setup, key=STEP_KEY)

    def _assert_no_posting(self):
        self.assertEqual(JournalEntry.objects.count(), 0)
        self.assertEqual(PostingRecord.objects.count(), 0)


class AccountFlowTests(AccountStepBase):
    """Registry position, both ownership choices and the no-fake-completion
    rule."""

    def test_arrives_after_first_week_and_offers_the_account_step(self):
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Where do customers usually send payments?")
        self.assertContains(page, "Choose an existing account")
        self.assertContains(page, "Or add an account by nickname")
        self.assertContains(page, "Who does this account belong to?")
        self.assertContains(page, 'value="skip" formnovalidate')
        self.assertContains(page, 'value="back" formnovalidate')
        self.assertContains(page, reverse("account_list"))

    def test_the_step_collects_no_credentials_or_account_details(self):
        page = self.client.get(reverse("book_setup"))
        for forbidden in ('name="last4"', 'name="institution"',
                          'name="balance"', 'name="account_number"',
                          'name="routing"', 'type="password"',
                          'name="username"'):
            self.assertNotContains(page, forbidden)

    def test_continue_adds_one_business_account_once(self):
        response, writes = self._writes(lambda: self._submit(
            "continue", **self._account_data()))
        self.assertRedirects(response, reverse("book_setup"))
        account = FinancialAccount.objects.get()
        self.assertEqual(account.name, "Business checking")
        self.assertEqual(account.account_type, "checking")
        self.assertEqual(account.ownership, "business")
        self.assertEqual(account.currency, "USD")
        self.assertEqual(account.institution, "")  # never collected here
        self.assertEqual(account.last4, "")
        self.assertTrue(account.is_active)
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.current_step, "")  # end of this update
        self.assertNotEqual(self.setup.stage, BookSetup.STAGE_COMPLETED)
        self.assertIsNone(self.setup.completed_at)
        self.assertEqual(BookSetupStep.objects.count(), 7)
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Every step available so far is saved")
        self.assertNotContains(page, "Setup complete")
        # The step may write its own account row, never a ledger, posting,
        # statement, invoice or week table, and no UPDATE to any account.
        for sql in writes:
            for table in ("core_journal", "core_postingrecord",
                          "core_statement", "core_invoice", "core_workweek",
                          "core_historical"):
                self.assertNotIn(table, sql)
            if "core_financialaccount" in sql:
                self.assertTrue(sql.strip().upper().startswith("INSERT"))
        self._assert_no_posting()  # no journal and no implicit opening zero

    def test_continue_saves_a_personal_payment_account(self):
        response = self._submit("continue", **self._account_data(
            new_account_name="Personal credit card",
            account_type="credit_card", ownership="personal"))
        self.assertRedirects(response, reverse("book_setup"))
        account = FinancialAccount.objects.get()
        self.assertEqual(account.ownership, "personal")
        self.assertEqual(account.account_type, "credit_card")
        marker = self._account_marker()
        self.assertEqual(marker.data["ownership"], "personal")
        self.assertEqual(marker.data["ownership_label"], "Personal")
        self._assert_no_posting()

    def test_fresh_continue_after_the_account_step_is_refused_not_faked(self):
        self._submit("continue", **self._account_data())
        response = self._submit("continue")  # nothing left in this update
        self.assertRedirects(response, reverse("book_setup"),
                             fetch_redirect_response=False)
        self.assertContains(self.client.get(response.url),
                            "Nothing is left to continue")
        self.assertEqual(FinancialAccount.objects.count(), 1)  # no second write
        self.assertEqual(BookSetupStep.objects.filter(key=STEP_KEY).count(), 1)

    def test_marker_stores_the_stable_id_and_no_secrets(self):
        self._submit("continue", **self._account_data())
        marker = self._account_marker()
        account = FinancialAccount.objects.get()
        self.assertEqual(marker.data["account_id"], account.pk)
        self.assertEqual(marker.data["account_name"], "Business checking")
        self.assertEqual(marker.data["account_type_label"], "Checking")
        dumped = json.dumps(marker.data).lower()
        for secret in ("password", "last4", "institution", "balance"):
            self.assertNotIn(secret, dumped)

    def test_exit_saves_the_account_and_keeps_place(self):
        response = self._submit("exit", **self._account_data())
        self.assertRedirects(response, reverse("home"))
        self.assertEqual(FinancialAccount.objects.count(), 1)
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.current_step, STEP_KEY)  # stayed here
        self.assertEqual(self._account_marker().status,
                         BookSetupStep.STATUS_SAVED)


class ChooseOrAddTests(AccountStepBase):
    """Existing accounts reused, explicit adds, refusal instead of
    duplication, and preserved records."""

    def test_reuse_without_submitting_the_new_account_ownership_radio(self):
        account = FinancialAccount.objects.create(
            name="Saved household", account_type="savings", ownership="personal")
        response = self._submit("continue", account_choice=str(account.pk),
                                new_account_name="", account_type="checking")
        self.assertRedirects(response, reverse("book_setup"))
        self.assertEqual(self._account_marker().data["account_id"], account.pk)
        self.assertEqual(FinancialAccount.objects.get().ownership, "personal")

    def test_existing_account_is_reused_and_left_untouched(self):
        existing = FinancialAccount.objects.create(
            name="Chase business checking", account_type="checking",
            ownership="business", institution="Chase", last4="4821")
        other = FinancialAccount.objects.create(
            name="Old savings", account_type="savings", ownership="personal",
            is_active=False)  # must not be "first-matched" or offered
        response = self._submit("continue", **self._account_data(
            account_choice=str(existing.pk), new_account_name=""))
        self.assertRedirects(response, reverse("book_setup"))
        self.assertEqual(FinancialAccount.objects.count(), 2)  # the pre-existing two only
        existing.refresh_from_db()
        self.assertEqual((existing.name, existing.account_type,
                          existing.ownership, existing.institution,
                          existing.last4, existing.is_active),
                         ("Chase business checking", "checking", "business",
                          "Chase", "4821", True))  # rule 5: nothing rewritten
        self.assertEqual(self._account_marker().data["account_id"], existing.pk)

    def test_deactivated_account_is_absent_and_cannot_be_chosen(self):
        dormant = FinancialAccount.objects.create(
            name="Closed account", account_type="checking",
            ownership="business", is_active=False)
        page = self.client.get(reverse("book_setup"))
        self.assertNotContains(page, f'<option value="{dormant.pk}"')
        response = self._submit("continue", **self._account_data(
            account_choice=str(dormant.pk), new_account_name=""))
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "Select a valid choice", status_code=422)
        self.assertFalse(self.setup.steps.filter(key=STEP_KEY).exists())
        self.assertEqual(FinancialAccount.objects.filter(
            pk=dormant.pk, is_active=False).count(), 1)  # preserved, not edited

    def test_choosing_and_adding_at_once_is_refused(self):
        existing = FinancialAccount.objects.create(
            name="Chase business checking", account_type="checking",
            ownership="business")
        response = self._submit("continue", **self._account_data(
            account_choice=str(existing.pk), new_account_name="Second checking"))
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "not both", status_code=422)
        self.assertEqual(FinancialAccount.objects.count(), 1)
        self.assertFalse(self.setup.steps.filter(key=STEP_KEY).exists())

    def test_adding_a_name_that_already_exists_is_refused_not_duplicated(self):
        FinancialAccount.objects.create(name="Business Checking",
                                        account_type="savings",
                                        ownership="personal")
        response = self._submit("continue", **self._account_data(
            new_account_name="business checking"))  # case-insensitive match
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "already exists", status_code=422)
        self.assertEqual(FinancialAccount.objects.count(), 1)  # no duplicate
        self.assertFalse(self.setup.steps.filter(key=STEP_KEY).exists())

    def test_a_new_account_needs_type_and_ownership(self):
        response = self._submit("continue", **self._account_data(
            account_type="", ownership=""))
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "Choose the account type", status_code=422)
        self.assertContains(response, "business or personal", status_code=422)
        self.assertEqual(FinancialAccount.objects.count(), 0)

    def test_a_new_account_needs_a_name_when_none_is_chosen(self):
        response = self._submit("continue", **self._account_data(
            new_account_name=""))
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "Choose an account or add a new one",
                            status_code=422)
        self.assertEqual(FinancialAccount.objects.count(), 0)

    def test_revisit_prefills_and_resubmission_reuses_the_same_account(self):
        self._submit("continue", **self._account_data())
        account = FinancialAccount.objects.get()
        self._submit("back")
        page = self.client.get(reverse("book_setup"))
        self.assertContains(
            page, f'<option value="{account.pk}" selected>Business checking</option>')
        response = self._submit("continue", **self._chosen_data(account))
        self.assertRedirects(response, reverse("book_setup"))
        self.assertEqual(FinancialAccount.objects.count(), 1)  # no second account
        markers = self.setup.steps.filter(key=STEP_KEY)
        self.assertEqual(markers.count(), 1)  # the revisit updated the one marker
        self.assertEqual(markers.get().data["account_id"], account.pk)

    def test_existing_accounts_are_listed_for_review(self):
        FinancialAccount.objects.create(name="Chase business checking",
                                        account_type="checking",
                                        ownership="business")
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Accounts already in this book")
        self.assertContains(page, "Chase business checking · Checking · Business")


class SkipAccountTests(AccountStepBase):
    """Skip for now: creates nothing, shows skipped, revisitable once."""

    def test_skip_creates_no_account_and_marks_the_step_skipped(self):
        response, writes = self._writes(lambda: self._submit("skip"))
        self.assertRedirects(response, reverse("book_setup"))
        for sql in writes:
            self.assertNotIn("core_financialaccount", sql)
        self.assertEqual(FinancialAccount.objects.count(), 0)
        marker = self._account_marker()
        self.assertEqual(marker.status, BookSetupStep.STATUS_SKIPPED)
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.current_step, "")  # end of this update
        self.assertNotEqual(self.setup.stage, BookSetup.STAGE_COMPLETED)
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "saved or skipped")
        self.assertNotContains(page, "Setup complete")
        page = self.client.get(reverse("home"))
        self.assertContains(page,
                            "Where do customers usually send payments? · skipped for now")

    def test_skipped_step_can_be_completed_on_revisit(self):
        self._submit("skip")
        self._submit("back")  # revisit the skipped step
        response = self._submit("continue", **self._account_data())
        self.assertRedirects(response, reverse("book_setup"))
        markers = self.setup.steps.filter(key=STEP_KEY)
        self.assertEqual(markers.count(), 1)
        self.assertEqual(markers.get().status, BookSetupStep.STATUS_SAVED)
        self.assertEqual(FinancialAccount.objects.count(), 1)

    def test_a_saved_step_cannot_be_re_skipped(self):
        self._submit("continue", **self._account_data())
        self._submit("back")  # revisit the saved step
        response = self._submit("skip")
        self.assertRedirects(response, reverse("book_setup"),
                             fetch_redirect_response=False)
        self.assertContains(self.client.get(response.url), "already saved")
        self.assertEqual(FinancialAccount.objects.count(), 1)
        self.assertEqual(self._account_marker().status,
                         BookSetupStep.STATUS_SAVED)


class RevalidationAndAtomicityTests(AccountStepBase):
    """Saved references are rechecked; stale or partial submissions write
    nothing."""

    def test_deactivated_saved_account_is_explained_not_silently_reused(self):
        self._submit("continue", **self._account_data())
        account = FinancialAccount.objects.get()
        FinancialAccount.objects.filter(pk=account.pk).update(is_active=False)
        self._submit("back")  # back from the end revisits the account step
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Books did not change or reuse it")
        self.assertNotContains(
            page, f'<option value="{account.pk}" selected>')
        response = self._submit("continue", **self._chosen_data(account))
        self.assertEqual(response.status_code, 422)  # active choices verified
        self.assertContains(response, "Select a valid choice", status_code=422)
        # The deactivated definition and its history stay exactly as they are.
        account.refresh_from_db()
        self.assertEqual((account.name, account.is_active),
                         ("Business checking", False))

    def test_partial_post_is_refused_with_nothing_saved(self):
        before = self.setup.revision
        response = self._submit("continue", account_choice="")
        self.assertRedirects(response, reverse("book_setup"),
                             fetch_redirect_response=False)
        self.assertContains(self.client.get(response.url), "did not arrive")
        self.assertEqual(FinancialAccount.objects.count(), 0)
        self.setup.refresh_from_db()
        self.assertEqual(self.setup.revision, before)
        self.assertFalse(self.setup.steps.filter(key=STEP_KEY).exists())

    def test_stale_continue_cannot_add_a_second_account(self):
        self._submit("continue", **self._account_data())
        stale = self._post("continue", 0, **self._account_data(
            new_account_name="Second checking"))
        self.assertEqual(stale.status_code, 409)
        self.assertContains(stale, "out of date", status_code=409)
        self.assertEqual(FinancialAccount.objects.count(), 1)
        self.assertEqual(BookSetupStep.objects.filter(key=STEP_KEY).count(), 1)

    def test_a_refused_save_is_atomic_and_keeps_prior_records(self):
        kept = FinancialAccount.objects.create(
            name="Existing card", account_type="credit_card",
            ownership="business", institution="Chase", last4="1234")
        response = self._submit("continue", **self._account_data(
            new_account_name="existing card"))  # duplicate name refused
        self.assertEqual(response.status_code, 422)
        self.assertEqual(FinancialAccount.objects.count(), 1)
        kept.refresh_from_db()
        self.assertEqual((kept.institution, kept.last4), ("Chase", "1234"))
        self.assertFalse(self.setup.steps.filter(key=STEP_KEY).exists())
        self._assert_no_posting()

    def test_the_step_leaves_other_accounts_and_history_as_they_are(self):
        before = list(FinancialAccount.objects.order_by("id").values_list(
            "id", "name", "account_type", "ownership", "institution",
            "last4", "is_active"))
        self._submit("continue", **self._account_data())
        after = list(FinancialAccount.objects.order_by("id").values_list(
            "id", "name", "account_type", "ownership", "institution",
            "last4", "is_active"))
        self.assertEqual(after[:len(before)], before)  # only the new row added
        self.assertEqual(len(after), len(before) + 1)
        self._assert_no_posting()
