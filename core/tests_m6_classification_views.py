"""M6-004 (UI half): the guided forward expense classification page, tested through
real authenticated HTTP requests.

The service is tested in its own slice (``core.tests_m6_statement_classification``);
what is tested here is the page: who may reach it, that a plain visit and a preview
write nothing, that the confirmation is driven only by the facts the page signed into
its own token, and that every forged, foreign, expired, malformed, stale or
unacknowledged confirmation is refused before any write is asked for.

Synthetic fixtures only, reused from the accepted classification test book.
"""
from __future__ import annotations

import html
import re
import time
import uuid
from unittest import mock

from django.contrib.auth.models import User
from django.core import signing
from django.urls import reverse

from core import statement_classification_views as views
from core.models import (
    EXPENSE_CLASS_BUSINESS,
    EXPENSE_CLASS_MIXED,
    EXPENSE_CLASS_PERSONAL,
    EvidenceLink,
    JOURNAL_DIRECTION_CREDIT,
    JOURNAL_DIRECTION_DEBIT,
    LedgerAccount,
    MOVEMENT_RESOLUTION_CLASSIFIED,
    RECONCILIATION_LOCKED,
    ExpenseCapture,
    JournalLine,
    PostingRecord,
    StatementMovementResolution,
)
from core.statement_match_views import PREVIEW_SIGNER_SALT as MATCH_SIGNER_SALT
from core.statement_classification import CAPTURE_TOKEN_PREFIX, PERSONAL_PURPOSE_TEXT
from core.tests_m6_statement_classification import (
    LOCKED_DAY,
    PRE_ANCHOR_DATE,
    PURCHASE_DATE,
    STATEMENT_DATE,
    ClassificationTestBase,
)

CLASSIFY_SIGNER_SALT = views.PREVIEW_SIGNER_SALT
PURPOSE = "Customer equipment"


class ClassificationViewTestBase(ClassificationTestBase):
    """The accepted synthetic book, plus a signed-in owner and the real client."""

    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user("synthetic-owner", password="synthetic")
        self.client.force_login(self.owner)

    # --- request helpers ------------------------------------------------------
    def url(self, movement):
        return reverse("statement_classify", args=[movement.pk])

    def page(self, movement, data=None):
        if data is None:
            return self.client.get(self.url(movement))
        return self.client.post(self.url(movement), data)

    def body(self, response):
        # unescaped so message assertions read the wording, not template escaping
        return html.unescape(response.content.decode("utf-8"))

    def preview(self, movement, *, classification, business="", personal="",
                ledger="", capture_date=None, vendor="Synthetic supplier",
                description="", purpose=PURPOSE):
        """The read-only preview submit, with the split expressed in dollars."""
        return self.page(movement, {
            "action": "preview",
            "classification": classification,
            "business_amount": business,
            "personal_amount": personal,
            "expense_ledger": ledger,
            "capture_date": (capture_date or movement.statement_date).isoformat(),
            "vendor": vendor,
            "description": description,
            "business_purpose": purpose,
        })

    def business_preview(self, movement, cents, **kwargs):
        return self.preview(
            movement, classification=EXPENSE_CLASS_BUSINESS,
            business=f"{cents // 100}.{cents % 100:02d}",
            ledger=str(self.category.pk), **kwargs)

    def token_of(self, response):
        found = re.search(r'name="token" value="([^"]+)"', self.body(response))
        assert found, "a confirmable preview must carry one signed confirmation token"
        return found.group(1)

    def confirm(self, movement, token, *, reason="This register row is the purchase I made.",
                acknowledge=None):
        data = {"action": "confirm", "token": token}
        if reason is not None:
            data["reason"] = reason
        if acknowledge is not None:
            data["acknowledge"] = acknowledge
        return self.page(movement, data)

    def sign(self, payload):
        return signing.dumps(payload, salt=CLASSIFY_SIGNER_SALT)

    def payload(self, movement, *, digest=None, actor=None, movement_id=None,
                action="confirm", classification=EXPENSE_CLASS_BUSINESS,
                business_cents=10000, personal_cents=0, expense_ledger_id=None,
                capture_date=None, ack=None):
        """A full token payload of this page's own shape, for tampering tests."""
        return {
            "v": 1,
            "action": action,
            "movement_id": movement.pk if movement_id is None else movement_id,
            "actor": self.owner.get_username() if actor is None else actor,
            "request_uuid": str(uuid.uuid4()),
            "digest": digest or "0" * 64,
            "classification": classification,
            "business_cents": business_cents,
            "personal_cents": personal_cents,
            "expense_ledger_id": (self.category.pk if expense_ledger_id is None
                                   and classification != EXPENSE_CLASS_PERSONAL
                                   else expense_ledger_id),
            "capture_date": (capture_date or STATEMENT_DATE).isoformat(),
            "vendor": "Synthetic supplier",
            "description": "",
            "business_purpose": PURPOSE,
            "review_required": False,
            "ack": ack,
        }

    # --- reads ----------------------------------------------------------------
    def counts(self):
        counts = super().counts()
        counts["ledger_accounts"] = LedgerAccount.objects.count()
        return counts

    def posted_lines(self, claim):
        """The journal lines the claim's reviewed posting actually wrote."""
        record = PostingRecord.objects.get(pk=claim.posting_id)
        return sorted((line.account.code, line.direction, line.amount_cents)
                      for line in JournalLine.objects.filter(entry_id=record.entry_id))

    def preview_lines(self, response):
        """The journal lines the previewed page shows, as reviewable facts."""
        return sorted(re.findall(
            r"(debit|credit) ([0-9A-Za-z-]+) (\d+) cents USD", self.body(response)))

    def statement_evidence(self, claim):
        """The statement-row evidence attached to the claim's reviewed posting."""
        record = PostingRecord.objects.get(pk=claim.posting_id)
        return sorted(link.ref for link in
                      EvidenceLink.objects.filter(posting_record=record, kind="csv_row"))

    def claim(self, movement):
        return StatementMovementResolution.objects.filter(movement=movement).first()


# ---------------------------------------------------------------------------
# The route itself: who may reach it, and what a plain visit does
# ---------------------------------------------------------------------------

class ClassificationViewAccessTests(ClassificationViewTestBase):
    def test_anonymous_get_and_post_are_redirected_to_login(self):
        movement = self.movement(self.card, 8925, description="Office supplier")
        self.client.logout()
        response = self.client.get(self.url(movement))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/accounts/login/"))
        response = self.client.post(self.url(movement), {
            "action": "preview", "classification": EXPENSE_CLASS_BUSINESS,
            "business_amount": "89.25", "expense_ledger": str(self.category.pk),
            "capture_date": STATEMENT_DATE.isoformat(), "vendor": "Synthetic supplier",
            "business_purpose": PURPOSE})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/accounts/login/"))
        response = self.client.post(self.url(movement), {
            "action": "confirm", "token": "anything", "reason": "purchase"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        self.assertEqual(ExpenseCapture.objects.count(), 0)

    def test_post_without_csrf_is_refused(self):
        movement = self.movement(self.card, 8925, description="Office supplier")
        strict = self.client_class(enforce_csrf_checks=True)
        response = strict.post(self.url(movement), {
            "action": "preview", "classification": EXPENSE_CLASS_BUSINESS,
            "business_amount": "89.25", "expense_ledger": str(self.category.pk),
            "capture_date": STATEMENT_DATE.isoformat(), "vendor": "Synthetic supplier",
            "business_purpose": PURPOSE})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        self.assertEqual(ExpenseCapture.objects.count(), 0)

    def test_get_is_read_only_and_shows_identity_lineage_and_the_form(self):
        movement = self.movement(self.card, 8925, description="Office supplier")
        before = self.counts()
        response = self.page(movement)
        self.assertEqual(response.status_code, 200)
        body = self.body(response)
        # identity: account with ownership, balance direction, exact cents, description
        self.assertIn("Business card", body)
        self.assertIn("credit_card", body)
        self.assertIn("business", body)
        self.assertIn("$89.25 (8925 cents, USD)", body)
        self.assertIn("amount owed", body)
        self.assertIn("Office supplier", body)
        # source-row lineage links back to the import and file
        self.assertIn("original row", body)
        self.assertIn(f"row {movement.original_row_id}", body)
        self.assertIn("synthetic.csv", body)
        # the row is spending in its own account's terms, so the split is offered
        self.assertIn("Yes — this row spends 8925 cents on Business card", body)
        self.assertIn('name="classification"', body)
        self.assertIn('name="business_amount"', body)
        self.assertIn('name="personal_amount"', body)
        self.assertIn('name="expense_ledger"', body)
        self.assertIn('name="capture_date"', body)
        self.assertIn('name="business_purpose"', body)
        # the accepted expense categories are the only ones offered
        self.assertIn(f'value="{self.category.pk}"', body)
        self.assertIn("Preview this classification (reads only", body)
        # no confirmation is offered before a preview exists
        self.assertNotIn('name="token"', body)
        # read-only: nothing was written
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)

    def test_a_deposit_row_offers_no_expense_split_and_stays_in_needs_review(self):
        movement = self.movement(self.bank, 20000, description="Deposit")
        before = self.counts()
        response = self.page(movement)
        self.assertEqual(response.status_code, 200)
        body = self.body(response)
        self.assertIn("No — this row is money arriving on Business checking", body)
        self.assertIn("never an expense", body)
        self.assertNotIn('name="business_amount"', body)
        # and a preview submit for it is refused rather than shown as classifiable
        response = self.preview(movement, classification=EXPENSE_CLASS_BUSINESS,
                                business="200.00", ledger=str(self.category.pk))
        self.assertIn("money arriving", self.body(response))
        self.assertNotIn('name="token"', body)
        self.assertNotIn('name="token"', self.body(response))
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)

    def test_the_match_page_links_an_unresolved_movement_to_classification(self):
        movement = self.movement(self.card, 8925, description="Office supplier")
        response = self.client.get(reverse("statement_match", args=[movement.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertIn(f"/statements/movements/{movement.pk}/classify/", self.body(response))
        self.assertIn("Classify movement", self.body(response))

    def test_the_match_page_names_a_classified_claim_by_its_own_kind(self):
        movement = self.movement(self.card, 8925, description="Office supplier")
        preview = self.business_preview(movement, 8925)
        self.confirm(movement, self.token_of(preview))
        response = self.client.get(reverse("statement_match", args=[movement.pk]))
        body = self.body(response)
        self.assertIn("New classified expense event", body)
        # the claim is named by its human label, not the raw kind code
        self.assertNotIn(">classified<", body)
        # a resolved movement is not offered for a second resolution on the match page
        self.assertNotIn(f"/statements/movements/{movement.pk}/classify/", body)


# ---------------------------------------------------------------------------
# What one confirmed classification posts, through the page
# ---------------------------------------------------------------------------

class ClassificationPostingTests(ClassificationViewTestBase):
    def test_a_business_card_charge_credits_the_card_liability(self):
        movement = self.movement(self.card, 8925, description="Office supplier")
        before = self.counts()
        response = self.business_preview(movement, 8925)
        body = self.body(response)
        self.assertIn("Business", body)
        self.assertIn("business $89.25 (8925 cents) · personal $0.00 (0 cents)", body)
        self.assertIn(f"FA-{self.card.pk}", body)
        self.assertIn("5000", body)
        self.assertIn(f"{CAPTURE_TOKEN_PREFIX}-{movement.pk}", body)
        # a preview writes nothing
        self.assertEqual(self.counts(), before)

        result = self.confirm(movement, self.token_of(response))
        self.assertEqual(result.status_code, 200)
        self.assertIn("Expense classification confirmed.", self.body(result))
        claim = self.claim(movement)
        self.assertIsNotNone(claim)
        self.assertEqual(claim.kind, MOVEMENT_RESOLUTION_CLASSIFIED)
        self.assertEqual(self.posted_lines(claim), sorted([
            ("5000", JOURNAL_DIRECTION_DEBIT, 8925),
            (f"FA-{self.card.pk}", JOURNAL_DIRECTION_CREDIT, 8925)]))
        # the register row's own accepted occurrence is attached as statement evidence
        self.assertEqual(self.statement_evidence(claim), [str(movement.original_row_id)])
        self.assertEqual(StatementMovementResolution.objects.count(), 1)
        self.assertEqual(ExpenseCapture.objects.count(), 1)
        capture = ExpenseCapture.objects.get()
        self.assertEqual(capture.capture_token, f"{CAPTURE_TOKEN_PREFIX}-{movement.pk}")
        self.assertEqual(capture.amount_cents, 8925)
        self.assertEqual(capture.funding_account_id, self.card.pk)

    def test_a_mixed_purchase_on_a_personal_card_posts_only_the_business_part(self):
        # Rule 4: business purpose is independent of payment source. Personal funding
        # never makes the personal part an expense and never credits a personal account.
        movement = self.movement(self.personal_card, 10000, description="Hardware")
        response = self.preview(movement, classification=EXPENSE_CLASS_MIXED,
                                business="60.00", personal="40.00",
                                ledger=str(self.category.pk))
        body = self.body(response)
        self.assertIn("Business and personal (mixed)", body)
        self.assertIn("business $60.00 (6000 cents) · personal $40.00 (4000 cents)", body)
        self.assertIn("mixed purchase", body)
        self.assertIn("Owner Contribution", body)
        self.assertIn("Owner Contribution / Draw — a personal account has no ledger "
                      "account of its own", body)
        self.assertEqual(self.preview_lines(response), sorted([
            ("debit", "5000", "6000"), ("credit", "3100", "6000")]))

        result = self.confirm(movement, self.token_of(response))
        self.assertIn("Expense classification confirmed.", self.body(result))
        claim = self.claim(movement)
        self.assertEqual(claim.kind, MOVEMENT_RESOLUTION_CLASSIFIED)
        self.assertEqual(self.posted_lines(claim), sorted([
            ("5000", JOURNAL_DIRECTION_DEBIT, 6000),
            ("3100", JOURNAL_DIRECTION_CREDIT, 6000)]))
        # the personal part is not an expense and not a draw here: personal funding
        self.assertNotIn("3200", [code for code, _direction, _cents in
                                 self.posted_lines(claim)])

    def test_personal_use_of_a_business_card_is_recorded_as_an_owner_draw(self):
        # Rule 4: personal use of business funds is an owner draw, not an expense.
        movement = self.movement(self.card, 5000, description="Personal groceries")
        response = self.preview(movement, classification=EXPENSE_CLASS_PERSONAL,
                                personal="50.00")
        body = self.body(response)
        self.assertIn("Personal", body)
        self.assertIn("business $0.00 (0 cents) · personal $50.00 (5000 cents)", body)
        self.assertIn("none — this purchase has no business part", body)
        self.assertEqual(self.preview_lines(response), sorted([
            ("debit", "3200", "5000"), ("credit", f"FA-{self.card.pk}", "5000")]))

        result = self.confirm(movement, self.token_of(response))
        self.assertIn("Expense classification confirmed.", self.body(result))
        claim = self.claim(movement)
        self.assertEqual(self.posted_lines(claim), sorted([
            ("3200", JOURNAL_DIRECTION_DEBIT, 5000),
            (f"FA-{self.card.pk}", JOURNAL_DIRECTION_CREDIT, 5000)]))

    def test_a_mixed_purchase_on_a_business_card_posts_both_parts_and_the_whole_charge(self):
        movement = self.movement(self.card, 10000, description="Supplier")
        response = self.preview(movement, classification=EXPENSE_CLASS_MIXED,
                                business="60.00", personal="40.00",
                                ledger=str(self.category.pk))
        self.assertEqual(self.preview_lines(response), sorted([
            ("credit", f"FA-{self.card.pk}", "10000"),
            ("debit", "3200", "4000"), ("debit", "5000", "6000")]))
        result = self.confirm(movement, self.token_of(response))
        claim = self.claim(movement)
        self.assertEqual(self.posted_lines(claim), sorted([
            ("5000", JOURNAL_DIRECTION_DEBIT, 6000),
            ("3200", JOURNAL_DIRECTION_DEBIT, 4000),
            (f"FA-{self.card.pk}", JOURNAL_DIRECTION_CREDIT, 10000)]))
        self.assertIn("Expense classification confirmed.", self.body(result))

    def test_the_split_must_equal_the_exact_cents_the_row_records(self):
        movement = self.movement(self.card, 10000, description="Supplier")
        before = self.counts()
        response = self.preview(movement, classification=EXPENSE_CLASS_MIXED,
                                business="60.00", personal="39.99",
                                ledger=str(self.category.pk))
        self.assertIn("must add up to the exact 10000 cents this register row records",
                      self.body(response))
        self.assertNotIn('name="token"', self.body(response))
        # a business-classified row carrying a personal part is a split error
        response = self.preview(movement, classification=EXPENSE_CLASS_BUSINESS,
                                business="60.00", personal="40.00",
                                ledger=str(self.category.pk))
        self.assertIn("cannot carry a personal part", self.body(response))
        # a business part with no category cannot be posted
        response = self.preview(movement, classification=EXPENSE_CLASS_BUSINESS,
                                business="100.00")
        self.assertIn("needs an expense category", self.body(response))
        # a wholly personal purchase has no category to record
        response = self.preview(movement, classification=EXPENSE_CLASS_PERSONAL,
                                personal="100.00", ledger=str(self.category.pk))
        self.assertIn("no business expense category to record", self.body(response))
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)


# ---------------------------------------------------------------------------
# The purchase date is never prefilled; a wholly personal purchase records an
# accurate purpose in the owner's place (regression for the applied correction)
# ---------------------------------------------------------------------------

class ClassificationDateAndPersonalPurposeTests(ClassificationViewTestBase):
    def test_a_plain_visit_leaves_the_purchase_date_blank(self):
        movement = self.movement(self.card, 8925, description="Office supplier")
        before = self.counts()
        response = self.page(movement)
        self.assertEqual(response.status_code, 200)
        body = self.body(response)
        # the statement date is shown as a fact about the row ...
        self.assertIn(str(movement.statement_date), body)
        # ... but the purchase-date field is offered empty, never prefilled from it.
        tag = re.search(r'<input[^>]*name="capture_date"[^>]*>', body)
        self.assertIsNotNone(tag, "the form must offer a purchase-date field")
        value = re.search(r'value="([^"]*)"', tag.group(0))
        self.assertTrue(value is None or value.group(1) == "",
                        f"the purchase date must not be prefilled: {tag.group(0)}")
        self.assertNotIn(f'value="{movement.statement_date}"', tag.group(0))
        self.assertEqual(self.counts(), before)

    def test_a_preview_without_a_purchase_date_is_refused_and_previews_nothing(self):
        movement = self.movement(self.card, 10000, description="Supplier")
        before = self.counts()
        data = {
            "action": "preview", "classification": EXPENSE_CLASS_BUSINESS,
            "business_amount": "100.00", "personal_amount": "",
            "expense_ledger": str(self.category.pk), "vendor": "Synthetic supplier",
            "description": "", "business_purpose": PURPOSE,
        }  # deliberately no capture_date at all
        response = self.page(movement, data)
        body = self.body(response)
        self.assertIn("This field is required", body)
        self.assertNotIn("Reviewed preview", body)
        self.assertNotIn('name="token"', body)
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)

    def test_a_business_or_mixed_preview_without_a_purpose_is_refused(self):
        movement = self.movement(self.card, 10000, description="Supplier")
        movement2 = self.movement(self.card, 10000, description="Supplier two")
        before = self.counts()
        response = self.preview(movement, classification=EXPENSE_CLASS_BUSINESS,
                                business="100.00", ledger=str(self.category.pk), purpose="")
        body = self.body(response)
        self.assertIn("needs its own purpose", body)
        self.assertNotIn('name="token"', body)
        response = self.preview(movement2, classification=EXPENSE_CLASS_MIXED,
                                business="60.00", personal="40.00",
                                ledger=str(self.category.pk), purpose="")
        body = self.body(response)
        self.assertIn("needs its own purpose", body)
        self.assertNotIn('name="token"', body)
        self.assertEqual(self.counts(), before)

    def test_a_wholly_personal_purchase_with_no_purpose_records_the_accurate_label(self):
        # Personal funding (audited no-post) and business funding (owner draw) both
        # preview, confirm, and record the fixed accurate purpose, then replay exactly.
        for account, personal_card in ((self.personal_card, True), (self.card, False)):
            with self.subTest(msg=account.name):
                movement = self.movement(account, 7000, description="Family groceries")
                before = self.counts()
                response = self.preview(movement, classification=EXPENSE_CLASS_PERSONAL,
                                        personal="70.00", purpose="")
                body = self.body(response)
                self.assertIn(PERSONAL_PURPOSE_TEXT, body)
                self.assertIn("never an invented business purpose", body)
                self.assertNotIn("needs its own purpose", body)
                self.assertEqual(self.counts(), before)

                result = self.confirm(movement, self.token_of(response))
                self.assertIn("Expense classification confirmed.", self.body(result))
                token = f"{CAPTURE_TOKEN_PREFIX}-{movement.pk}"
                capture = ExpenseCapture.objects.get(capture_token=token)
                self.assertEqual(capture.business_purpose, PERSONAL_PURPOSE_TEXT)
                claim = self.claim(movement)
                self.assertIsNotNone(claim)
                if personal_card:
                    self.assertEqual(self.posted_lines(claim), [])
                else:
                    self.assertEqual(self.posted_lines(claim), sorted([
                        ("3200", JOURNAL_DIRECTION_DEBIT, 7000),
                        (f"FA-{self.card.pk}", JOURNAL_DIRECTION_CREDIT, 7000)]))

                # confirming the same reviewed request again replays the recorded claim.
                after = self.counts()
                again = self.confirm(movement, self.token_of(response))
                self.assertIn("this request replayed the recorded claim", self.body(again))
                self.assertIn("instead of posting a second event", self.body(again))
                self.assertEqual(self.claim(movement).pk, claim.pk)
                self.assertEqual(self.counts(), after)
                self.assertEqual(ExpenseCapture.objects.filter(
                    capture_token=token).count(), 1)

    def test_an_owner_supplied_personal_note_is_recorded_unchanged(self):
        movement = self.movement(self.personal_card, 4250, description="Row text")
        before = self.counts()
        response = self.preview(movement, classification=EXPENSE_CLASS_PERSONAL,
                                personal="42.50", vendor="Home shop",
                                description="Home office desk for personal use",
                                purpose="Personal home office desk")
        body = self.body(response)
        # the owner's own words stand: no substitution, no substitution note.
        self.assertIn("Personal home office desk", body)
        self.assertNotIn("never an invented business purpose", body)
        result = self.confirm(movement, self.token_of(response))
        self.assertIn("Expense classification confirmed.", self.body(result))
        capture = ExpenseCapture.objects.get()
        self.assertEqual(capture.business_purpose, "Personal home office desk")
        self.assertEqual(capture.description, "Home office desk for personal use")
        self.assertEqual(StatementMovementResolution.objects.count(), 1)
        self.assertEqual(ExpenseCapture.objects.count(), 1)
        self.assertEqual(self.counts()["captures"], before["captures"] + 1)


# ---------------------------------------------------------------------------
# Competing candidates: reported, weighed, never dismissed
# ---------------------------------------------------------------------------

class ClassificationCandidateTests(ClassificationViewTestBase):
    def test_a_compatible_recorded_event_must_be_weighed_before_a_new_event(self):
        self.charge(self.card, 10000)  # reviewed and posted: a compatible candidate
        movement = self.movement(self.card, 10000, on=PURCHASE_DATE)
        response = self.business_preview(movement, 10000, capture_date=PURCHASE_DATE)
        body = self.body(response)
        self.assertIn("Recorded events this register row could already be", body)
        self.assertIn("compatible with this row", body)
        self.assertIn("Competing facts you need to weigh", body)
        self.assertIn('name="acknowledge"', body)
        # Confirming without weighing it is refused, and nothing is written or dismissed.
        before = self.counts()
        refused = self.confirm(movement, self.token_of(response), acknowledge=None)
        self.assertIn("Tick the acknowledgement", self.body(refused))
        self.assertIn("no candidate was dismissed", self.body(refused))
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        self.assertEqual(PostingRecord.objects.count(), before["postings"])

        # With the acknowledgement the preview issued, the new event is its own event.
        confirmed = self.confirm(movement, self.token_of(response), acknowledge="1")
        self.assertIn("Expense classification confirmed.", self.body(confirmed))
        self.assertEqual(StatementMovementResolution.objects.count(), 1)
        self.assertEqual(ExpenseCapture.objects.count(), 2)
        self.assertEqual(PostingRecord.objects.count(), before["postings"] + 1)
        # the competing candidate's own recorded event is untouched: it is reported,
        # never dismissed, and its capture still stands unresolved
        self.assertEqual(ExpenseCapture.objects.count(), 2)
        self.assertEqual(StatementMovementResolution.objects.filter(
            kind=MOVEMENT_RESOLUTION_CLASSIFIED).count(), 1)

    def test_an_unreviewed_candidate_of_the_same_amount_does_not_block_the_row(self):
        from core.expenses import capture_expense, new_capture_token
        capture_expense(new_capture_token(), PURCHASE_DATE, 10000,
                        vendor="Other supplier", business_purpose=PURPOSE,
                        funding_account=self.card)
        movement = self.movement(self.card, 10000, on=PURCHASE_DATE)
        before = self.counts()
        response = self.business_preview(movement, 10000, capture_date=PURCHASE_DATE)
        body = self.body(response)
        self.assertIn("not selectable", body)
        self.assertNotIn("Competing facts you need to weigh", body)
        self.assertNotIn('name="acknowledge"', body)
        confirmed = self.confirm(movement, self.token_of(response))
        self.assertIn("Expense classification confirmed.", self.body(confirmed))
        self.assertEqual(ExpenseCapture.objects.count(), before["captures"] + 1)

    def test_a_supported_transfer_pairing_is_reported_and_must_be_weighed(self):
        # A checking withdrawal and an equal card payment on another tracked account:
        # the accepted transfer contract supports that pairing, so the preview names it.
        self.movement(self.card, -10000, description="Card payment")
        bank_movement = self.movement(self.bank, -10000, description="ATM withdrawal")
        before = self.counts()
        response = self.business_preview(bank_movement, 10000)
        body = self.body(response)
        self.assertIn("Register movements this row could instead pair with as one transfer",
                      body)
        self.assertIn("Card settlement", body)
        self.assertIn("Competing facts you need to weigh", body)
        refused = self.confirm(bank_movement, self.token_of(response))
        self.assertIn("Tick the acknowledgement", self.body(refused))
        self.assertEqual(self.counts(), before)
        # weighing it records a purchase decision without posting any transfer
        confirmed = self.confirm(bank_movement, self.token_of(response), acknowledge="1")
        self.assertIn("Expense classification confirmed.", self.body(confirmed))
        self.assertEqual(StatementMovementResolution.objects.count(), 1)
        self.assertEqual(self.claim(bank_movement).kind, MOVEMENT_RESOLUTION_CLASSIFIED)
        self.assertEqual(PostingRecord.objects.count(), before["postings"] + 1)
        self.assertEqual(self.posted_lines(self.claim(bank_movement)), sorted([
            ("5000", JOURNAL_DIRECTION_DEBIT, 10000),
            (f"FA-{self.bank.pk}", JOURNAL_DIRECTION_CREDIT, 10000)]))


# ---------------------------------------------------------------------------
# Needs Review: previews the accepted command would refuse offer no token
# ---------------------------------------------------------------------------

class ClassificationNeedsReviewTests(ClassificationViewTestBase):
    def test_a_date_inside_a_formally_locked_range_is_refused_with_its_own_reason(self):
        self.reconcile(self.bank, RECONCILIATION_LOCKED)
        movement = self.movement(self.bank, -5000, description="Supplier")
        before = self.counts()
        response = self.preview(movement, classification=EXPENSE_CLASS_BUSINESS,
                                business="50.00", ledger=str(self.category.pk),
                                capture_date=LOCKED_DAY)
        body = self.body(response)
        self.assertIn("This row cannot be posted as it stands — it stays in Needs Review",
                      body)
        self.assertIn("falls inside a formally locked reconciliation range", body)
        self.assertIn("reviewed historical batch", body)
        self.assertIn(reverse("historical_backfill_queue"), body)
        self.assertNotIn('name="token"', body)
        self.assertEqual(self.counts(), before)
        # and a confirmation forged onto that blocked state refuses with the same reason
        refused = self.confirm(movement, self.sign(self.payload(
            movement, business_cents=5000, capture_date=LOCKED_DAY)),
            reason="purchase")
        self.assertIn("falls inside a formally locked reconciliation range",
                      self.body(refused))
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)

    def test_eligible_pre_anchor_history_is_routed_to_the_guided_historical_batch(self):
        self.checkpoint(self.bank)
        movement = self.movement(self.bank, -4000, description="Old supplier")
        before = self.counts()
        from core.tests_m6_statement_classification import PRE_ANCHOR_DATE
        response = self.preview(movement, classification=EXPENSE_CLASS_BUSINESS,
                                business="40.00", ledger=str(self.category.pk),
                                capture_date=PRE_ANCHOR_DATE)
        body = self.body(response)
        self.assertIn("stays in Needs Review", body)
        self.assertIn("reviewed historical batch", body)
        self.assertIn(reverse("historical_backfill_queue"), body)
        self.assertNotIn('name="token"', body)
        self.assertEqual(self.counts(), before)

    def test_a_funding_account_with_no_chart_link_is_named_instead_of_charted(self):
        views.LedgerAccount.objects.filter(code=f"FA-{self.bank.pk}").delete()
        movement = self.movement(self.bank, -3000, description="Supplier")
        before = self.counts()
        response = self.preview(movement, classification=EXPENSE_CLASS_BUSINESS,
                                business="30.00", ledger=str(self.category.pk))
        body = self.body(response)
        self.assertIn(f"no linked ledger account (expected code FA-{self.bank.pk})", body)
        self.assertIn("Report the account's chart link", body)
        self.assertNotIn('name="token"', body)
        self.assertEqual(self.counts()["ledger_accounts"], before["ledger_accounts"])
        self.assertEqual(StatementMovementResolution.objects.count(), 0)

    def test_a_movement_that_already_has_a_claim_is_refused_not_resolved_twice(self):
        movement = self.movement(self.card, 8925, description="Office supplier")
        preview = self.business_preview(movement, 8925)
        self.confirm(movement, self.token_of(preview))
        before = self.counts()
        response = self.page(movement)
        body = self.body(response)
        self.assertIn("Already resolved — recorded claim", body)
        self.assertIn("New classified expense event", body)
        self.assertNotIn('name="business_amount"', body)
        # a preview submit anyway is refused by the accepted command
        response = self.business_preview(movement, 8925)
        self.assertIn("is already resolved", self.body(response))
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 1)


# ---------------------------------------------------------------------------
# The confirmation token: what it binds, and every way it can be wrong
# ---------------------------------------------------------------------------

class ClassificationTokenTests(ClassificationViewTestBase):
    def setUp(self):
        super().setUp()
        self.movement_row = self.movement(self.card, 10000, description="Office supplier")

    def test_a_confirmation_needs_a_reason_and_keeps_the_reviewed_preview(self):
        preview = self.business_preview(self.movement_row, 10000)
        token = self.token_of(preview)
        digest = re.search(r'<code>([0-9a-f]{64})</code>', self.body(preview)).group(1)
        before = self.counts()
        refused = self.confirm(self.movement_row, token, reason="")
        body = self.body(refused)
        self.assertIn("needs a reason in your own words", body)
        # the very preview reviewed is shown again, with its digest and a confirmation
        # token for the same reviewed payload. The page re-signs the unchanged payload
        # when it re-renders, and django.core.signing stamps a one-second timestamp
        # into every token, so what must match is the payload this page's own verifier
        # reads — not the token string, whose stamp differs whenever a second boundary
        # falls between the preview and the refusal (exercised deterministically in
        # test_the_kept_preview_re_signs_the_same_payload_across_a_second_boundary).
        self.assertIn("Reviewed preview — confirm below only if these exact facts", body)
        self.assertIn(digest, body)
        reviewed_payload, reviewed_refusal = views._read_token(token)
        kept_payload, kept_refusal = views._read_token(self.token_of(refused))
        self.assertIsNone(reviewed_refusal)
        self.assertIsNone(kept_refusal)
        self.assertEqual(kept_payload, reviewed_payload)
        self.assertEqual(kept_payload["digest"], digest)
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        # and the reason is then accepted against the same preview
        confirmed = self.confirm(self.movement_row, token,
                                 reason="This row is the supplier charge I made.")
        self.assertIn("Expense classification confirmed.", self.body(confirmed))
        self.assertEqual(StatementMovementResolution.objects.count(), 1)

    def test_the_kept_preview_re_signs_the_same_payload_across_a_second_boundary(self):
        # The second boundary exercised deterministically, not by wall-clock luck:
        # only this page's own signer is pinned to known seconds, so the preview and
        # the refusal really sign in different seconds. The re-signed token is then a
        # different string, but it decodes through this page's verifier to the exact
        # payload the owner reviewed, writes nothing on the refusal, and confirms the
        # same preview unchanged when the missing reason is added.
        base = int(time.time())
        pinned_second = [base]
        real_timestamp = signing.TimestampSigner.timestamp

        def pinned(self):
            if self.salt == CLASSIFY_SIGNER_SALT:
                return signing.b62_encode(pinned_second[0])
            return real_timestamp(self)

        with mock.patch.object(signing.TimestampSigner, "timestamp", pinned):
            preview = self.business_preview(self.movement_row, 10000)
            token = self.token_of(preview)
            pinned_second[0] = base - 1
            before = self.counts()
            refused = self.confirm(self.movement_row, token, reason="")
            kept = self.token_of(refused)
            self.assertNotEqual(token, kept)
            reviewed_payload, reviewed_refusal = views._read_token(token)
            kept_payload, kept_refusal = views._read_token(kept)
            self.assertIsNone(reviewed_refusal)
            self.assertIsNone(kept_refusal)
            self.assertEqual(kept_payload, reviewed_payload)
            self.assertEqual(self.counts(), before)
            self.assertEqual(StatementMovementResolution.objects.count(), 0)
            # the re-signed token confirms the very preview reviewed
            confirmed = self.confirm(self.movement_row, kept,
                                     reason="This row is the supplier charge I made.")
            self.assertIn("Expense classification confirmed.", self.body(confirmed))
            self.assertEqual(StatementMovementResolution.objects.count(), 1)

    def test_a_forged_or_foreign_token_is_refused_before_any_write(self):
        before = self.counts()
        refused = self.confirm(self.movement_row, "not-a-real-token", reason="purchase")
        self.assertIn("not signed by this classification page", self.body(refused))
        # a token signed with the match page's own salt is not accepted here either
        foreign = signing.dumps(self.payload(self.movement_row), salt=MATCH_SIGNER_SALT)
        refused = self.confirm(self.movement_row, foreign, reason="purchase")
        self.assertIn("not signed by this classification page", self.body(refused))
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)

    def test_a_token_for_another_movement_or_another_actor_is_refused(self):
        other = self.movement(self.personal_card, 7000, description="Other row")
        before = self.counts()
        refused = self.confirm(self.movement_row,
                               self.sign(self.payload(other)), reason="purchase")
        self.assertIn("belongs to a different movement's review", self.body(refused))
        refused = self.confirm(self.movement_row, self.sign(self.payload(
            self.movement_row, actor="someone-else")), reason="purchase")
        self.assertIn("issued for a different actor", self.body(refused))
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        self.assertEqual(ExpenseCapture.objects.count(), 0)

    def test_a_token_issued_for_the_preview_action_is_refused(self):
        before = self.counts()
        refused = self.confirm(self.movement_row, self.sign(self.payload(
            self.movement_row, action="preview")), reason="purchase")
        self.assertIn("not issued by this classification page's preview", self.body(refused))
        # a submitted action the page does not offer is refused outright
        refused = self.page(self.movement_row, {"action": "post_a_journal_line",
                                                "token": self.sign(self.payload(
                                                    self.movement_row))})
        self.assertIn("That action is not one this page offers", self.body(refused))
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)
        self.assertEqual(JournalLine.objects.count(), 0)

    def test_a_malformed_token_payload_is_refused(self):
        before = self.counts()
        for broken in ({"v": 1, "action": "confirm", "movement_id": self.movement_row.pk},
                       self.sign({}),
                       signing.dumps("confirm", salt=CLASSIFY_SIGNER_SALT),
                       self.sign(self.payload(self.movement_row, digest="nothex")),
                       self.sign(self.payload(self.movement_row, business_cents="100")),
                       self.sign(self.payload(self.movement_row, business_cents=True)),
                       self.sign(self.payload(self.movement_row, classification="expense")),
                       self.sign(self.payload(self.movement_row, ack="not-a-digest"))):
            payload = broken if isinstance(broken, str) else self.sign(broken)
            refused = self.confirm(self.movement_row, payload, reason="purchase")
            self.assertIn("token", self.body(refused))
            self.assertIn("Nothing was confirmed", self.body(refused))
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)

    def test_an_expired_token_is_refused(self):
        preview = self.business_preview(self.movement_row, 10000)
        token = self.token_of(preview)
        before = self.counts()
        original = views.PREVIEW_MAX_AGE_SECONDS
        views.PREVIEW_MAX_AGE_SECONDS = -1
        try:
            refused = self.confirm(self.movement_row, token, reason="purchase")
        finally:
            views.PREVIEW_MAX_AGE_SECONDS = original
        self.assertIn("That reviewed preview has expired", self.body(refused))
        self.assertEqual(self.counts(), before)
        self.assertEqual(StatementMovementResolution.objects.count(), 0)

    def test_a_stale_preview_is_refused_when_a_new_occurrence_arrives(self):
        preview = self.business_preview(self.movement_row, 10000)
        token = self.token_of(preview)
        before = self.counts()
        # the owner's second statement occurrence of the same row arrives after the review
        self.occurrence(self.movement_row)
        refused = self.confirm(self.movement_row, token, reason="purchase")
        self.assertIn("Nothing was confirmed", self.body(refused))
        self.assertIn("no longer previews as the classification", self.body(refused))
        self.assertEqual(self.counts()["claims"], before["claims"])
        self.assertEqual(self.counts()["postings"], before["postings"])
        self.assertEqual(self.counts()["lines"], before["lines"])

    def test_confirming_the_same_token_twice_replays_the_recorded_claim(self):
        preview = self.business_preview(self.movement_row, 10000)
        token = self.token_of(preview)
        first = self.confirm(self.movement_row, token, reason="purchase")
        self.assertIn("Expense classification confirmed.", self.body(first))
        claim = self.claim(self.movement_row)
        before = self.counts()
        evidence_before = EvidenceLink.objects.filter(kind="csv_row").count()
        again = self.confirm(self.movement_row, token, reason="purchase")
        self.assertIn("this request replayed the recorded claim", self.body(again))
        self.assertIn("instead of posting a second event", self.body(again))
        self.assertEqual(self.claim(self.movement_row).pk, claim.pk)
        self.assertEqual(self.counts(), before)
        self.assertEqual(EvidenceLink.objects.filter(kind="csv_row").count(),
                         evidence_before)
        # a changed payload under the same request id is refused, not re-posted
        changed = self.confirm(self.movement_row, token, reason="a different reason")
        self.assertIn("Nothing was confirmed", self.body(changed))
        self.assertEqual(self.counts(), before)

    def test_a_confirmation_uses_only_the_facts_the_token_signed(self):
        preview = self.business_preview(self.movement_row, 10000)
        token = self.token_of(preview)
        # the browser fields are ignored entirely: the token's 10000-cent split is what
        # posts, whatever the submitted form says.
        response = self.page(self.movement_row, {
            "action": "confirm", "token": token, "reason": "purchase",
            "classification": EXPENSE_CLASS_PERSONAL, "business_amount": "1.00",
            "personal_amount": "99.00", "expense_ledger": "",
            "capture_date": "2020-01-01", "vendor": "Not the reviewed vendor"})
        self.assertIn("Expense classification confirmed.", self.body(response))
        capture = ExpenseCapture.objects.get()
        self.assertEqual(capture.amount_cents, 10000)
        self.assertEqual(capture.vendor, "Synthetic supplier")
        self.assertEqual(capture.capture_date, STATEMENT_DATE)
        claim = self.claim(self.movement_row)
        self.assertEqual(sorted((line.account.code, line.amount_cents) for line in
                                JournalLine.objects.filter(
                                    entry_id=PostingRecord.objects.get(
                                        pk=claim.posting_id).entry_id)),
                         sorted([("5000", 10000), (f"FA-{self.card.pk}", 10000)]))
