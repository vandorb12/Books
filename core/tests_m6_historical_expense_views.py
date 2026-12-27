"""M6-004 (UI half): the owner-facing historical expense confirmation page, tested
through real HTTP against the accepted service.

Covered: a signed-in owner previews a pre-anchor register row and the page shows the
exact event lines, the separately dated opening bridge, the verified anchor facts
(date, closing balance, revision), the source-row lineage and the reviewed batch
identity the accepted ``core.statement_historical_expense`` command derived — and a
preview writes nothing at all; a mixed 60/40 card split and a cash purchase on
checking each confirm once, at the economic date the owner typed, through one
confirmation that lands on the account's reviewed backfill history; a wholly personal
purchase confirms with no category and no invented purpose; the purchase date is never
prefilled and a preview without it is refused; the split must equal the exact cents the
register row records; a business part needs a category and a purpose; a row that is not
spending in its own account, a post-anchor date, a personal ownership account, a missing
verified checkpoint, a formally locked range and a movement that already has a claim are
each shown with their own reason and issue no confirmation token; a row dated exactly on
the checkpoint's closing day is not blocked — the preview records the DEC-M6-ANCHOR-001
closing-balance question with the exact verified checkpoint facts and issues the
acknowledgement that answers it, so confirmation proceeds only when the owner ticks that
this activity is already inside the verified closing balance, the event and its bridge
both posting at that closing day without moving the verified balance; inclusion is never
inferred from the date, and an unticked same-day row stays in Needs Review; competing
candidates
require the explicit acknowledgement, and without it nothing is written and no candidate
is dismissed; a missing reason keeps the very preview that was reviewed; CSRF, a forged,
foreign-salt, expired, malformed or another movement's token, and a genuine token
replayed with a changed reviewed field are all refused before any write; a preview whose
source rows moved is refused as stale; confirming the same token again returns the
recorded claim without posting anything a second time; and no browser-supplied journal
line, event key, revision, batch key, anchor fact or capture token decides the posting.

Synthetic fixtures only: no real books, no real statement rows, no network.
"""

from __future__ import annotations

import html
import re

from django.contrib.auth.models import User
from django.core import signing
from django.urls import reverse
from django.utils import formats

from . import statement_classification as sc
from . import statement_classification_views as forward_views
from . import statement_historical_expense as hx
from . import statement_historical_expense_views as views
from .models import (
    EXPENSE_CLASS_BUSINESS,
    EXPENSE_CLASS_MIXED,
    EXPENSE_CLASS_PERSONAL,
    ExpenseCapture,
    ExpenseReview,
    HistoricalBackfillBatch,
    HistoricalExpenseBatchItem,
    JOURNAL_DIRECTION_CREDIT,
    JOURNAL_DIRECTION_DEBIT,
    JOURNAL_ENTRY_BRIDGE,
    JournalEntry,
    PostingRecord,
    RECONCILIATION_LOCKED,
    StatementMovementResolution,
)
from .tests_m6_historical_expense import (
    ANCHOR,
    FORWARD_DATE,
    OTHER_PRE_ANCHOR,
    PRE_ANCHOR,
    HistoricalExpenseTestBase,
)

USER = "owner"
PASSWORD = "test-password-12345"
PURPOSE = "Customer equipment"
REASON = "This register row is the purchase I made before the opening checkpoint."

TOKEN_FIELD = re.compile(r'name="token" value="([^"]+)"')
REVIEW_FIELD = re.compile(r'name="review_([a-z_]+)" value="([^"]*)"')
SIGNATURE_CELL = re.compile(
    r"Preview signature \(bound into the confirmation\)</th><td><code>([0-9a-f]{64})"
    r"</code>")
BATCH_CELL = re.compile(r"Reviewed batch identity</th><td><code>([^<]+)</code>")
DATE_INPUT = re.compile(r"<input[^>]*name=\"capture_date\"[^>]*>")

_UNSET = object()


class HistoricalExpenseViewTestBase(HistoricalExpenseTestBase):
    """The accepted service's own synthetic book, plus a signed-in owner and the page."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username=USER, password=PASSWORD)
        self.client.force_login(self.user)

    # --- the one route, and the page it renders ------------------------------------
    def url(self, movement):
        return reverse("statement_classify_historical", args=[movement.pk])

    def forward_url(self, movement):
        return reverse("statement_classify", args=[movement.pk])

    def history(self, account):
        return reverse("historical_backfill_history", args=[account.pk])

    def body(self, response):
        # unescaped so assertions read the wording the owner reads, not template escaping
        return html.unescape(response.content.decode("utf-8"))

    def page(self, movement):
        return self.client.get(self.url(movement))

    def post(self, movement, data):
        # Every refusal and every landing is a redirect here: follow it so the message
        # and the page the owner actually lands on are both readable.
        return self.client.post(self.url(movement), data, follow=True)

    def landed_on(self, response):
        self.assertTrue(response.redirect_chain, "the response never left this page")
        return response.redirect_chain[-1][0]

    # --- the reviewed-facts form --------------------------------------------------
    def form_data(self, *, classification=EXPENSE_CLASS_BUSINESS, business="",
                  personal="", ledger=_UNSET, capture_date=PRE_ANCHOR,
                  vendor="Old supplier", description="", purpose=PURPOSE):
        ledger_obj = self.category if ledger is _UNSET else ledger
        return {
            "action": "preview",
            "classification": classification,
            "business_amount": business,
            "personal_amount": personal,
            "expense_ledger": "" if ledger_obj is None else str(ledger_obj.pk),
            "capture_date": "" if capture_date is None else capture_date.isoformat(),
            "vendor": vendor,
            "description": description,
            "business_purpose": purpose,
        }

    def preview(self, movement, **kwargs):
        return self.post(movement, self.form_data(**kwargs))

    def business_preview(self, movement, *, business="795.00", **kwargs):
        return self.preview(movement, business=business, **kwargs)

    # --- the confirmation token and the reviewed facts it signs -------------------
    def token_of(self, response):
        match = TOKEN_FIELD.search(self.body(response))
        self.assertIsNotNone(match, "the preview attached no signed confirmation token")
        return match.group(1)

    def payload_of(self, response):
        return signing.loads(self.token_of(response), salt=views.PREVIEW_SIGNER_SALT)

    def assert_no_token(self, response):
        self.assertIsNone(
            TOKEN_FIELD.search(self.body(response)),
            "a preview this page cannot confirm still offered a confirmation token")

    def signature_of(self, response):
        match = SIGNATURE_CELL.search(self.body(response))
        self.assertIsNotNone(match, "the preview did not show its signature")
        return match.group(1)

    def batch_key_of(self, response):
        match = BATCH_CELL.search(self.body(response))
        self.assertIsNotNone(match, "the preview did not show the reviewed batch identity")
        return match.group(1)

    def reviewed_fields(self, response):
        found = {f"review_{name}": value
                 for name, value in REVIEW_FIELD.findall(self.body(response))}
        self.assertEqual(sorted(found), sorted(views.REVIEWED_FACT_FIELDS),
                         "the confirm form does not re-post every reviewed fact")
        return found

    def confirm(self, movement, preview_response, *, reason=REASON, acknowledge=False,
                token=_UNSET, **overrides):
        """Confirm the exact preview ``preview_response`` showed, through the page."""
        data = {"action": "confirm"}
        data.update(self.reviewed_fields(preview_response))
        data["token"] = self.token_of(preview_response) if token is _UNSET else token
        data["reason"] = reason
        if acknowledge:
            data["acknowledge"] = "1"
        data.update(overrides)
        return self.post(movement, data)

    def confirm_service(self, movement):
        """What the accepted command recorded for this movement, read back."""
        return StatementMovementResolution.objects.get(movement=movement)

    def event_entry(self, movement):
        """The journal entry of the posting the accepted command recorded."""
        return PostingRecord.objects.get(
            pk=self.confirm_service(movement).posting_id).entry

    def bridge_entry(self):
        return JournalEntry.objects.get(entry_type=JOURNAL_ENTRY_BRIDGE)


class HistoricalExpensePageTests(HistoricalExpenseViewTestBase):
    # --- the page itself: who may see it, and what a plain visit does -------------

    def test_anonymous_visitors_are_redirected_to_login(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        self.client.logout()
        before = self.counts()
        response = self.client.get(self.url(movement))
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])
        response = self.client.post(self.url(movement), self.form_data(business="795.00"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])
        self.assertEqual(self.counts(), before)

    def test_get_is_read_only_and_shows_identity_lineage_and_the_review_form(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        before = self.counts()
        body = self.body(self.page(movement))
        self.assertEqual(self.counts(), before, "a plain visit wrote something")
        self.assertIn("Business checking", body)
        self.assertIn("$-795.00", body)
        self.assertIn(str(PRE_ANCHOR), body)  # the statement date, as the row's own fact
        self.assertIn("original row", body)
        self.assertIn("synthetic.csv", body)
        self.assertIn("Preview this historical expense (reads only", body)
        # Nothing is previewed and nothing is confirmable on a plain visit.
        self.assertNotIn("Reviewed historical preview", body)
        self.assertNotIn('name="action" value="confirm"', body)
        self.assert_no_token(self.page(movement))
        # The purchase date is the owner's to type: the statement date is shown, never
        # placed in the field.
        field = DATE_INPUT.search(body)
        self.assertIsNotNone(field, "the review form does not ask for a purchase date")
        self.assertNotIn(PRE_ANCHOR.isoformat(), field.group(0))
        # And the page names the route it is not.
        self.assertIn(self.forward_url(movement), body)

    def test_the_forward_classification_page_links_to_this_route(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        body = self.body(self.client.get(self.forward_url(movement)))
        self.assertIn(self.url(movement), body)
        self.assertIn("before", body)  # the link says what this route is for

    def test_post_without_csrf_is_refused(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        before = self.counts()
        strict = self.client_class(enforce_csrf_checks=True)
        response = strict.post(self.url(movement), self.form_data(business="795.00"))
        self.assertEqual(response.status_code, 403)
        response = strict.post(self.url(movement), {
            "action": "confirm", "token": "x", "reason": REASON})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)

    # --- the preview: read-only, and exactly what the command would post -----------

    def test_preview_is_read_only_and_shows_the_exact_event_and_bridge(self):
        opening = self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        before = self.counts()
        response = self.business_preview(movement)
        body = self.body(response)
        self.assertEqual(self.counts(), before, "the preview wrote something")
        self.assertIn("Reviewed historical preview", body)
        # The event lines, derived by the service from the register row and the chart.
        self.assertIn(f"{JOURNAL_DIRECTION_DEBIT} 5000 79500 cents", body)
        self.assertIn(f"{JOURNAL_DIRECTION_CREDIT} {self.bank_code} 79500 cents", body)
        # The bridge is separately dated at the anchor and balance-only.
        self.assertIn(f"dated at the anchor {ANCHOR.isoformat()}", body)
        self.assertIn(f"{JOURNAL_DIRECTION_CREDIT} 3000 79500 cents", body)
        # The anchor facts come from the verified checkpoint, never from the form.
        self.assertIn(f"anchor {ANCHOR.isoformat()} · checkpoint revision "
                      f"{opening.revision}", body)
        self.assertIn("verified closing balance 100000 cents", body)
        # The row lineage and the register-derived capture identity.
        self.assertIn(f"row {movement.original_row_id} (original row)", body)
        self.assertIn(f"token <code>{sc.CAPTURE_TOKEN_PREFIX}-{movement.pk}</code>", body)
        # The confirmation's own linked-row list names the same original row.
        self.assertIn(
            f"Statement rows this confirmation links</th><td>\n      row "
            f"{movement.original_row_id} (original)", body)
        # A confirmable preview offers exactly one confirmation, bound to this preview.
        self.assertIn("Confirm exactly this previewed historical expense", body)
        self.assertIn(self.signature_of(response), body)
        self.assertIn(self.batch_key_of(response), body)
        self.assertEqual(self.counts(), before, "the preview wrote something")

    def test_preview_shows_the_typed_economic_date_and_never_assumes_the_statement_date(
            self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        response = self.business_preview(movement, capture_date=OTHER_PRE_ANCHOR)
        body = self.body(response)
        self.assertIn(f"{OTHER_PRE_ANCHOR} — the economic date this event posts at", body)
        # The statement date is shown the way the page shows it: a localized date, as
        # the row's own fact, never placed in the purchase-date field.
        self.assertIn(f"the statement date {formats.date_format(movement.statement_date)} "
                      "is shown above and is never assumed", body)
        self.assertEqual(self.payload_of(response)["capture_date"],
                         OTHER_PRE_ANCHOR.isoformat())

    def test_the_purchase_date_must_be_typed_and_a_preview_without_it_is_refused(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        before = self.counts()
        refused = self.business_preview(movement, capture_date=None)
        body = self.body(refused)
        self.assertIn("This field is required", body)
        self.assertNotIn("Reviewed historical preview", body)
        self.assert_no_token(refused)
        self.assertEqual(self.counts(), before)

    def test_the_split_must_equal_the_exact_cents_the_register_row_records(self):
        self.checkpoint(self.card, balance=0)
        movement = self.movement(self.card, 10000, description="Copier rental")
        before = self.counts()
        refused = self.preview(movement, classification=EXPENSE_CLASS_MIXED,
                               business="50.00", personal="30.00", vendor="Copier rental")
        body = self.body(refused)
        self.assertIn("must add up to the exact 10000 cents", body)
        self.assert_no_token(refused)
        # An over-split is refused the same way: the page never rounds or guesses.
        refused = self.preview(movement, classification=EXPENSE_CLASS_MIXED,
                               business="70.00", personal="40.00", vendor="Copier rental")
        self.assertIn("must add up to the exact 10000 cents", self.body(refused))
        self.assertEqual(self.counts(), before)

    def test_a_business_part_needs_a_category_and_a_business_purpose(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        before = self.counts()
        refused = self.business_preview(movement, ledger=None)
        self.assertIn("A business part needs an expense category", self.body(refused))
        self.assert_no_token(refused)
        refused = self.business_preview(movement, purpose="")
        self.assertIn("needs its own purpose", self.body(refused))
        self.assert_no_token(refused)
        self.assertEqual(self.counts(), before)

    def test_a_vendor_or_a_description_is_required(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="")
        before = self.counts()
        refused = self.business_preview(movement, vendor="", description="")
        self.assertIn("Enter a vendor or a description", self.body(refused))
        self.assert_no_token(refused)
        self.assertEqual(self.counts(), before)

    # --- the confirmation: the only write, and only through the accepted command ---

    def test_a_pre_anchor_cash_purchase_confirms_once_at_its_typed_date(self):
        opening = self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        response = self.business_preview(movement, capture_date=OTHER_PRE_ANCHOR)
        before = self.counts()
        confirmed = self.confirm(movement, response)
        self.assertEqual(self.landed_on(confirmed), self.history(self.bank))
        body = self.body(confirmed)
        self.assertIn("Historical expense confirmed", body)
        self.assertIn(str(OTHER_PRE_ANCHOR), body)
        self.assertIn(self.batch_key_of(response), body)
        self.assertIn("so that checkpoint's verified closing balance is exactly what it "
                      "was before", body)
        after = self.counts()
        self.assertEqual(after["captures"], before["captures"] + 1)
        self.assertEqual(after["reviews"], before["reviews"] + 1)
        self.assertEqual(after["claims"], before["claims"] + 1)
        self.assertEqual(after["batches"], before["batches"] + 1)
        self.assertEqual(after["postings"], before["postings"] + 2)
        self.assertEqual(after["bridges"], before["bridges"] + 1)
        self.assertEqual(after["lines"], before["lines"] + 4)
        self.assertEqual(after["evidence"], before["evidence"] + 1)
        # The event posts at the date the owner named; the bridge at the verified anchor.
        self.assertEqual(self.event_entry(movement).economic_date, OTHER_PRE_ANCHOR)
        self.assertEqual(self.bridge_entry().economic_date, ANCHOR)
        self.assert_balanced(JournalEntry.objects.get(
            entry_type=JOURNAL_ENTRY_BRIDGE).pk)
        # The durable batch names the checkpoint it posted behind, not the browser.
        batch = HistoricalBackfillBatch.objects.get(account=self.bank)
        self.assertEqual(batch.batch_key, self.batch_key_of(response))
        self.assertEqual(batch.review_signature, self.signature_of(response))
        self.assertEqual(batch.anchor_date, ANCHOR)
        self.assertEqual(batch.anchor_balance_cents, 100000)
        self.assertEqual(batch.anchor_revision, opening.revision)
        self.assertEqual(self.ledger_net(self.bank_code), 100000)
        self.assertEqual(self.ledger_net("5000"), 79500)

    def test_a_mixed_business_card_split_confirms_the_exact_split_and_keeps_the_anchor(
            self):
        # $100 charged on the business card before the anchor: 60% business, 40% personal.
        self.checkpoint(self.card, balance=0)
        movement = self.movement(self.card, 10000, description="Copier rental")
        response = self.preview(movement, classification=EXPENSE_CLASS_MIXED,
                                business="60.00", personal="40.00", vendor="Copier rental")
        body = self.body(response)
        self.assertIn(f"{JOURNAL_DIRECTION_DEBIT} 5000 6000 cents", body)
        self.assertIn(f"{JOURNAL_DIRECTION_DEBIT} 3200 4000 cents", body)
        self.assertIn(f"{JOURNAL_DIRECTION_CREDIT} {self.card_code} 10000 cents", body)
        self.assertIn("mixed purchase: both parts are recorded, in exact dollars", body)
        before = self.counts()
        confirmed = self.confirm(movement, response)
        self.assertEqual(self.landed_on(confirmed), self.history(self.card))
        self.assertIn("$60.00 business and $40.00 personal", self.body(confirmed))
        self.assertEqual(self.counts()["postings"], before["postings"] + 2)
        # The whole charge credits the card the movement names; the personal part is a draw.
        self.assertEqual(self.ledger_net(self.card_code), 0)
        self.assertEqual(self.ledger_net("5000"), 6000)
        self.assertEqual(self.ledger_net("3200"), 4000)
        review = ExpenseReview.objects.get()
        self.assertEqual(review.classification, EXPENSE_CLASS_MIXED)
        self.assertEqual(review.business_cents, 6000)
        self.assertEqual(review.personal_cents, 4000)
        self.assertEqual(review.funding_account, self.card)

    def test_a_wholly_personal_purchase_confirms_with_no_category_and_no_invented_purpose(
            self):
        # Personal use of business-card funds: an owner draw, with no business purpose asked.
        self.checkpoint(self.card, balance=0)
        movement = self.movement(self.card, 5000, description="Groceries")
        response = self.preview(movement, classification=EXPENSE_CLASS_PERSONAL,
                                personal="50.00", ledger=None, purpose="",
                                vendor="Groceries")
        body = self.body(response)
        self.assertIn("none — this purchase has no business part", body)
        self.assertIn(hx.PERSONAL_PURPOSE_TEXT, body)
        self.assertIn(f"{JOURNAL_DIRECTION_DEBIT} 3200 5000 cents", body)
        # A reviewed 0 cent business part must survive the round trip as 0, not as blank.
        fields = self.reviewed_fields(response)
        self.assertEqual(fields["review_classification"], EXPENSE_CLASS_PERSONAL)
        self.assertEqual(fields["review_business_cents"], "0")
        self.assertEqual(fields["review_personal_cents"], "5000")
        self.assertEqual(fields["review_expense_ledger_id"], "")
        before = self.counts()
        confirmed = self.confirm(movement, response)
        self.assertIn("Historical expense confirmed", self.body(confirmed))
        self.assertEqual(self.counts()["captures"], before["captures"] + 1)
        review = ExpenseReview.objects.get()
        self.assertEqual(review.business_cents, 0)
        self.assertEqual(review.personal_cents, 5000)
        self.assertIsNone(review.expense_ledger)
        self.assertEqual(self.ledger_net("3200"), 5000)
        self.assertEqual(self.ledger_net(self.card_code), 0)

    def test_a_confirmed_historical_expense_appears_on_the_backfill_history_page(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        response = self.business_preview(movement)
        confirmed = self.confirm(movement, response)
        batch_key = self.batch_key_of(response)
        body = self.body(self.client.get(self.history(self.bank)))
        self.assertIn(batch_key, body)
        self.assertIn(str(ANCHOR), body)

    def test_confirming_the_same_token_again_replays_the_recorded_claim(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        response = self.business_preview(movement)
        confirmed = self.confirm(movement, response)
        self.assertIn("Historical expense confirmed", self.body(confirmed))
        after_first = self.counts()
        claim = self.confirm_service(movement)
        again = self.confirm(movement, response)  # same token, same reviewed facts
        self.assertEqual(self.landed_on(again), self.history(self.bank))
        body = self.body(again)
        self.assertIn("already recorded", body)
        self.assertIn("Nothing was posted or bridged a second time", body)
        self.assertEqual(self.counts(), after_first)
        self.assertEqual(self.confirm_service(movement), claim)
        self.assertEqual(StatementMovementResolution.objects.count(), 1)

    # --- refusals that keep the row in Needs Review and issue no token -------------

    def test_a_row_that_is_not_spending_in_its_own_account_is_not_offered_as_a_purchase(
            self):
        self.checkpoint(self.bank)
        self.checkpoint(self.card, balance=0)
        arriving = self.movement(self.bank, 4000, description="Client payment")
        body = self.body(self.page(arriving))
        self.assertIn("not a purchase in Business checking", body)
        self.assertIn("open the match page", body)
        self.assertNotIn('name="action" value="preview"', body)
        # Even a crafted submit is refused by the accepted command, with its own reason:
        # the preview shows the blocking reason and offers no confirmation.
        card_payment = self.movement(self.card, -4000, description="Card payment")
        before = self.counts()
        refused = self.business_preview(arriving, business="40.00")
        body = self.body(refused)
        self.assertIn("money arriving is a receipt, a refund or a transfer side, "
                      "never a purchase", body)
        self.assertIn("cannot be posted as a historical expense as it stands", body)
        self.assert_no_token(refused)
        refused = self.business_preview(card_payment, business="40.00")
        self.assertIn("cannot be posted as a historical expense as it stands",
                      self.body(refused))
        self.assert_no_token(refused)
        self.assertEqual(self.counts(), before)

    def test_a_post_anchor_date_is_refused_and_named_to_the_forward_path(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, on=FORWARD_DATE,
                                 description="Current supplier")
        before = self.counts()
        response = self.business_preview(movement, capture_date=FORWARD_DATE)
        body = self.body(response)
        self.assertIn("forward review path", body)
        self.assertIn("stays in Needs Review", body)
        self.assertIn(self.forward_url(movement), body)
        self.assert_no_token(response)
        self.assertNotIn(f"{JOURNAL_DIRECTION_DEBIT} 5000 79500 cents", body)
        self.assertEqual(self.counts(), before)

    def test_a_checkpoint_day_row_is_offered_with_the_reviewed_closing_balance_decision(
            self):
        # DEC-M6-ANCHOR-001: a row dated exactly on the checkpoint's closing day is no
        # longer refused as an un-postable limitation. The preview records the exact
        # closing-balance question that decision asks, names the verified checkpoint facts
        # it was weighed against, and issues the acknowledgement that answers it; the page
        # shows that question and its own checkbox instead of inventing a rule or reporting
        # a route limitation.
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, on=ANCHOR, description="Closing day")
        before = self.counts()
        response = self.business_preview(movement, capture_date=ANCHOR)
        body = self.body(response)
        # The question the accepted service asked, with the exact verified checkpoint facts.
        self.assertIn("it needs your reviewed decision", body)
        self.assertIn("it is already inside that verified closing position", body)
        self.assertIn("DEC-M6-ANCHOR-001", body)
        self.assertIn("verified closing balance 100000 cents", body)
        # Inclusion is never inferred from the date alone: the page says so and asks.
        self.assertIn("inclusion is never inferred", body)
        self.assertIn("stays in Needs Review", body)
        self.assertIn('name="acknowledge_closing_balance"', body)
        # The same-day preview is confirmable: it issues a token carrying the
        # acknowledgement it issued, and shows the event and its bridge both dated at the
        # closing day, so the verified balance is not moved.
        payload = self.payload_of(response)
        self.assertTrue(payload["closing_balance_review"])
        self.assertIsNotNone(payload["closing_balance_ack"])
        self.assertRegex(payload["closing_balance_ack"], r"\A[0-9a-f]{64}\Z")
        self.assertIn(f"{JOURNAL_DIRECTION_DEBIT} 5000 79500 cents", body)
        self.assertIn(f"dated at the anchor {ANCHOR.isoformat()}", body)
        # The old "current limitation / cannot be posted / support is completed" framing is
        # gone: this is the contract's reviewed decision, not a route limitation or a rule
        # this page invented, and it is not labelled an unresolved decision.
        self.assertNotIn("current limitation of the accepted routes", body)
        self.assertNotIn("checkpoint-day support is completed", body)
        self.assertNotIn("currently cannot be posted", body)
        self.assertNotIn("OPEN decision", body)
        self.assertNotIn("until that decision is recorded", body)
        self.assertEqual(self.counts(), before, "the same-day preview wrote something")

    # --- the same-day confirmation and its closing-balance acknowledgement -----------

    def test_a_same_day_confirmation_without_the_acknowledgement_is_refused(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, on=ANCHOR, description="Closing day")
        response = self.business_preview(movement, capture_date=ANCHOR)
        before = self.counts()
        refused = self.confirm(movement, response)  # the checkbox is left unticked
        body = self.body(refused)
        self.assertIn("Tick the acknowledgement that you checked the statement", body)
        self.assertIn("inclusion was not inferred from the date", body)
        # The very preview reviewed is kept, with the same signature and acknowledgement.
        self.assertIn("Reviewed historical preview", body)
        self.assertIn('name="acknowledge_closing_balance"', body)
        self.assertEqual(self.signature_of(refused), self.signature_of(response))
        self.assertEqual(self.payload_of(refused), self.payload_of(response))
        self.assertEqual(self.counts(), before,
                        "an unacknowledged same-day confirmation wrote")
        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        self.assertEqual(HistoricalBackfillBatch.objects.count(), 0)

    def test_a_same_day_confirmation_with_the_acknowledgement_posts_at_the_closing_day(
            self):
        opening = self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, on=ANCHOR, description="Closing day")
        response = self.business_preview(movement, capture_date=ANCHOR)
        before = self.counts()
        confirmed = self.confirm(movement, response, acknowledge_closing_balance="1")
        self.assertEqual(self.landed_on(confirmed), self.history(self.bank))
        body = self.body(confirmed)
        self.assertIn("Historical expense confirmed", body)
        self.assertIn("already inside the statement closing balance verified at", body)
        self.assertIn(str(ANCHOR), body)
        after = self.counts()
        self.assertEqual(after["captures"], before["captures"] + 1)
        self.assertEqual(after["reviews"], before["reviews"] + 1)
        self.assertEqual(after["claims"], before["claims"] + 1)
        self.assertEqual(after["batches"], before["batches"] + 1)
        self.assertEqual(after["postings"], before["postings"] + 2)
        self.assertEqual(after["bridges"], before["bridges"] + 1)
        self.assertEqual(after["lines"], before["lines"] + 4)
        # Event and bridge both stand on the closing day; the verified balance is unchanged.
        self.assertEqual(self.event_entry(movement).economic_date, ANCHOR)
        self.assertEqual(self.bridge_entry().economic_date, ANCHOR)
        self.assert_balanced(self.bridge_entry().pk)
        self.assertEqual(self.ledger_net(self.bank_code), 100000)
        self.assertEqual(self.ledger_net("5000"), 79500)
        # The durable batch item records the reviewed decision and the exact acknowledgement
        # the preview signed — recorded from the decision, never inferred from the date.
        item = HistoricalExpenseBatchItem.objects.get(movement=movement)
        self.assertTrue(item.reviewed_in_closing_balance)
        self.assertEqual(item.closing_balance_acknowledgement,
                         self.payload_of(response)["closing_balance_ack"])
        batch = HistoricalBackfillBatch.objects.get(account=self.bank)
        self.assertEqual(batch.anchor_date, ANCHOR)
        self.assertEqual(batch.anchor_revision, opening.revision)

    def test_a_tampered_closing_balance_acknowledgement_in_the_token_is_refused(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, on=ANCHOR, description="Closing day")
        response = self.business_preview(movement, capture_date=ANCHOR)
        before = self.counts()
        # The genuine token, but its signed closing-balance acknowledgement replaced with a
        # forged digest: the re-posted reviewed fields still match, so the service is asked
        # and refuses the acknowledgement the current preview does not issue.
        payload = dict(self.payload_of(response))
        payload["closing_balance_ack"] = "0" * 64
        refused = self.confirm(movement, response, acknowledge_closing_balance="1",
                               token=signing.dumps(payload, salt=views.PREVIEW_SIGNER_SALT))
        self.assertIn("is not the acknowledgement the current preview issues",
                      self.body(refused))
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        # Flipping the signed flag off never removes the question either: the service
        # re-reads the checkpoint-day movement and still demands the reviewed decision.
        payload = dict(self.payload_of(response))
        payload["closing_balance_review"] = False
        refused = self.confirm(movement, response, acknowledge_closing_balance="1",
                               token=signing.dumps(payload, salt=views.PREVIEW_SIGNER_SALT))
        self.assertIn("records no decision about whether it is already included",
                      self.body(refused))
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        self.assertEqual(HistoricalBackfillBatch.objects.count(), 0)

    def test_a_movement_without_a_verified_checkpoint_stays_in_needs_review(self):
        movement = self.movement(self.bank, -79500, description="Old supplier")
        before = self.counts()
        response = self.business_preview(movement)
        body = self.body(response)
        self.assertIn("no verified opening checkpoint", body)
        self.assertIn("no verified anchor this preview could post behind", body)
        self.assert_no_token(response)
        self.assertEqual(self.counts(), before, "the refusal created a checkpoint")

    def test_a_personal_ownership_account_is_refused(self):
        self.checkpoint(self.personal_card, balance=0)
        movement = self.movement(self.personal_card, 3000, description="Groceries")
        before = self.counts()
        response = self.preview(movement, classification=EXPENSE_CLASS_PERSONAL,
                                personal="30.00", ledger=None, purpose="",
                                vendor="Groceries")
        body = self.body(response)
        self.assertIn("personal-ownership", body)
        self.assert_no_token(response)
        self.assertEqual(self.counts(), before)

    def test_a_funding_account_without_a_chart_link_is_reported_never_relinked(self):
        self.checkpoint(self.bank)
        account = self.new_account("Later checking")
        movement = self.movement(account, -79500, description="Old supplier")
        before = self.counts()
        response = self.business_preview(movement)
        body = self.body(response)
        self.assertIn("no linked ledger account", body)
        self.assert_no_token(response)
        self.assertEqual(self.counts(), before, "the refusal created a chart row")

    def test_a_locked_reconciled_range_is_refused_never_adjusted(self):
        self.checkpoint(self.bank)
        self.reconcile(self.bank, RECONCILIATION_LOCKED)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        before = self.counts()
        response = self.business_preview(movement)
        body = self.body(response)
        self.assertIn("M4-PERIOD-001", body)
        self.assertIn("locked", body)
        self.assert_no_token(response)
        self.assertEqual(self.counts(), before)

    def test_a_movement_that_already_has_a_claim_shows_it_and_is_not_offered_again(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        prior = self.claim_elsewhere(movement)
        body = self.body(self.page(movement))
        self.assertIn("Already resolved — recorded claim", body)
        self.assertIn(prior.event_key, body)
        self.assertIn("never by resolving the movement again", body)
        self.assertNotIn('name="action" value="preview"', body)
        before = self.counts()
        refused = self.business_preview(movement)
        body = self.body(refused)
        self.assertIn("one current claim", body)
        self.assert_no_token(refused)
        self.assertEqual(self.counts(), before)

    # --- competing candidates: weighed explicitly, or nothing is written -----------

    def test_competing_candidates_are_shown_and_require_an_explicit_acknowledgement(self):
        self.checkpoint(self.bank)
        # A separately recorded, already-posted purchase of the same gross on the same
        # account: the row could already be that event, and this page does not decide.
        charge = self.charge(self.bank, 79500, on=FORWARD_DATE)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        response = self.business_preview(movement)
        body = self.body(response)
        self.assertIn("Competing facts you need to weigh", body)
        self.assertIn("compatible with this row", body)
        self.assertIn("no candidate is dismissed by this page", body)
        self.assertIn("Tick the acknowledgement below to record that you weighed "
                      "exactly this list", body)
        self.assertIn(self.forward_url(movement), body)  # the other route stays available
        self.assertIn('name="acknowledge"', body)
        before = self.counts()
        refused = self.confirm(movement, response)  # the box is left unticked
        body = self.body(refused)
        self.assertIn("Tick the acknowledgement", body)
        self.assertEqual(self.counts(), before, "an unacknowledged confirmation wrote")
        # The very preview reviewed is kept, with the same signature and acknowledgement.
        self.assertIn("Competing facts you need to weigh", body)
        self.assertEqual(self.signature_of(refused), self.signature_of(response))
        self.assertEqual(self.payload_of(refused), self.payload_of(response))
        # Weighed and acknowledged, the owner's new event posts; the candidate stands.
        confirmed = self.confirm(movement, refused, acknowledge=True)
        self.assertIn("Historical expense confirmed", self.body(confirmed))
        self.assertEqual(self.counts()["postings"], before["postings"] + 2)
        self.assertEqual(StatementMovementResolution.objects.filter(
            movement=movement).count(), 1)
        self.assertNotEqual(self.confirm_service(movement).event_key,
                            charge.derived_event_key)

    def test_an_acknowledgement_issued_for_another_candidate_state_is_refused(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        response = self.business_preview(movement)  # this preview lists no candidate
        payload = self.payload_of(response)
        self.assertIsNone(payload["ack"])
        self.assertFalse(payload["review_required"])
        # A candidate appears after that token was signed: the carried state names a
        # review that no longer exists, so the service refuses the confirmation.
        self.charge(self.bank, 79500, on=FORWARD_DATE)
        after_candidate = self.counts()
        refused = self.confirm(movement, response)
        body = self.body(refused)
        self.assertIn("no longer previews as the historical review", body)
        self.assertIn("Nothing was confirmed", body)
        self.assertEqual(self.counts(), after_candidate)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        self.assertEqual(HistoricalBackfillBatch.objects.count(), 0)

    # --- the reason, and the preview that is kept when it is missing --------------

    def test_a_confirmation_without_a_reason_is_refused_and_the_preview_is_kept(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        response = self.business_preview(movement)
        before = self.counts()
        refused = self.confirm(movement, response, reason="   ")
        body = self.body(refused)
        self.assertIn("needs a reason in your own words", body)
        self.assertIn("Reviewed historical preview", body)
        self.assertEqual(self.signature_of(refused), self.signature_of(response))
        self.assertEqual(self.payload_of(refused), self.payload_of(response))
        self.assertEqual(self.counts(), before)
        # Adding the reason to the kept preview confirms the very preview reviewed.
        confirmed = self.confirm(movement, refused)
        self.assertIn("Historical expense confirmed", self.body(confirmed))
        self.assertEqual(self.counts()["captures"], before["captures"] + 1)

    def test_an_unknown_action_is_refused_without_a_write(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        before = self.counts()
        response = self.post(movement, {"action": "post-directly"})
        self.assertIn("not one this page offers", self.body(response))
        self.assert_no_token(response)
        self.assertEqual(self.counts(), before)

    # --- the token: forged, foreign, expired, malformed, stale, tampered -----------

    def test_a_confirmation_with_no_token_at_all_is_refused(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        before = self.counts()
        refused = self.post(movement, {"action": "confirm", "reason": REASON})
        self.assertIn("No reviewed historical preview was attached", self.body(refused))
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)

    def test_a_forged_or_foreign_salt_token_is_refused_before_any_write(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        response = self.business_preview(movement)
        before = self.counts()
        refused = self.confirm(movement, response, token="not-a-real-token")
        self.assertIn("not signed by this historical expense page", self.body(refused))
        # A genuine token from the forward classification page's own salt is not this
        # page's confirmation, and a truncated one is not either.
        foreign = signing.dumps(self.payload_of(response),
                                salt=forward_views.PREVIEW_SIGNER_SALT)
        refused = self.confirm(movement, response, token=foreign)
        self.assertIn("not signed by this historical expense page", self.body(refused))
        token = self.token_of(response)
        refused = self.confirm(movement, response, token=token[:-6])
        self.assertIn("not signed by this historical expense page", self.body(refused))
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)

    def test_a_token_for_another_movement_is_refused(self):
        self.checkpoint(self.bank)
        reviewed = self.movement(self.bank, -79500, description="Old supplier")
        other = self.movement(self.bank, -4200, description="Another supplier")
        response = self.business_preview(reviewed)
        before = self.counts()
        refused = self.confirm(other, response)
        body = self.body(refused)
        self.assertIn("belongs to a different movement's review", body)
        self.assertEqual(self.landed_on(refused), self.history(self.bank))
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.filter(
            movement=other).count(), 0)

    def test_a_token_issued_for_a_different_action_is_refused(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        response = self.business_preview(movement)
        before = self.counts()
        payload = dict(self.payload_of(response))
        payload["action"] = "preview"
        refused = self.confirm(movement, response,
                               token=signing.dumps(payload, salt=views.PREVIEW_SIGNER_SALT))
        self.assertIn("incomplete or was not issued", self.body(refused))
        self.assertEqual(self.counts(), before)

    def test_a_token_issued_for_another_actor_is_refused(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        response = self.business_preview(movement)
        before = self.counts()
        payload = dict(self.payload_of(response))
        payload["actor"] = "somebody else"
        refused = self.confirm(movement, response,
                               token=signing.dumps(payload, salt=views.PREVIEW_SIGNER_SALT))
        self.assertIn("issued for a different actor than the signed-in owner",
                      self.body(refused))
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)

    def test_a_malformed_token_payload_is_refused(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        response = self.business_preview(movement)
        before = self.counts()
        for field, value in (("business_cents", "795.00"), ("personal_cents", True),
                             ("capture_date", "15 August 2026"),
                             ("signature", "not-a-digest"), ("classification", "maybe"),
                             ("expense_ledger_id", "5000"), ("review_required", "yes"),
                             ("ack", "not-a-digest")):
            payload = dict(self.payload_of(response))
            payload[field] = value
            refused = self.confirm(
                movement, response, token=signing.dumps(payload,
                                                        salt=views.PREVIEW_SIGNER_SALT))
            self.assertIn("incomplete or was not issued", self.body(refused), field)
        # A token missing a reviewed fact outright is refused too.
        payload = dict(self.payload_of(response))
        del payload["business_purpose"]
        refused = self.confirm(movement, response,
                               token=signing.dumps(payload, salt=views.PREVIEW_SIGNER_SALT))
        self.assertIn("incomplete or was not issued", self.body(refused))
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)

    def test_an_expired_token_is_refused(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        response = self.business_preview(movement)
        token = self.token_of(response)
        before = self.counts()
        original = views.PREVIEW_MAX_AGE_SECONDS
        views.PREVIEW_MAX_AGE_SECONDS = -1
        try:
            refused = self.confirm(movement, response, token=token)
        finally:
            views.PREVIEW_MAX_AGE_SECONDS = original
        self.assertIn("reviewed historical preview has expired", self.body(refused))
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)

    def test_a_genuine_token_replayed_with_a_changed_reviewed_field_is_refused_as_a_change(
            self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        response = self.business_preview(movement)
        confirmed = self.confirm(movement, response)
        self.assertIn("Historical expense confirmed", self.body(confirmed))
        after_first = self.counts()
        # The same unexpired token, with a different split re-posted: this is a changed
        # decision, refused as one before the recorded confirmation is even consulted.
        for field, value in (("review_business_cents", "1.00"),
                             ("review_personal_cents", "795.00"),
                             ("review_classification", EXPENSE_CLASS_PERSONAL),
                             ("review_capture_date", FORWARD_DATE.isoformat()),
                             ("review_expense_ledger_id", str(self.draws.pk)),
                             ("review_business_purpose", "A different purpose"),
                             ("review_vendor", "A different vendor"),
                             ("review_description", "an added note")):
            refused = self.confirm(movement, response, **{field: value})
            self.assertIn("no longer match the details this page signed",
                          self.body(refused), field)
            self.assertEqual(self.landed_on(refused), self.url(movement), field)
        # A reviewed fact dropped from the submit is a changed decision too.
        refused = self.post(movement, {
            "action": "confirm", "token": self.token_of(response), "reason": REASON,
            "review_classification": EXPENSE_CLASS_BUSINESS})
        self.assertIn("no longer match the details this page signed", self.body(refused))
        self.assertEqual(self.counts(), after_first)
        self.assertEqual(StatementMovementResolution.objects.count(), 1)
        self.assertEqual(self.event_entry(movement).economic_date, PRE_ANCHOR)

    def test_a_stale_preview_is_refused_and_posts_nothing(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        response = self.business_preview(movement)
        # The owner's second statement occurrence of the same row arrives after the review.
        self.occurrence(movement)
        before = self.counts()
        refused = self.confirm(movement, response)
        body = self.body(refused)
        self.assertIn("no longer previews as the historical review", body)
        self.assertIn("The anchor, checkpoint, candidates, claims or source rows moved",
                      body)
        self.assertEqual(self.landed_on(refused), self.url(movement))
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        # The kept-preview path reports the same thing instead of showing the old plan.
        refused = self.confirm(movement, response, reason="")
        self.assertIn("The facts changed since that preview was signed", self.body(refused))
        self.assertEqual(self.counts(), before)

    def test_a_moved_checkpoint_is_refused_and_the_verified_balance_is_left_alone(self):
        from core import ledger_cutover as cv
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        response = self.business_preview(movement)
        # The owner moves the verified checkpoint through the accepted reanchor
        # command after this preview was signed.
        cv.reanchor(
            account=self.bank, new_anchor_date=ANCHOR, new_closing_balance_cents=120000,
            reviewer="synthetic owner", reason="restated statement balance",
            source_ref={"kind": "statement", "ref": "stmt-m6004-restated"})
        before = self.counts()
        refused = self.confirm(movement, response)
        self.assertIn("no longer previews as the historical review", self.body(refused))
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.ledger_net(self.bank_code), 120000)

    # --- nothing the browser supplies decides the posting --------------------------

    def test_browser_supplied_journal_lines_and_anchor_facts_are_never_accepted(self):
        opening = self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        data = self.form_data(business="795.00")
        data.update({
            "lines": "5000:debit:1", "event_key": "someone-elses-event", "revision": 99,
            "batch_key": "a-forged-batch", "anchor_date": "2030-01-01",
            "anchor_balance_cents": "999999999", "checkpoint_revision": 77,
            "capture_token": "a-hand-typed-token", "expected_signature": "0" * 64,
            "funding_ledger_id": str(self.equity.pk), "reviewer": "somebody else",
            "actor": "somebody else", "signature": "0" * 64,
        })
        response = self.post(movement, data)
        body = self.body(response)
        # The preview still shows only what the accepted command derived.
        self.assertIn(f"{JOURNAL_DIRECTION_DEBIT} 5000 79500 cents", body)
        self.assertIn(f"token <code>{sc.CAPTURE_TOKEN_PREFIX}-{movement.pk}</code>", body)
        self.assertIn("verified closing balance 100000 cents", body)
        self.assertNotIn("a-forged-batch", body)
        self.assertNotIn("someone-elses-event", body)
        confirmed = self.confirm(movement, response)
        self.assertIn("Historical expense confirmed", self.body(confirmed))
        batch = HistoricalBackfillBatch.objects.get(account=self.bank)
        self.assertEqual(batch.batch_key, self.batch_key_of(response))
        self.assertEqual(batch.anchor_balance_cents, 100000)
        self.assertEqual(batch.anchor_revision, opening.revision)
        self.assertEqual(batch.reviewer, USER)
        claim = self.confirm_service(movement)
        self.assertNotEqual(claim.event_key, "someone-elses-event")
        self.assertEqual(claim.revision, 1)
        self.assertEqual(self.entry_lines(self.event_entry(movement).pk),
                         [("5000", JOURNAL_DIRECTION_DEBIT, 79500),
                          (self.bank_code, JOURNAL_DIRECTION_CREDIT, 79500)])
        capture = ExpenseCapture.objects.get()
        self.assertEqual(capture.capture_token, f"{sc.CAPTURE_TOKEN_PREFIX}-{movement.pk}")
        self.assertEqual(capture.amount_cents, 79500)

    def test_the_token_signs_the_reviewed_facts_and_carries_no_posting_identity(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -79500, description="Old supplier")
        response = self.business_preview(movement)
        payload = self.payload_of(response)
        self.assertEqual(sorted(payload), [
            "ack", "action", "actor", "business_cents", "business_purpose",
            "capture_date", "classification", "closing_balance_ack",
            "closing_balance_review", "description", "expense_ledger_id",
            "movement_id", "personal_cents", "request_uuid", "review_required",
            "reviewer", "signature", "v", "vendor"])
        self.assertEqual(payload["action"], views.ACTION_CONFIRM)
        self.assertEqual(payload["movement_id"], movement.pk)
        self.assertEqual(payload["actor"], USER)
        self.assertEqual(payload["reviewer"], USER)
        self.assertEqual(payload["signature"], self.signature_of(response))
        self.assertEqual(payload["business_cents"], 79500)
        self.assertEqual(payload["personal_cents"], 0)
        self.assertEqual(payload["expense_ledger_id"], self.category.pk)
        self.assertEqual(payload["capture_date"], PRE_ANCHOR.isoformat())
        self.assertFalse(payload["review_required"])
        self.assertIsNone(payload["ack"])
        # A pre-anchor date asks no closing-balance question: the flag is off and no
        # acknowledgement is signed, yet both keys are present in the exact signed set.
        self.assertFalse(payload["closing_balance_review"])
        self.assertIsNone(payload["closing_balance_ack"])
        # No journal line, event key, batch key, anchor date, anchor balance or revision
        # is in the payload the confirmation is built from.
        for forbidden in ("lines", "event_key", "batch_key", "anchor_date", "revision",
                          "bridge", "checkpoint", "closing_balance_cents", "posting_id"):
            self.assertNotIn(forbidden, payload)
