"""M6-004 correction slice: the guided correction page for one reviewed historical expense.

Controlling documents: ``M6_004_TICKET.md`` (guided correction of a supported historical
expense batch item, reusing the accepted backfill write boundary), ``M6_PROGRESS.md`` (the
correction gap: ``HistoricalBatchCorrection`` is payment-keyed, so the durable expense item
needed its own guided path), ``M0_POSTING_RULES.md`` rules 2/5/7 (an economic event posts
once; a posted record is corrected through an auditable action, never a silent overwrite;
payment and correction status are derived, never hand-set), ``M0_ACCOUNTING_CONTRACT.md``
and ``M0_CUTOVER_CONTRACT.md`` (a corrected event and its opening bridge stay balanced
against the verified anchor).

These tests drive the real routes through the test client — never the service directly —
because what the ticket asks to prove is the *page's* boundary:

* the GET and the preview POST write nothing at all;
* only the confirm POST reaches the ledger, and it reaches it through exactly one call to
  the accepted seam, with the item, the lines, the bridge and the anchor derived
  server-side;
* a forged, expired, cross-salted, wrong-actor, wrong-item, missing-token or
  changed-after-preview submission is refused with nothing recorded;
* an exact retry of a recorded confirmation records nothing new, while the same valid
   token replayed after its correction with a changed split, category or reason is
   refused as no longer matching the signed preview — never falsely reported as a replay
   because its digest matches the recorded correction;
* the accepted blockers (a formally locked period, recorded vendor refunds) refuse the
  guided page too, in the page's own words;
* a confirmed correction leaves readable old and new history, keeps the verified anchor
  balanced, and leaves the receipt history and its payment-keyed correction alone.

Synthetic fixtures only: no real books, no real statement rows, no network, no Git.
"""

from __future__ import annotations

import re
import uuid
from datetime import date

from django.contrib.auth.models import User
from django.core import signing
from django.test import Client, TestCase
from django.urls import reverse

from . import historical_batch as hb
from . import historical_batch_views as hbv
from . import historical_expense_correction_views as views
from . import historical_expense_corrections as hxcorr
from . import ledger_cutover as cv
from .expense_refunds import confirm_expense_refund, prepare_expense_refund
from .models import (
    EXPENSE_CLASS_BUSINESS,
    EXPENSE_CLASS_MIXED,
    EXPENSE_CLASS_PERSONAL,
    HistoricalExpenseBatchItem,
    HistoricalExpenseCorrection,
    HistoricalExpenseCorrectionImmutableError,
    JOURNAL_ENTRY_CORRECTION,
    JOURNAL_ENTRY_NORMAL,
    JOURNAL_ENTRY_REVERSAL,
    LedgerAccount,
    RECONCILIATION_LOCKED,
)
from .tests_m6_historical_expense import ANCHOR, FORWARD_DATE, PRE_ANCHOR
from .tests_m6_historical_expense_corrections import (
    REASON,
    HistoricalExpenseCorrectionTestBase,
)
from .tests_m6_historical_expense_history import BackfillHistoryFixtures

USER = "owner"
PASSWORD = "test-password-12345"
TOKEN_FIELD = re.compile(r'name="preview_token" value="([^"]+)"')
#: "the category the fixtures default to" is not the same as "no category at all".
_UNSET = object()


class GuidedCorrectionFixtures:
    """The signed-in owner, the route helpers and the one form every test posts.

    Mixed in, not a test case of its own. The form posts only what the page offers:
    the corrected use, the exact split, the expense category and the reason.
    """

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username=USER, password=PASSWORD)
        self.client.force_login(self.user)

    # --- routes -------------------------------------------------------------------
    def page(self, account, item):
        return reverse("historical_expense_correction", args=[account.pk, item.pk])

    def confirm_url(self, account, item):
        return reverse("historical_expense_correction_confirm", args=[account.pk, item.pk])

    def history(self, account):
        return reverse("historical_backfill_history", args=[account.pk])

    # --- the one form -------------------------------------------------------------
    def form_data(self, *, classification=EXPENSE_CLASS_MIXED, business="70.00",
                  personal="30.00", ledger=_UNSET, reason=REASON):
        ledger_obj = self.category if ledger is _UNSET else ledger
        return {
            "classification": classification,
            "expense_ledger": str(ledger_obj.pk) if ledger_obj is not None else "",
            "business_amount": business,
            "personal_amount": personal,
            "reason": reason,
        }

    def token_in(self, content):
        match = TOKEN_FIELD.search(content)
        self.assertIsNotNone(match, "the preview did not attach a signed preview token")
        return match.group(1)

    def preview_form(self, account, item, **kwargs):
        """Post the guided form and return (response, content, token).

        A preview that was refused carries no token, so ``token`` is ``None``.
        Named apart from the base fixtures' own ``preview(movement, request)``, which
        the expense fixtures use to confirm the batch this page then corrects."""
        response = self.client.post(self.page(account, item), self.form_data(**kwargs))
        content = response.content.decode("utf-8")
        match = TOKEN_FIELD.search(content)
        return response, content, (match.group(1) if match else None)

    def confirm_form(self, account, item, token, **kwargs):
        return self.client.post(self.confirm_url(account, item),
                                {**self.form_data(**kwargs), "preview_token": token})

    def follow(self, response):
        """Follow one redirect and return the page it landed on."""
        self.assertEqual(response.status_code, 302, response.headers.get("Location"))
        return self.client.get(response.url).content.decode("utf-8")

    # --- reads --------------------------------------------------------------------
    def expense_row(self, account):
        rows = [row for row in hb.historical_batch_backfill_history(account)
                if row["kind"] == "expense"]
        self.assertEqual(len(rows), 1)
        return rows[0]

    def correction_count(self):
        return HistoricalExpenseCorrection.objects.count()


class HistoricalExpenseCorrectionGuidedFlowTests(GuidedCorrectionFixtures,
                                                 BackfillHistoryFixtures,
                                                 HistoricalExpenseCorrectionTestBase):
    """The honest path: form, preview, confirm — one corrected event, one bridge revision."""

    def test_the_page_states_only_the_corrected_facts_and_holds_the_rest(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        before = self.counts()
        response = self.client.get(self.page(self.card, item))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8")
        # What stands, and the held facts it never offers to change.
        self.assertIn("This historical expense as it stands now", content)
        self.assertIn("$60.00 (5000)", content)
        self.assertIn("Facts this correction never changes", content)
        self.assertIn("refused by the reviewed seam", content)
        # A clean page reports no refusal and no recorded correction.
        self.assertNotIn("This correction was refused before anything was recorded", content)
        self.assertIn("No correction has been recorded against this expense", content)
        # No journal facts, no funding account and no date are offered anywhere.
        for offered in ("name=\"event_key\"", "name=\"revision\"", "name=\"entry_id\"",
                        "name=\"funding_account\"", "name=\"economic_date\"",
                        "name=\"effective_date\"", "name=\"amount_cents\"",
                        "name=\"anchor_balance_cents\"", "preview_token"):
            self.assertNotIn(offered, content)
        # The form is prefilled with exactly what currently stands.
        self.assertIn('value="mixed"', content)
        self.assertIn("$60.00", content)
        self.assertEqual(self.counts(), before, "the GET wrote something")
        self.assertEqual(self.correction_count(), 0)

    def test_the_preview_names_the_exact_effect_and_writes_nothing(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        before = self.counts()
        _response, content, token = self.preview_form(self.card, item)
        self.assertIsNotNone(token)
        # The exact linked reversal and replacement lines, the recomputed bridge, the
        # verified checkpoint, the affected periods and the refund guards are all named.
        self.assertIn("Preview — exactly what confirming this correction would record", content)
        self.assertIn("Reversal line — ledger account", content)
        self.assertIn("Replacement line — ledger account", content)
        self.assertIn("$60.00", content)
        self.assertIn("$70.00", content)
        self.assertIn("The opening bridge, and the verified anchor it keeps balanced", content)
        self.assertIn("Recorded refunds and issued billing guard this split", content)
        self.assertIn("Periods this correction touches", content)
        self.assertIn(str(item.event_key), content)
        # A preview is a read: nothing was corrected, posted, bridged or charted.
        self.assertEqual(self.counts(), before, "the preview wrote something")
        self.assertEqual(self.correction_count(), 0)
        self.assertEqual(self.chain(item.event_key), [(1, JOURNAL_ENTRY_NORMAL)])
        self.assertEqual(self.counts(), before)

    def test_confirming_the_preview_corrects_once_and_keeps_the_anchor_balanced(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        original_entry_id = item.entry_id
        original_bridge_entry_id = item.bridge_entry_id
        original_lines = self.entry_lines(original_entry_id)
        original_review = (item.expense_review.classification,
                           item.expense_review.business_cents,
                           item.expense_review.personal_cents)
        anchor_net_before = self.ledger_net("3000")
        checkpoint_before = cv.current_checkpoint_state(self.card)

        _response, _content, token = self.preview_form(self.card, item)
        response = self.confirm_form(self.card, item, token)
        landing = self.follow(response)

        recorded = HistoricalExpenseCorrection.objects.get(item=item)
        self.assertIn("Historical expense corrected once", landing)
        # One durable correction row, naming what stood before it.
        self.assertEqual(self.correction_count(), 1)
        self.assertEqual(recorded.previous_classification, EXPENSE_CLASS_MIXED)
        self.assertEqual(recorded.classification, EXPENSE_CLASS_MIXED)
        self.assertEqual(recorded.previous_business_cents, 6000)
        self.assertEqual(recorded.previous_personal_cents, 4000)
        self.assertEqual(recorded.business_cents, 7000)
        self.assertEqual(recorded.personal_cents, 3000)
        self.assertEqual(recorded.previous_expense_ledger_id, self.category.pk)
        self.assertEqual(recorded.expense_ledger_id, self.category.pk)
        self.assertEqual(recorded.economic_date, PRE_ANCHOR)
        self.assertEqual(recorded.amount_cents, 10000)
        self.assertEqual(recorded.event_key, item.event_key)
        self.assertEqual(recorded.reviewer, USER)
        self.assertEqual(recorded.reason, REASON)

        # The posting chain: original, its linked reversal, the corrected replacement.
        self.assertEqual(self.chain(item.event_key),
                         [(1, JOURNAL_ENTRY_NORMAL), (2, JOURNAL_ENTRY_REVERSAL),
                          (3, JOURNAL_ENTRY_CORRECTION)])
        replacement = self.current_entry(item.event_key)
        self.assertEqual(replacement.economic_date, PRE_ANCHOR)
        self.assert_balanced(replacement.pk)

        # The verified anchor is untouched: same checkpoint balance, same net at 3000.
        self.assertEqual(self.ledger_net("3000"), anchor_net_before)
        checkpoint_after = cv.current_checkpoint_state(self.card)
        self.assertEqual(checkpoint_after["closing_balance_cents"],
                         checkpoint_before["closing_balance_cents"])
        self.assertEqual(checkpoint_after["closing_date"], checkpoint_before["closing_date"])
        self.assertEqual(self.ledger_net(self.card_code), 0)

        # The original batch item, its accepted review and its original posting stand.
        item.refresh_from_db()
        self.assertEqual(item.entry_id, original_entry_id)
        self.assertEqual(item.bridge_entry_id, original_bridge_entry_id)
        self.assertEqual(self.entry_lines(original_entry_id), original_lines)
        self.assertEqual((item.expense_review.classification,
                          item.expense_review.business_cents,
                          item.expense_review.personal_cents), original_review)

        # The corrected row is immutable: no silent overwrite is available to a caller.
        with self.assertRaises(HistoricalExpenseCorrectionImmutableError):
            recorded.business_cents = 8000
            recorded.save()

    def test_a_confirmed_correction_reads_back_as_old_and_new_history(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        _response, _content, token = self.preview_form(self.card, item)
        self.follow(self.confirm_form(self.card, item, token))

        row = self.expense_row(self.card)
        self.assertTrue(row["corrected"])
        self.assertEqual(row["original_business_cents"], 6000)
        self.assertEqual(row["business_cents"], 7000)
        self.assertEqual(row["revision"], 3)

        content = self.client.get(self.history(self.card)).content.decode("utf-8")
        self.assertIn("Reviewed historical expense", content)
        self.assertIn("after a reviewed correction", content)
        self.assertIn("$60.00 (5000)", content)
        self.assertIn("Reviewed corrections of this source", content)
        self.assertIn("revision 1 → 3", content)
        # The guided page now reports the recorded ancestry too.
        again = self.client.get(self.page(self.card, item)).content.decode("utf-8")
        self.assertIn("Reviewed corrections recorded against this expense", again)
        self.assertIn("What the batch reviewed", again)

    def test_a_second_correction_appends_ancestry_and_never_rewrites_the_first(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        _response, _content, token = self.preview_form(self.card, item)
        self.follow(self.confirm_form(self.card, item, token))
        first = HistoricalExpenseCorrection.objects.get(item=item)

        _response, second_content, second_token = self.preview_form(
            self.card, item, business="50.00", personal="50.00")
        self.assertIsNotNone(second_token, second_content[-4000:])
        second_landing = self.follow(self.confirm_form(
            self.card, item, second_token, business="50.00", personal="50.00"))
        self.assertIn("Historical expense corrected once", second_landing)

        chain = list(HistoricalExpenseCorrection.objects.filter(item=item)
                    .order_by("revision").values_list("previous_revision", "revision"))
        self.assertEqual(chain, [(1, 3), (3, 5)])
        self.assertEqual(first.business_cents, 7000)
        self.assertEqual(self.expense_row(self.card)["business_cents"], 5000)
        # Re-proposing what already stands is refused, not quietly re-posted.
        _response, content, token = self.preview_form(
            self.card, item, business="50.00", personal="50.00")
        self.assertIsNone(token, "a no-op preview attached a confirm token")
        self.assertIn("Nothing to correct", content)
        self.assertEqual(self.correction_count(), 2)

    def test_the_page_never_accepts_browser_supplied_journal_or_anchor_facts(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        anchor_net_before = self.ledger_net("3000")
        card_net_before = self.ledger_net(self.card_code)
        checkpoint_before = cv.current_checkpoint_state(self.card)
        data = self.form_data()
        data.update({
            "event_key": "an-event-the-browser-invented",
            "revision": 99,
            "entry_id": self.category.pk,
            "account_id": self.draws.pk,
            "funding_account": self.personal_card.pk,
            "economic_date": ANCHOR.isoformat(),
            "amount_cents": 1,
            "anchor_balance_cents": 250000,
        })
        response = self.client.post(self.page(self.card, item), data)
        content = response.content.decode("utf-8")
        token = self.token_in(content)
        landing = self.follow(self.client.post(
            self.confirm_url(self.card, item), {**data, "preview_token": token}))

        recorded = HistoricalExpenseCorrection.objects.get(item=item)
        # Every one of those supplied facts was ignored: the seam derived the item, the
        # event, the lines, the date and the bridge, and the anchor is untouched.
        self.assertIn("Historical expense corrected once", landing)
        self.assertEqual(recorded.event_key, item.event_key)
        self.assertEqual(recorded.economic_date, PRE_ANCHOR)
        self.assertEqual(recorded.amount_cents, 10000)
        self.assertEqual(recorded.previous_expense_ledger_id, self.category.pk)
        self.assertEqual(recorded.expense_ledger_id, self.category.pk)
        self.assertEqual(self.ledger_net("3000"), anchor_net_before)
        self.assertEqual(self.ledger_net(self.card_code), card_net_before)
        checkpoint_after = cv.current_checkpoint_state(self.card)
        self.assertEqual(checkpoint_after["closing_balance_cents"],
                         checkpoint_before["closing_balance_cents"])
        self.assertEqual(checkpoint_after["closing_date"], checkpoint_before["closing_date"])
        self.assertEqual(self.chain(item.event_key),
                         [(1, JOURNAL_ENTRY_NORMAL), (2, JOURNAL_ENTRY_REVERSAL),
                          (3, JOURNAL_ENTRY_CORRECTION)])
        self.assertFalse(HistoricalExpenseCorrection.objects.filter(
            event_key="an-event-the-browser-invented").exists())

    def test_a_business_only_correction_needs_no_category_and_a_personal_one_posts_a_draw(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        _response, content, token = self.preview_form(
            self.card, item, classification=EXPENSE_CLASS_BUSINESS,
            business="100.00", personal="0.00")
        self.assertIsNotNone(token)
        self.assertIn("<strong>Business</strong>", content)
        self.assertIn("$100.00", content)
        self.follow(self.confirm_form(self.card, item, token,
                                 classification=EXPENSE_CLASS_BUSINESS,
                                 business="100.00", personal="0.00"))
        recorded = HistoricalExpenseCorrection.objects.get(item=item)
        self.assertEqual(recorded.classification, EXPENSE_CLASS_BUSINESS)
        self.assertEqual(recorded.business_cents, 10000)
        self.assertEqual(recorded.personal_cents, 0)
        self.assertIn(("5000", "debit", 10000),
                      self.entry_lines(self.current_entry(item.event_key).pk))

    def test_a_wholly_personal_correction_posts_the_owner_draw_and_no_category(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        _response, content, token = self.preview_form(
            self.card, item, classification=EXPENSE_CLASS_PERSONAL,
            business="0.00", personal="100.00", ledger=None)
        self.assertIsNotNone(token)
        self.assertIn("<strong>Personal</strong>", content)
        self.follow(self.confirm_form(
            self.card, item, token, classification=EXPENSE_CLASS_PERSONAL,
            business="0.00", personal="100.00", ledger=None))
        recorded = HistoricalExpenseCorrection.objects.get(item=item)
        self.assertEqual(recorded.classification, EXPENSE_CLASS_PERSONAL)
        self.assertEqual(recorded.business_cents, 0)
        self.assertEqual(recorded.personal_cents, 10000)
        self.assertIsNone(recorded.expense_ledger)
        lines = self.entry_lines(self.current_entry(item.event_key).pk)
        self.assertIn(("3200", "debit", 10000), lines)
        self.assertNotIn(("5000", "debit", 10000), lines)

    def test_a_split_that_does_not_add_up_to_the_recorded_gross_is_refused(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        before = self.counts()
        _response, content, token = self.preview_form(self.card, item,
                                                 business="70.00", personal="20.00")
        self.assertIsNone(token)
        self.assertIn("A correction never changes the total", content)
        self.assertIn("$100.00", content)
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.correction_count(), 0)
        self.assertEqual(self.chain(item.event_key), [(1, JOURNAL_ENTRY_NORMAL)])

    def test_a_mixed_split_with_a_zero_part_or_a_missing_category_is_refused(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        before = self.counts()
        # Mixed with a zero part.
        _response, content, token = self.preview_form(self.card, item,
                                                 business="100.00", personal="0.00")
        self.assertIsNone(token)
        self.assertIn("A mixed correction needs both parts above zero", content)
        # A business part with no expense category.
        _response, content, token = self.preview_form(self.card, item,
                                                 classification=EXPENSE_CLASS_BUSINESS,
                                                 business="100.00", personal="0.00",
                                                 ledger=None)
        self.assertIsNone(token)
        self.assertIn("needs an expense category", content)
        # A wholly business split that still carries a personal part.
        _response, content, token = self.preview_form(self.card, item,
                                                 classification=EXPENSE_CLASS_BUSINESS,
                                                 business="70.00", personal="30.00")
        self.assertIsNone(token)
        self.assertIn("A wholly business correction has no personal part", content)
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.correction_count(), 0)

    def test_the_receipt_history_and_its_payment_keyed_correction_are_untouched(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        self.checkpoint(self.bank)
        payments = self.confirm_receipts((20000, PRE_ANCHOR))
        bank_rows_before = hb.historical_batch_backfill_history(self.bank)
        self.assertEqual(len(bank_rows_before), 1)
        self.assertEqual(bank_rows_before[0]["kind"], "receipt")

        _response, _content, token = self.preview_form(self.card, item)
        self.follow(self.confirm_form(self.card, item, token))

        # The bank's receipt history is the same read as it was before this correction:
        # the expense correction touched nothing on the receipt side, on either account.
        self.assertEqual(hb.historical_batch_backfill_history(self.bank), bank_rows_before)
        self.assertEqual(HistoricalExpenseCorrection.objects.filter(
            item__batch__account=self.bank).count(), 0)
        self.assertTrue(self.expense_row(self.card)["corrected"])
        # The payment-keyed receipt correction page still works, unchanged, and reading
        # it is still not a correction path.
        before_counts = self.counts()
        response = self.client.get(reverse("historical_backfill_correction",
                                           args=[self.bank.pk, payments[0].pk]))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8")
        self.assertIn("Correct one backfilled source", content)
        self.assertNotIn("historical expense", content)
        self.assertEqual(self.counts(), before_counts, "reading the receipt page wrote")
        self.assertEqual(self.correction_count(), 1)


class HistoricalExpenseCorrectionPreviewGuardTests(GuidedCorrectionFixtures,
                                                   BackfillHistoryFixtures,
                                                   HistoricalExpenseCorrectionTestBase):
    """The confirmation boundary: only a genuine, current, own preview may be confirmed."""

    def test_both_routes_require_login_and_anonymous_visitors_record_nothing(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        before = self.counts()
        self.client.logout()
        for url, method in ((self.page(self.card, item), "get"),
                            (self.page(self.card, item), "post"),
                            (self.confirm_url(self.card, item), "get"),
                            (self.confirm_url(self.card, item), "post")):
            response = getattr(self.client, method)(
                url, self.form_data()) if method == "post" else self.client.get(url)
            self.assertEqual(response.status_code, 302)
            self.assertIn("login", response.url)
        self.assertEqual(self.correction_count(), 0)
        self.assertEqual(self.counts(), before)

    def test_the_confirm_route_refuses_a_get_and_a_post_without_csrf(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        before = self.counts()
        response = self.client.get(self.confirm_url(self.card, item))
        self.assertEqual(response.status_code, 405)

        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        page = csrf_client.get(self.page(self.card, item))
        self.assertEqual(page.status_code, 200)
        # The preview POST itself is refused without the token too: nothing is written.
        refused = csrf_client.post(self.page(self.card, item), self.form_data())
        self.assertEqual(refused.status_code, 403)
        refused = csrf_client.post(self.confirm_url(self.card, item), self.form_data())
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(self.correction_count(), 0)
        self.assertEqual(self.counts(), before)

    def test_a_missing_forged_or_cross_salted_preview_token_is_refused(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        before = self.counts()
        for forged in (
            "",
            "not-a-signed-token",
            signing.dumps({"version": 1, "account_id": self.card.pk, "item_id": item.pk,
                           "actor": USER, "request_id": str(uuid.uuid4()),
                           "classification": EXPENSE_CLASS_MIXED, "business_cents": 7000,
                           "personal_cents": 3000, "expense_ledger_id": self.category.pk,
                           "reason": REASON, "digest": "0" * 64},
                          salt="some-other-page-salt"),
            # A genuine token from the receipt-correction page's own salt.
            signing.dumps({"version": 1, "account_id": self.card.pk, "item_id": item.pk,
                           "actor": USER, "request_id": str(uuid.uuid4()),
                           "classification": EXPENSE_CLASS_MIXED, "business_cents": 7000,
                           "personal_cents": 3000, "expense_ledger_id": self.category.pk,
                           "reason": REASON, "digest": "0" * 64},
                          salt=hbv.CORRECTION_PREVIEW_SIGNER_SALT),
        ):
            response = self.confirm_form(self.card, item, forged)
            landing = self.follow(response)
            self.assertIn("never accepted", landing)
            self.assertEqual(self.correction_count(), 0)
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.chain(item.event_key), [(1, JOURNAL_ENTRY_NORMAL)])

    def test_a_preview_issued_for_another_owner_account_or_item_is_refused(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        before = self.counts()
        _response, _content, genuine = self.preview_form(self.card, item)
        payload = signing.loads(genuine, salt=views.PREVIEW_SIGNER_SALT)
        self.assertEqual(payload["actor"], USER)
        self.assertEqual(payload["item_id"], item.pk)
        self.assertEqual(payload["account_id"], self.card.pk)

        for field, other in (("actor", "someone-else"),
                             ("account_id", self.bank.pk),
                             ("item_id", item.pk + 4242)):
            forged_payload = dict(payload, **{field: other})
            response = self.confirm_form(self.card, item,
                                    signing.dumps(forged_payload, salt=views.PREVIEW_SIGNER_SALT))
            landing = self.follow(response)
            self.assertIn("different account, expense or signed-in owner", landing)
        self.assertEqual(self.correction_count(), 0)
        self.assertEqual(self.counts(), before)

    def test_an_expired_preview_is_refused_and_the_current_preview_still_works(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        _response, _content, token = self.preview_form(self.card, item)
        original_max_age = views.PREVIEW_MAX_AGE_SECONDS
        views.PREVIEW_MAX_AGE_SECONDS = -1
        try:
            landing = self.follow(self.confirm_form(self.card, item, token))
            self.assertIn("expired or missing preview token is never accepted", landing)
            self.assertEqual(self.correction_count(), 0)
        finally:
            views.PREVIEW_MAX_AGE_SECONDS = original_max_age
        # The same preview confirmed inside its window is accepted.
        self.follow(self.confirm_form(self.card, item, token))
        self.assertEqual(self.correction_count(), 1)

    def test_details_changed_after_the_preview_are_refused_before_anything_is_recorded(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        _response, _content, token = self.preview_form(self.card, item)
        before = self.counts()
        # The same token, but the posted amounts are no longer the previewed ones.
        landing = self.follow(self.confirm_form(self.card, item, token,
                                           business="99.00", personal="1.00"))
        self.assertIn("no longer match the details that were previewed", landing)
        self.assertEqual(self.correction_count(), 0)
        self.assertEqual(self.counts(), before)
        # A reason change is a changed reviewed fact too.
        landing = self.follow(self.confirm_form(self.card, item, token, reason="A different reason."))
        self.assertIn("no longer match the details that were previewed", landing)
        self.assertEqual(self.correction_count(), 0)
        # The previewed correction itself still confirms.
        self.follow(self.confirm_form(self.card, item, token))
        self.assertEqual(self.correction_count(), 1)

    def test_a_preview_that_no_longer_matches_the_books_is_refused_as_stale(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        _response, _content, stale_token = self.preview_form(self.card, item,
                                                        business="70.00", personal="30.00")
        # Something else corrects the item first, through the accepted seam.
        plan = self.prepare(item, classification=EXPENSE_CLASS_MIXED,
                            business_cents=5000, personal_cents=5000)
        self.confirm_correction(item, plan)
        self.assertEqual(self.correction_count(), 1)

        landing = self.follow(self.confirm_form(self.card, item, stale_token,
                                           business="70.00", personal="30.00"))
        self.assertIn("no longer matches the current anchor", landing)
        self.assertIn("Nothing was recorded", landing)
        # Only the correction that was actually confirmed stands.
        self.assertEqual(self.correction_count(), 1)
        row = HistoricalExpenseCorrection.objects.get(item=item)
        self.assertEqual(row.business_cents, 5000)
        self.assertEqual(self.expense_row(self.card)["business_cents"], 5000)

    def test_an_exact_retry_of_a_recorded_confirmation_records_nothing_new(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        _response, _content, token = self.preview_form(self.card, item)
        self.follow(self.confirm_form(self.card, item, token))
        recorded = HistoricalExpenseCorrection.objects.get(item=item)
        before = self.counts()
        chain_before = self.chain(item.event_key)

        for _ in range(3):
            landing = self.follow(self.confirm_form(self.card, item, token))
            self.assertIn("was already confirmed once", landing)
            self.assertIn("Nothing was corrected or bridged a second time", landing)

        self.assertEqual(self.correction_count(), 1)
        self.assertEqual(self.counts(), before, "a retry wrote something")
        self.assertEqual(self.chain(item.event_key), chain_before)
        recorded.refresh_from_db()
        self.assertEqual(recorded.business_cents, 7000)
        # The same request id through the service replays the same durable row.
        again = hxcorr.confirm_historical_expense_correction(
            item.pk, request_id=recorded.request_id,
            classification=recorded.classification,
            business_cents=recorded.business_cents,
            personal_cents=recorded.personal_cents,
            expense_ledger_id=recorded.expense_ledger_id,
            reviewer=USER, reason=recorded.reason,
            expected_digest=recorded.correction_signature)
        self.assertEqual(again.pk, recorded.pk)
        self.assertEqual(self.correction_count(), 1)

    def test_a_recorded_confirmation_replayed_with_changed_details_is_refused_not_replayed(
        self,
    ):
        """A valid token replayed after its correction must match the signed facts first.

        The replay review found that the confirm view consulted the recorded digest
        before comparing the submitted values to the signed preview, so a genuine,
        unexpired token replayed with a changed split, category or reason was falsely
        reported as the exact replay of the correction that already stood. The fix
        compares the submitted values with the signed preview before any digest is
        consulted, so a changed decision is refused as no longer matching the preview
        and never treated as a replay — while an unchanged exact retry is still
        recognized, because the comparison is against the signed facts, not the
        expense's now-changed current state.
        """
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        _response, _content, token = self.preview_form(self.card, item)
        self.follow(self.confirm_form(self.card, item, token))
        recorded = HistoricalExpenseCorrection.objects.get(item=item)
        # The signed preview (70/30 mixed in the default category) is now recorded.
        self.assertEqual(self.correction_count(), 1)
        self.assertEqual(recorded.business_cents, 7000)
        self.assertEqual(recorded.personal_cents, 3000)
        before = self.counts()
        chain_before = self.chain(item.event_key)
        expense_before = self.expense_row(self.card)

        # The same valid, unexpired token, but a changed split. The digest still
        # matches the recorded correction, yet the submitted facts do not match the
        # signed preview, so this is a refusal — never a false "already confirmed".
        landing = self.follow(self.confirm_form(self.card, item, token,
                                                business="99.00", personal="1.00"))
        self.assertIn("no longer match the details that were previewed", landing)
        self.assertNotIn("was already confirmed once", landing)
        self.assertEqual(self.correction_count(), 1)
        self.assertEqual(self.counts(), before, "a refused replay wrote something")
        self.assertEqual(self.chain(item.event_key), chain_before)
        self.assertEqual(self.expense_row(self.card), expense_before)

        # A changed expense category is a changed reviewed fact, refused the same way.
        fees = LedgerAccount.objects.get(code="5100")
        landing = self.follow(self.confirm_form(self.card, item, token, ledger=fees))
        self.assertIn("no longer match the details that were previewed", landing)
        self.assertNotIn("was already confirmed once", landing)
        self.assertEqual(self.correction_count(), 1)
        self.assertEqual(self.counts(), before)

        # A changed reason is refused too, with nothing further recorded.
        landing = self.follow(self.confirm_form(self.card, item, token,
                                                reason="A different reason."))
        self.assertIn("no longer match the details that were previewed", landing)
        self.assertNotIn("was already confirmed once", landing)
        self.assertEqual(self.correction_count(), 1)
        self.assertEqual(self.counts(), before)

        # The signed preview facts remain the authoritative ones the correction holds.
        recorded.refresh_from_db()
        self.assertEqual(recorded.business_cents, 7000)
        self.assertEqual(recorded.personal_cents, 3000)
        self.assertEqual(recorded.expense_ledger_id, self.category.pk)
        self.assertEqual(recorded.reason, REASON)
        self.assertEqual(self.expense_row(self.card)["business_cents"], 7000)

        # An unchanged exact retry of the same token is still recognized as the replay
        # of the correction that already stands, even though the expense's current
        # state now reflects that correction.
        landing = self.follow(self.confirm_form(self.card, item, token))
        self.assertIn("was already confirmed once", landing)
        self.assertIn("Nothing was corrected or bridged a second time", landing)
        self.assertEqual(self.correction_count(), 1)
        self.assertEqual(self.counts(), before, "the exact retry wrote something")
        self.assertEqual(self.chain(item.event_key), chain_before)

    def test_a_preview_shape_posted_straight_at_the_confirm_route_is_refused(self):
        # "Wrong action": the confirm route never previews, and it never accepts an
        # unpreviewed decision.
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        before = self.counts()
        landing = self.follow(self.client.post(self.confirm_url(self.card, item),
                                               self.form_data()))
        self.assertIn("preview the exact effect and confirm that preview", landing)
        self.assertEqual(self.correction_count(), 0)
        self.assertEqual(self.counts(), before)

    def test_a_correction_of_another_account_s_item_is_not_found(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        before = self.counts()
        # The item belongs to the card's batch: the bank's guided page does not offer it.
        for url in (self.page(self.bank, item), self.confirm_url(self.bank, item)):
            response = self.client.post(url, self.form_data()) if "confirm" in url \
                else self.client.get(url)
            self.assertEqual(response.status_code, 404)
        self.assertEqual(self.correction_count(), 0)
        self.assertEqual(self.counts(), before)


class HistoricalExpenseCorrectionBlockerTests(GuidedCorrectionFixtures,
                                              HistoricalExpenseCorrectionTestBase):
    """The accepted refusals reach the guided page in the page's own words."""

    def refund(self, item, *, business_cents, personal_cents):
        facts = {
            "request_id": uuid.uuid4(), "destination_account_id": self.card.pk,
            "received_on": FORWARD_DATE,
            "amount_cents": business_cents + personal_cents,
            "business_cents": business_cents, "personal_cents": personal_cents,
            "reason": "Vendor credited part of the order",
        }
        capture = item.expense_review.capture
        return confirm_expense_refund(
            capture.pk, **facts, actor="synthetic owner",
            expected_digest=prepare_expense_refund(capture.pk, **facts).digest)

    def test_a_formally_locked_period_refuses_the_preview_and_records_nothing(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        self.reconcile(self.card, RECONCILIATION_LOCKED)
        before = self.counts()
        _response, content, token = self.preview_form(self.card, item)
        self.assertIsNone(token, "a blocked correction attached a confirm token")
        self.assertIn("formally locked", content)
        self.assertIn("Nothing was recorded", content)
        self.assertIn("This correction was refused before anything was recorded", content)
        self.assertEqual(self.correction_count(), 0)
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.chain(item.event_key), [(1, JOURNAL_ENTRY_NORMAL)])

    def test_recorded_refunds_refuse_a_split_below_them_through_the_page(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        self.refund(item, business_cents=3000, personal_cents=2000)
        before = self.counts()
        _response, content, token = self.preview_form(self.card, item,
                                                 business="20.00", personal="80.00")
        self.assertIsNone(token)
        self.assertIn("recorded business refunds", content)
        self.assertIn("Nothing was recorded", content)
        fees = LedgerAccount.objects.get(code="5100")
        _response, content, token = self.preview_form(self.card, item, ledger=fees)
        self.assertIsNone(token)
        self.assertIn("recorded vendor refunds credited", content)
        self.assertEqual(self.correction_count(), 0)
        self.assertEqual(self.counts(), before)
        # A split that stays above the recorded refunds, in their own category, still works.
        _response, _content, token = self.preview_form(self.card, item,
                                                  business="50.00", personal="50.00")
        self.assertIsNotNone(token)
        self.follow(self.confirm_form(self.card, item, token, business="50.00", personal="50.00"))
        self.assertEqual(self.correction_count(), 1)
        self.assertEqual(self.expense_row(self.card)["business_cents"], 5000)

    def test_a_reanchored_account_refuses_the_correction_and_records_nothing(self):
        item = self.posted_item(self.card, 10000, business_cents=6000, personal_cents=4000)
        # The verified anchor the item's bridge was balanced against has moved: the
        # correction is refused by name, never silently re-balanced against the new one.
        cv.reanchor(
            account=self.card, new_anchor_date=date(2026, 9, 30),
            new_closing_balance_cents=120000, reviewer="synthetic owner",
            reason="A newer verified statement replaces the old anchor.",
            source_ref={"kind": "statement", "ref": "synthetic-reanchor-2026-09-30"})
        before = self.counts()
        _response, content, token = self.preview_form(self.card, item)
        self.assertIsNone(token, "a reanchored correction attached a confirm token")
        self.assertIn("opening anchor of Business card has moved", content)
        self.assertIn("Nothing was recorded", content)
        self.assertEqual(self.correction_count(), 0)
        self.assertEqual(self.counts(), before, "the refused correction wrote something")
        self.assertEqual(self.chain(item.event_key), [(1, JOURNAL_ENTRY_NORMAL)])
        self.assertEqual(self.expense_row(self.card)["business_cents"], 6000)

    def test_the_guided_page_never_posts_a_historical_expense_that_was_never_confirmed(self):
        # A register movement with no confirmed batch has no durable item, so the
        # guided correction has nothing to offer: the original confirmation stays
        # a separate, unoffered path.
        movement = self.movement(self.card, 10000)
        before = self.counts()
        self.assertEqual(HistoricalExpenseBatchItem.objects.count(), 0)
        response = self.client.get(reverse("historical_expense_correction",
                                           args=[self.card.pk, 1]))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.correction_count(), 0)
