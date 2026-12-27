"""M4-003 C1b: the guided receipt review UI through its actual routes.

Controlling documents: ``M4_EXECUTION_PLAN.md`` C1b (guided receipt review ->
exact preview -> confirm -> journal), ``M4_003_TICKET.md``, ``M4_005_TICKET.md``
walkthrough cases 1-4, ``M3_M4_HANDOFF.md`` provenance, ``M0_POSTING_RULES.md``
invariants 1-4, ``M0_TECHNICAL_PLAN.md`` exact cents.

These tests drive the real URLs (queue, review form, preview POST, confirm POST)
with the Django test client — not the service API directly. The service itself
is already VERIFIED (C1a); what is proven here is the route boundary: GETs and
previews write nothing, only the confirm POST can write, a confirmation must
carry the server-signed preview bound to this receipt and this actor, refusals
leave no partial state, and the accepted review links to the journal entry it
posted.
"""

import re
from datetime import date
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from core import funds
from core import ledger
from core import ledger_corrections as corrections
from core import ledger_cutover as cv
from core import ledger_mapping as lm
from core import posting
from core import receipt_review as rr
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    CLIENT_PAYMENT_PENDING,
    CLIENT_PAYMENT_RECEIVED,
    CLIENT_PAYMENT_REVERSED,
    CURRENCY_USD,
    Client,
    ClientFundClassification,
    ClientPayment,
    FinancialAccount,
    FUND_PURPOSE_SERVICE_ADVANCE,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_PERSONAL,
    PeriodImpact,
    PostingRecord,
    RECONCILIATION_LOCKED,
    ReceiptComponentReview,
    StatementReconciliation,
)

PASSWORD = "c1b-review-password"
MARCH = date(2026, 3, 1)
REVENUE = "4000"
CREDITS = "2100"
DRAW = "3200"
REIMBURSEMENTS = "4100"


def _fa(name, account_type=ACCOUNT_TYPE_CHECKING, ownership=OWNERSHIP_BUSINESS):
    return FinancialAccount.objects.create(
        name=name, account_type=account_type, ownership=ownership
    )


class RouteFixture(TestCase):
    """Shared scaffolding: a signed-in owner, one bank, one personal account."""

    def setUp(self):
        self.owner = User.objects.create_user(username="owner", password=PASSWORD)
        self.client.login(username="owner", password=PASSWORD)
        self.acme = Client.objects.create(name="Acme")
        self.biz_bank = _fa("Business Checking")
        self.personal_bank = _fa("Personal Checking", ownership=OWNERSHIP_PERSONAL)
        ledger.ensure_chart()
        self.bank_code = LedgerAccount.objects.get(source_account=self.biz_bank).code

    def _receipt(self, amount_cents, destination=None, request_id="req-1", **overrides):
        fields = {
            "client": self.acme,
            "request_id": request_id,
            "amount_cents": amount_cents,
            "status": CLIENT_PAYMENT_RECEIVED,
            "received_on": MARCH,
            "destination_account": destination if destination is not None else self.biz_bank,
            "recorded_by": "owner",
        }
        fields.update(overrides)
        return ClientPayment.objects.create(**fields)

    def _data(self, service="0", reimbursement="0", credit="0", advance="0",
              reason="bank statement shows 100 for work and 20 overpaid"):
        """A complete four-part split. Every component is explicit: the default
        for an unspecified component is a typed ``0`` (an explicit none), and a
        test that means an *unresolved* fact passes ``""`` on purpose."""
        return {
            "service": service,
            "reimbursement": reimbursement,
            "credit": credit,
            "advance": advance,
            "reason": reason,
        }

    def _preview(self, payment, data):
        """Run the preview stage and return (html, signed token)."""
        response = self.client.post(reverse("receipt_review", args=[payment.pk]), data)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        match = re.search(r'name="preview_signature" value="([^"]+)"', html)
        self.assertIsNotNone(match, "a preview that offers confirmation must be signed")
        return html, match.group(1)

    def _confirm(self, payment, data, token):
        return self.client.post(
            reverse("receipt_review_confirm", args=[payment.pk]),
            dict(data, preview_signature=token),
        )

    def _counts(self):
        return {
            "review": ReceiptComponentReview.objects.count(),
            "posting": PostingRecord.objects.count(),
            "entry": JournalEntry.objects.count(),
            "line": JournalLine.objects.count(),
            "impact": PeriodImpact.objects.count(),
            "classification": ClientFundClassification.objects.count(),
            "payment": ClientPayment.objects.count(),
        }

    def _expect_no_writes(self):
        counts = {k: v for k, v in self._counts().items() if k != "payment"}
        self.assertEqual(
            counts,
            {"review": 0, "posting": 0, "entry": 0, "line": 0, "impact": 0,
             "classification": 0},
            "GETs, previews and refusals must write nothing",
        )

    def _messages(self, response):
        """One searchable string of everything the page told the owner."""
        self.assertEqual(
            response.status_code, 200, "messages are only readable on a rendered page"
        )
        return " | ".join(str(m) for m in response.context["messages"])

    def _landed(self, response):
        """Follow one redirect and return the page the owner actually landed on,
    where the message the flow left for them is rendered."""
        self.assertEqual(response.status_code, 302)
        return self.client.get(response["Location"])

    def _journal_id(self, response):
        """The journal entry a successful confirmation redirected to."""
        self.assertEqual(response.status_code, 302)
        return int(response["Location"].split("/")[-2])

    def _entry_codes(self, entry_id):
        return sorted(
            (line.account.code, line.direction, line.amount_cents)
            for line in JournalLine.objects.filter(entry_id=entry_id)
        )


class NormalFlowTest(RouteFixture):
    """Walkthrough case 1: bank receipt $120.00 = $100.00 service + $20.00
    accidental client overpayment, reviewed once into the journal."""

    def test_blank_form_preview_confirm_posts_once_and_links_the_journal(self):
        payment = self._receipt(12000, request_id="req-c1b-normal")

        # The queue honestly lists it as needing review before anything is done.
        queue = self.client.get(reverse("receipt_review_queue"))
        self.assertEqual(queue.status_code, 200)
        self.assertIn("Needs ledger review", queue.content.decode())

        # GET shows the fixed receipt facts and four blank component fields.
        page = self.client.get(reverse("receipt_review", args=[payment.pk]))
        self.assertEqual(page.status_code, 200)
        html = page.content.decode()
        for field in ("service", "reimbursement", "credit", "advance"):
            self.assertIn(f'name="{field}"', html)
        self.assertIn("Acme", html)
        self.assertIn("120.00", html)
        self._expect_no_writes()

        # Preview POST: exact effect shown, nothing written.
        data = self._data(service="100.00", reimbursement="0", credit="20.00", advance="0")
        html, token = self._preview(payment, data)
        self.assertIn(self.bank_code, html)  # debit the receipt's ledger account
        self.assertIn(REVENUE, html)         # service income
        self.assertIn(CREDITS, html)         # money owed back, not income
        self.assertIn("100.00", html)
        self.assertIn("20.00", html)
        self._expect_no_writes()

        # Confirm POST: posts once and redirects into the readable journal.
        response = self._confirm(payment, data, token)
        if response.status_code != 302:
            self.fail(f"confirm refused: {self._messages(response)}\n{response.content.decode()[:2000]}")
        follow = self._landed(response)
        self.assertEqual(follow.status_code, 200)
        entry_id = self._journal_id(response)
        after = self._counts()

        self.assertEqual(ReceiptComponentReview.objects.count(), 1)
        review = ReceiptComponentReview.objects.get()
        self.assertEqual(review.payment_id, payment.pk)
        self.assertEqual(
            {
                "service_cents": review.service_cents,
                "reimbursement_cents": review.reimbursement_cents,
                "credit_cents": review.credit_cents,
                "advance_cents": review.advance_cents,
            },
            {"service_cents": 10000, "reimbursement_cents": 0,
             "credit_cents": 2000, "advance_cents": 0},
        )
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(review.entry_id, entry_id)
        self.assertEqual(
            self._entry_codes(entry_id),
            sorted(
                [
                    (self.bank_code, "debit", 12000),
                    (REVENUE, "credit", 10000),
                    (CREDITS, "credit", 2000),
                ]
            ),
        )

        # Afterwards the queue and the receipt page report the accepted review.
        queue = self.client.get(reverse("receipt_review_queue"))
        self.assertIn("Ledger reviewed — immutable", queue.content.decode())
        page = self.client.get(reverse("receipt_review", args=[payment.pk]))
        self.assertIn("Accepted ledger review", page.content.decode())
        self.assertNotIn('name="service"', page.content.decode())  # no re-review form
        self.assertEqual(
            self._counts(), after,
            "viewing an accepted review must not add any review, posting or entry",
        )


class AuthBoundaryTest(RouteFixture):
    """Nothing in the receipt-review flow is reachable without signing in, and
    the anonymous refusal happens before any stage could write anything."""

    def test_anonymous_queue_form_preview_and_confirm_are_all_refused(self):
        payment = self._receipt(12000, request_id="req-c1b-anon")
        self.client.logout()

        for url in (
            reverse("receipt_review_queue"),
            reverse("receipt_review", args=[payment.pk]),
        ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 302)
            self.assertIn("login", response["Location"])

        preview = self.client.post(
            reverse("receipt_review", args=[payment.pk]), self._data(service="120.00")
        )
        self.assertEqual(preview.status_code, 302)
        self.assertIn("login", preview["Location"])

        confirm = self.client.post(
            reverse("receipt_review_confirm", args=[payment.pk]),
            dict(self._data(service="120.00"), preview_signature="forged-token"),
        )
        self.assertEqual(confirm.status_code, 302)
        self.assertIn("login", confirm["Location"])
        self._expect_no_writes()


class ComponentCaseTest(RouteFixture):
    """Walkthrough cases 2 and 3: a personal destination that never becomes
    business cash, and separate service / reimbursement / credit / advance
    components with their own durable provenance."""

    def test_reimbursement_income_stays_separate_from_service_income(self):
        payment = self._receipt(15000, request_id="req-c1b-reimb")
        data = self._data(service="100.00", reimbursement="50.00")
        html, token = self._preview(payment, data)
        self.assertIn("Client Reimbursements", html)
        response = self._confirm(payment, data, token)
        self.assertEqual(response.status_code, 302)
        entry_id = self._journal_id(response)
        self.assertEqual(
            self._entry_codes(entry_id),
            sorted(
                [
                    (self.bank_code, "debit", 15000),
                    (REVENUE, "credit", 10000),
                    (REIMBURSEMENTS, "credit", 5000),
                ]
            ),
        )
        review = ReceiptComponentReview.objects.get()
        self.assertEqual(
            (review.service_cents, review.reimbursement_cents), (10000, 5000)
        )

    def test_personal_destination_never_becomes_business_cash(self):
        payment = self._receipt(
            25000, self.personal_bank, request_id="req-c1b-personal"
        )
        data = self._data(
            service="250.00", reason="client paid straight into my personal account"
        )
        html, token = self._preview(payment, data)
        # The preview names the proceeds as owner use of them, not bank cash.
        self.assertIn("Owner Draws", html)
        response = self._confirm(payment, data, token)
        self.assertEqual(response.status_code, 302)
        entry_id = self._journal_id(response)
        self.assertEqual(
            self._entry_codes(entry_id),
            sorted([(DRAW, "debit", 25000), (REVENUE, "credit", 25000)]),
        )
        # A personal account is never a business ledger asset.
        self.assertEqual(
            LedgerAccount.objects.filter(source_account=self.personal_bank).count(), 0
        )

    def test_intentional_advance_is_service_income_yet_a_separate_durable_fact(self):
        payment = self._receipt(15000, request_id="req-c1b-advance")
        data = self._data(
            service="100.00",
            advance="50.00",
            reason="100 for March work, 50 the client agreed to pay ahead",
        )
        html, token = self._preview(payment, data)
        # Both amounts are shown separately on the preview being confirmed.
        self.assertIn("100.00", html)
        self.assertIn("50.00", html)
        response = self._confirm(payment, data, token)
        self.assertEqual(response.status_code, 302)
        entry_id = self._journal_id(response)
        # Recognized together as service income, on one revenue line…
        self.assertEqual(
            self._entry_codes(entry_id),
            sorted([(self.bank_code, "debit", 15000), (REVENUE, "credit", 15000)]),
        )
        # …while the advance provenance survives as its own recorded fact.
        review = ReceiptComponentReview.objects.get()
        self.assertEqual((review.service_cents, review.advance_cents), (10000, 5000))
        self.assertEqual(
            ClientFundClassification.objects.get(payment=payment).purpose,
            FUND_PURPOSE_SERVICE_ADVANCE,
        )


class AmountInputTest(RouteFixture):
    """Partial and awkward-cent amounts, and every refusal the owner can cause
    by typing. A refusal records nothing, keeps what was typed, and offers no
    confirmation until a fresh preview is produced."""

    def _refused(self, payment, data, phrase):
        response = self.client.post(
            reverse("receipt_review", args=[payment.pk]), data
        )
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn(phrase, html)
        self.assertNotIn('name="preview_signature"', html)  # nothing to confirm
        self._expect_no_writes()
        return html

    def test_blank_fields_stay_unresolved_facts_and_are_named(self):
        payment = self._receipt(12000, request_id="req-c1b-blank")
        html = self._refused(
            payment,
            self._data(service="", reimbursement="", credit="", advance=""),
            "Nothing was recorded",
        )
        for label in ("service income", "purchase reimbursement", "client credit",
                      "intentional advance"):
            self.assertIn(f"Enter the {label} amount", html)

    def test_partial_components_refuse_and_keep_the_typed_amounts(self):
        payment = self._receipt(12000, request_id="req-c1b-partial")
        html = self._refused(
            payment,
            self._data(service="100.00", reimbursement="", credit="", advance=""),
            "Nothing was recorded",
        )
        self.assertIn("Enter the client credit amount", html)
        self.assertIn('value="100.00"', html)  # what was typed is not lost

    def test_total_mismatch_is_refused_against_the_exact_receipt_amount(self):
        payment = self._receipt(12000, request_id="req-c1b-mismatch")
        html = self._refused(
            payment,
            self._data(service="100.00", reimbursement="10.00"),
            "add up to the receipt exactly",
        )
        self.assertIn("$120.00", html)
        self.assertIn("$110.00", html)

    def test_negative_component_is_refused(self):
        payment = self._receipt(12000, request_id="req-c1b-negative")
        self._refused(
            payment,
            self._data(service="140.00", credit="-20.00"),
            "cannot be negative",
        )

    def test_sub_cent_component_is_refused(self):
        payment = self._receipt(12000, request_id="req-c1b-subcent")
        self._refused(
            payment,
            self._data(service="100.001", credit="20.00"),
            "limited to cents",
        )

    def test_non_plain_amount_spelling_is_refused_before_any_parsing(self):
        payment = self._receipt(12000, request_id="req-c1b-nonplain")
        for spelling in ("$100", "1e2", "1,00", "100."):
            self._refused(
                payment,
                self._data(service=spelling, credit="20.00"),
                "plain dollar amount",
            )

    def test_awkward_cent_split_posts_the_exact_cents(self):
        payment = self._receipt(12345, request_id="req-c1b-odd")
        data = self._data(service="77.77", reimbursement="45.68")
        _, token = self._preview(payment, data)
        response = self._confirm(payment, data, token)
        self.assertEqual(response.status_code, 302)
        entry_id = self._journal_id(response)
        self.assertEqual(
            self._entry_codes(entry_id),
            sorted(
                [
                    (self.bank_code, "debit", 12345),
                    (REVENUE, "credit", 7777),
                    (REIMBURSEMENTS, "credit", 4568),
                ]
            ),
        )
        review = ReceiptComponentReview.objects.get()
        self.assertEqual((review.service_cents, review.reimbursement_cents), (7777, 4568))


class PreviewGuardTest(RouteFixture):
    """A confirmation is only accepted when it carries this receipt's own,
    current, server-signed preview. A forged, foreign, tampered or stale one
    records nothing."""

    def test_confirmation_without_a_valid_preview_records_nothing(self):
        payment = self._receipt(12000, request_id="req-c1b-notoken")
        data = self._data(service="100.00", credit="20.00")
        for forged in ("", "not-a-signature", "abc.def.ghi"):
            response = self._confirm(payment, data, forged)
            self.assertEqual(response.status_code, 200)
            self.assertIn("No valid preview", self._messages(response))
        self._expect_no_writes()

    def test_a_preview_from_another_receipt_is_refused(self):
        payment = self._receipt(12000, request_id="req-c1b-foreign-a")
        other = self._receipt(9000, request_id="req-c1b-foreign-b")
        _, foreign_token = self._preview(other, self._data(service="90.00"))
        response = self._confirm(
            payment, self._data(service="100.00", credit="20.00"), foreign_token
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("different receipt", self._messages(response))
        self._expect_no_writes()

    def test_a_preview_made_by_another_signed_in_owner_is_refused(self):
        payment = self._receipt(12000, request_id="req-c1b-otheractor")
        User.objects.create_user(username="someone-else", password=PASSWORD)
        data = self._data(service="100.00", credit="20.00")
        self.client.login(username="someone-else", password=PASSWORD)
        _, their_token = self._preview(payment, data)
        self.client.login(username="owner", password=PASSWORD)
        response = self._confirm(payment, data, their_token)
        self.assertEqual(response.status_code, 200)
        self.assertIn("different signed-in owner", self._messages(response))
        self._expect_no_writes()

    def test_hidden_component_amounts_cannot_be_changed_after_the_preview(self):
        payment = self._receipt(12000, request_id="req-c1b-tamper")
        data = self._data(service="100.00", credit="20.00")
        _, token = self._preview(payment, data)
        # Still a valid four-part split that adds to 120.00 — but not the one
        # that was previewed, so the signed preview refuses to vouch for it.
        response = self._confirm(
            payment, self._data(service="120.00", credit="0"), token
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("no longer match the amounts that were previewed", self._messages(response))
        self._expect_no_writes()

    def test_receipt_facts_changed_after_the_preview_refuse_the_confirmation(self):
        payment = self._receipt(12000, request_id="req-c1b-changed")
        data = self._data(service="100.00", credit="20.00")
        _, token = self._preview(payment, data)
        ClientPayment.objects.filter(pk=payment.pk).update(
            received_on=date(2026, 3, 5), evidence_note="corrected reference"
        )
        response = self._confirm(payment, data, token)
        self.assertEqual(response.status_code, 200)
        self.assertIn("changed after the review was previewed", self._messages(response))
        self._expect_no_writes()

    def test_receiving_account_changed_after_the_preview_refuses_the_confirmation(self):
        payment = self._receipt(12000, request_id="req-c1b-chandest")
        data = self._data(service="100.00", credit="20.00")
        _, token = self._preview(payment, data)
        ClientPayment.objects.filter(pk=payment.pk).update(
            destination_account=self.personal_bank.pk
        )
        response = self._confirm(payment, data, token)
        self.assertEqual(response.status_code, 200)
        self.assertIn("changed after the review was previewed", self._messages(response))
        self._expect_no_writes()
        self.assertEqual(
            LedgerAccount.objects.filter(source_account=self.personal_bank).count(), 0
        )

    def test_a_receipt_posted_by_another_path_after_the_preview_is_never_posted_twice(
        self,
    ):
        payment = self._receipt(12000, request_id="req-c1b-race")
        data = self._data(service="100.00", credit="20.00")
        _, token = self._preview(payment, data)
        # Another accepted path posts the very same split before the owner confirms.
        posted = lm.post_receipt(
            payment=payment, service_cents=10000, credit_cents=2000,
            actor="legacy-importer", reason="posted before this review existed",
        )
        response = self._confirm(payment, data, token)
        follow = self._landed(response)
        self.assertIn("nothing was posted a second time", self._messages(follow))
        # The accepted review attaches to the posting that already stands: one
        # posting, one entry, no second cash line.
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(
            PostingRecord.objects.filter(event_key=posted.event_key).count(), 1
        )
        review = ReceiptComponentReview.objects.get()
        self.assertEqual(review.entry_id, posted.entry_id)
        self.assertEqual(review.revision, posted.revision)
        self.assertEqual(
            self._entry_codes(posted.entry_id),
            sorted(
                [
                    (self.bank_code, "debit", 12000),
                    (REVENUE, "credit", 10000),
                    (CREDITS, "credit", 2000),
                ]
            ),
        )

    def test_a_receipt_posted_differently_after_the_preview_refuses_a_second_posting(
        self,
    ):
        payment = self._receipt(12000, request_id="req-c1b-race-facts")
        posted = lm.post_receipt(
            payment=payment, service_cents=12000,
            actor="legacy-importer", reason="posted before this review existed",
        )
        data = self._data(service="100.00", credit="20.00")
        _, token = self._preview(payment, data)
        response = self._confirm(payment, data, token)
        self.assertEqual(response.status_code, 200)
        self.assertIn("already posted as", self._messages(response))
        self.assertIn("linked correction", self._messages(response))
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(ReceiptComponentReview.objects.count(), 0)
        self.assertEqual(
            self._entry_codes(posted.entry_id),
            sorted([(self.bank_code, "debit", 12000), (REVENUE, "credit", 12000)]),
        )


class DuplicateSubmissionTest(RouteFixture):
    """Walkthrough case 4: repeating a confirmation never doubles money."""

    def test_confirming_the_same_preview_twice_records_it_exactly_once(self):
        payment = self._receipt(12000, request_id="req-c1b-dupe")
        data = self._data(service="100.00", credit="20.00")
        _, token = self._preview(payment, data)

        first = self._confirm(payment, data, token)
        self.assertEqual(first.status_code, 302)
        after_first = self._counts()
        self.assertEqual(after_first["review"], 1)
        self.assertEqual(after_first["posting"], 1)
        self.assertEqual(after_first["entry"], 1)

        second = self._confirm(payment, data, token)
        self.assertEqual(second.status_code, 302)
        self.assertEqual(second["Location"], first["Location"])  # the same entry
        landed = self._messages(self._landed(second))
        self.assertIn("Nothing was reviewed, posted or changed a second time", landed)
        self.assertEqual(self._counts(), after_first)

        # And a third time through the page, still nothing new.
        third = self._confirm(payment, data, token)
        self.assertEqual(third.status_code, 302)
        self.assertEqual(self._counts(), after_first)

    def test_an_accepted_review_cannot_be_re_reviewed_from_the_page(self):
        payment = self._receipt(12000, request_id="req-c1b-immutable")
        data = self._data(service="100.00", credit="20.00")
        _, token = self._preview(payment, data)
        self._confirm(payment, data, token)
        after = self._counts()

        # The page no longer offers a form; a hand-built POST is refused either
        # way, with the same amounts or with different ones.
        refused = self.client.post(reverse("receipt_review", args=[payment.pk]), data)
        self.assertIn(
            "already accepted and immutable", self._messages(self._landed(refused))
        )
        different = self.client.post(
            reverse("receipt_review", args=[payment.pk]),
            self._data(service="60.00", credit="60.00"),
        )
        self.assertIn(
            "already accepted and immutable", self._messages(self._landed(different))
        )
        self.assertEqual(self._counts(), after)


class PostingFailureTest(RouteFixture):
    """A failure partway through the confirmation leaves no partial state."""

    def test_a_late_failure_rolls_back_and_the_receipt_can_still_be_posted_once(self):
        payment = self._receipt(12000, request_id="req-c1b-rollback")
        data = self._data(service="100.00", credit="20.00")
        _, token = self._preview(payment, data)

        original = funds.classify_funds

        def explode(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("simulated late failure inside the write transaction")

        rr.funds.classify_funds = explode
        try:
            with self.assertRaises(RuntimeError):
                self._confirm(payment, data, token)
        finally:
            rr.funds.classify_funds = original

        # Nothing survived: no review, no posting, no journal, no classification.
        self._expect_no_writes()

        # The receipt is intact and reviewable: confirming again posts it once.
        _, fresh_token = self._preview(payment, data)
        response = self._confirm(payment, data, fresh_token)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(ReceiptComponentReview.objects.count(), 1)
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertEqual(JournalEntry.objects.count(), 1)


class ExistingHistoryHonestyTest(RouteFixture):
    """Walkthrough case 8 and the C1b existing-history requirement: already
    posted, corrected, pre-anchor, locked and incomplete receipts are reported
    honestly, with their journal links, and never re-posted or re-reviewed."""

    def _legacy_post(self, payment):
        return posting.post_event(
            event_key="legacy-c1b-history", revision=7, currency=CURRENCY_USD,
            economic_date=payment.received_on, actor="legacy", reason="legacy import",
            lines=[
                {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk,
                 "direction": "debit", "amount_cents": payment.amount_cents},
                {"account_id": LedgerAccount.objects.get(code=REVENUE).pk,
                 "direction": "credit", "amount_cents": payment.amount_cents},
            ],
            source_refs=[{"kind": "m3_receipt", "ref": str(payment.pk)}],
        )

    def test_already_posted_history_is_shown_as_history_not_as_a_new_review(self):
        payment = self._receipt(12000, request_id="req-c1b-legacy")
        posted = self._legacy_post(payment)

        queue = self.client.get(reverse("receipt_review_queue"))
        html = queue.content.decode()
        self.assertIn("Already posted from earlier records", html)
        journal_link = reverse("journal_entry", args=[posted.entry_id])
        self.assertIn(journal_link, html)

        page = self.client.get(reverse("receipt_review", args=[payment.pk]))
        html = page.content.decode()
        self.assertIn("already posted in the journal from earlier records", html)
        self.assertNotIn('name="service"', html)  # no form offered
        self.assertIn(journal_link, html)

        # Typing amounts anyway cannot produce a preview or a second posting.
        refused = self.client.post(
            reverse("receipt_review", args=[payment.pk]),
            self._data(service="100.00", credit="20.00"),
        )
        self.assertIn("Nothing was recorded", self._messages(self._landed(refused)))
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(ReceiptComponentReview.objects.count(), 0)

    def test_a_corrected_chain_is_reported_and_its_history_stands(self):
        payment = self._receipt(12000, request_id="req-c1b-corrected")
        posted = lm.post_receipt(
            payment=payment, service_cents=12000,
            actor="owner", reason="posted before review existed",
        )
        corrections.reverse_and_replace(
            posted.event_key,
            target_revision=1,
            replacement_lines=[
                {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk,
                 "direction": "debit", "amount_cents": 12000},
                {"account_id": LedgerAccount.objects.get(code=REVENUE).pk,
                 "direction": "credit", "amount_cents": 10000},
                {"account_id": LedgerAccount.objects.get(code=CREDITS).pk,
                 "direction": "credit", "amount_cents": 2000},
            ],
            actor="owner", reason="corrected reviewed split",
            economic_date=date(2026, 3, 3),
        )
        chain_before = (PostingRecord.objects.count(), JournalEntry.objects.count())

        queue = self.client.get(reverse("receipt_review_queue"))
        self.assertIn("Corrected history stands", queue.content.decode())
        page = self.client.get(reverse("receipt_review", args=[payment.pk]))
        html = page.content.decode()
        self.assertIn("reversed or corrected forward", html)
        self.assertNotIn('name="service"', html)
        self.assertIn("/journal/", html)  # the corrected chain is reachable

        refused = self.client.post(
            reverse("receipt_review", args=[payment.pk]), self._data(service="120.00")
        )
        self.assertEqual(refused.status_code, 302)
        self.assertIn("Nothing was recorded", self._messages(self._landed(refused)))
        self.assertEqual(
            (PostingRecord.objects.count(), JournalEntry.objects.count()), chain_before
        )
        self.assertEqual(ReceiptComponentReview.objects.count(), 0)

    def test_a_pre_anchor_receipt_displays_the_reviewed_backfill_requirement(self):
        cv.record_opening_position(
            account=self.biz_bank, closing_balance_cents=50000,
            economic_date=date(2026, 6, 1),
            source_ref={"kind": "statement", "ref": "stmt-2026-06-01"},
            reviewer="owner",
        )
        payment = self._receipt(12000, request_id="req-c1b-preanchor")
        # The checkpoint's own records (its opening entry and impact) stand; this
        # is about what the receipt-review pages add, which must be nothing.
        anchor_before = self._counts()

        queue = self.client.get(reverse("receipt_review_queue"))
        self.assertIn("Awaiting the historical backfill step", queue.content.decode())
        page = self.client.get(reverse("receipt_review", args=[payment.pk]))
        html = page.content.decode()
        self.assertIn("reviewed backfill step", html)
        self.assertNotIn('name="service"', html)  # no preview can be built for it

        refused = self.client.post(
            reverse("receipt_review", args=[payment.pk]), self._data(service="120.00")
        )
        self.assertEqual(refused.status_code, 302)
        self.assertIn("Nothing was recorded", self._messages(self._landed(refused)))
        self.assertEqual(
            PostingRecord.objects.filter(event_key=f"evt-receipt-{payment.pk}").count(), 0
        )
        self.assertEqual(ReceiptComponentReview.objects.count(), 0)
        self.assertEqual(self._counts(), anchor_before)

    def test_a_locked_reconciliation_period_refuses_a_new_posting(self):
        StatementReconciliation.objects.create(
            account=self.biz_bank, period_start=MARCH, period_end=date(2026, 3, 31),
            status=RECONCILIATION_LOCKED, reviewed_by="owner", note="prior close",
        )
        payment = self._receipt(12000, request_id="req-c1b-locked")
        page = self.client.get(reverse("receipt_review", args=[payment.pk]))
        html = page.content.decode()
        self.assertIn("locked by a verified statement reconciliation", html)
        self.assertNotIn('name="service"', html)

        refused = self.client.post(
            reverse("receipt_review", args=[payment.pk]), self._data(service="120.00")
        )
        self.assertEqual(refused.status_code, 302)
        self.assertIn("Nothing was recorded", self._messages(self._landed(refused)))
        self._expect_no_writes()
        self.assertEqual(
            StatementReconciliation.objects.get().status, RECONCILIATION_LOCKED
        )

    def test_unconfirmed_and_reversed_receipts_are_listed_without_being_mistaken_for_posted(
        self,
    ):
        pending = self._receipt(
            12000, request_id="req-c1b-pending", status=CLIENT_PAYMENT_PENDING,
            received_on=None, destination_account=None,
        )
        reversed_ = self._receipt(
            8000, request_id="req-c1b-reversed", status=CLIENT_PAYMENT_REVERSED
        )

        queue = self.client.get(reverse("receipt_review_queue")).content.decode()
        self.assertIn("Not confirmed as received yet", queue)
        self.assertIn("Reversed — posts nothing", queue)

        for payment in (pending, reversed_):
            page = self.client.get(reverse("receipt_review", args=[payment.pk]))
            html = page.content.decode()
            self.assertNotIn('name="service"', html)
            refused = self.client.post(
                reverse("receipt_review", args=[payment.pk]), self._data(service="120.00")
            )
            self.assertEqual(refused.status_code, 302)
            self.assertIn("Nothing was recorded", self._messages(self._landed(refused)))
        self._expect_no_writes()


class DisplayedSourceCaptureTest(RouteFixture):
    """C1b-F1: the preview page and the signed token must describe one source.

    ``prepare_receipt_review`` builds its plan — and therefore the signature a
    confirmation must carry — from freshly read facts. A page rendered from a row
    it loaded earlier could display one receipt while signing another. These probes
    move the receipt row on both sides of the plan build and require the route to
    either display exactly the plan's recorded facts or refuse the preview."""

    def _wrap_prepare(self, before=None, after=None):
        """Run ``before`` just before, and ``after`` just after, the real prepare."""
        original = rr.prepare_receipt_review

        def wrapped(source, components, **kwargs):
            if before is not None:
                before(source)
            plan = original(source, components, **kwargs)
            if after is not None:
                after(source)
            return plan

        return patch(
            "core.receipt_review_views.rr.prepare_receipt_review", side_effect=wrapped
        )

    def test_a_fact_changed_just_before_the_plan_is_built_is_what_gets_displayed(self):
        payment = self._receipt(
            12000, request_id="req-c1b-capture-before",
            reference="evidence-A", evidence_note="note-A",
        )
        data = self._data(service="100.00", credit="20.00")

        def move(row):
            ClientPayment.objects.filter(pk=row.pk).update(
                reference="evidence-B", evidence_note="note-B", received_on=date(2026, 3, 5)
            )

        with self._wrap_prepare(before=move):
            html, token = self._preview(payment, data)

        # The owner sees the receipt the plan actually stands on, not the row the
        # page happened to load first.
        self.assertIn("evidence-B", html)
        self.assertIn("note-B", html)
        self.assertIn("March 5, 2026", html)
        self.assertNotIn("evidence-A", html)
        self.assertNotIn("note-A", html)
        self.assertNotIn("March 1, 2026", html)
        self._expect_no_writes()

        # Confirming that preview posts exactly the facts that were displayed.
        entry_id = self._journal_id(self._confirm(payment, data, token))
        review = ReceiptComponentReview.objects.get()
        self.assertEqual(review.entry_id, entry_id)
        self.assertEqual(
            review.source_identity["evidence"],
            {"reference": "evidence-B", "evidence_note": "note-B"},
        )
        self.assertEqual(review.source_identity["received_on"], "2026-03-05")

    def test_every_displayed_source_fact_is_bound_not_only_the_reference(self):
        payment = self._receipt(12000, request_id="req-c1b-capture-facts")
        other_client = Client.objects.create(name="Globex")
        data = self._data(service="100.00", credit="20.00")

        def move(row):
            # Client, dates and evidence are part of the signed source identity, so
            # what the page displays has to move with them. (A changed amount is a
            # separate probe: it is caught before any preview is offered.)
            ClientPayment.objects.filter(pk=row.pk).update(
                client=other_client,
                notice_date=date(2026, 2, 20),
                bank_posted_on=date(2026, 3, 4),
                reference="evidence-B",
                evidence_note="note-B",
                received_on=date(2026, 3, 5),
            )

        with self._wrap_prepare(before=move):
            html, token = self._preview(payment, data)
        self.assertIn("Globex", html)
        self.assertIn("March 5, 2026", html)
        self.assertIn("evidence-B", html)
        self.assertNotIn("Acme", html)
        self.assertNotIn("March 1, 2026", html)
        self._expect_no_writes()
        # The confirmation stands on the same identity the page displayed.
        entry_id = self._journal_id(self._confirm(payment, data, token))
        review = ReceiptComponentReview.objects.get()
        self.assertEqual(review.client_id, other_client.pk)
        self.assertEqual(review.entry_id, entry_id)
        self.assertEqual(review.source_identity["client_id"], other_client.pk)
        self.assertEqual(
            self._entry_codes(entry_id),
            sorted(
                [
                    (self.bank_code, "debit", 12000),
                    (REVENUE, "credit", 10000),
                    (CREDITS, "credit", 2000),
                ]
            ),
        )

    def _refused_page(self, response):
        """The page the owner actually ends on after a refused preview: either the
        form page re-rendered with the typed amounts, or the review page the refusal
        redirected to."""
        return self._landed(response) if response.status_code == 302 else response

    def _shown(self, page):
        """Everything the page told the owner, rendered or queued as a message."""
        return page.content.decode() + " | " + " | ".join(str(m) for m in page.context["messages"])

    def test_a_fact_changed_after_the_plan_is_built_refuses_the_preview(self):
        payment = self._receipt(12000, request_id="req-c1b-capture-after", reference="evidence-A")
        data = self._data(service="100.00", credit="20.00")

        def move(row):
            ClientPayment.objects.filter(pk=row.pk).update(
                reference="evidence-C", amount_cents=13000
            )

        with self._wrap_prepare(after=move):
            refused = self.client.post(
                reverse("receipt_review", args=[payment.pk]), data
            )
        page = self._refused_page(refused)
        self.assertNotIn('name="preview_signature"', page.content.decode())  # nothing honest to confirm
        self.assertIn("changed while you were filling this in", self._shown(page))
        self.assertIn('value="100.00"', page.content.decode())  # what was typed is kept
        self._expect_no_writes()

    def test_a_changed_receiving_account_identity_refuses_the_preview(self):
        payment = self._receipt(12000, request_id="req-c1b-capture-account")
        data = self._data(service="100.00", credit="20.00")

        def move(row):
            # The receiving account's own identity is part of what the preview
            # binds: retyping it after the plan was built cannot leave the page
            # describing the account the plan no longer stands on.
            FinancialAccount.objects.filter(pk=self.biz_bank.pk).update(
                account_type=ACCOUNT_TYPE_CREDIT_CARD
            )

        with self._wrap_prepare(after=move):
            refused = self.client.post(
                reverse("receipt_review", args=[payment.pk]), data
            )
        page = self._refused_page(refused)
        self.assertNotIn('name="preview_signature"', page.content.decode())
        self.assertIn("changed while you were filling this in", self._shown(page))
        self._expect_no_writes()


class MoneyUnitsTest(RouteFixture):
    """C1b-F2: the owner-facing banner states exact dollars and cents of the
    receipt's currency. The durable component cents stay untouched."""

    def test_the_confirmation_and_the_replay_both_state_dollars_not_internal_cents(self):
        payment = self._receipt(12000, request_id="req-c1b-units")
        data = self._data(service="100.00", credit="20.00")
        _, token = self._preview(payment, data)

        first = self._messages(self._landed(self._confirm(payment, data, token)))
        self.assertIn("service income $100.00 USD", first)
        self.assertIn("client credit $20.00 USD", first)
        self.assertNotIn("service income 10000", first)
        self.assertNotIn("client credit 2000", first)

        again = self._messages(self._landed(self._confirm(payment, data, token)))
        self.assertIn("already accepted and posted once", again)
        self.assertIn("service income $100.00 USD", again)
        self.assertIn("client credit $20.00 USD", again)
        self.assertNotIn("10000", again)
        self.assertNotIn("2000", again)

        review = ReceiptComponentReview.objects.get()
        self.assertEqual(review.service_cents, 10000)
        self.assertEqual(review.credit_cents, 2000)

    def test_an_awkward_cent_split_is_stated_in_exact_dollars_and_cents(self):
        payment = self._receipt(12345, request_id="req-c1b-units-awkward")
        data = self._data(service="123.45", reimbursement="0.00", credit="0.00", advance="0")
        _, token = self._preview(payment, data)
        banner = self._messages(self._landed(self._confirm(payment, data, token)))
        self.assertIn("service income $123.45 USD", banner)
        self.assertEqual(ReceiptComponentReview.objects.get().service_cents, 12345)


class NavigationTest(RouteFixture):
    """The owner can actually reach this flow from the pages they already use."""

    def test_queue_and_review_are_reachable_from_payments_and_navigation(self):
        payment = self._receipt(12000, request_id="req-c1b-nav")

        listing = self.client.get(reverse("payment_list")).content.decode()
        self.assertIn(reverse("receipt_review_queue"), listing)

        base = self.client.get(reverse("journal")).content.decode()
        self.assertIn(reverse("receipt_review_queue"), base)

        detail = self.client.get(reverse("payment_detail", args=[payment.pk])).content.decode()
        self.assertIn(reverse("receipt_review", args=[payment.pk]), detail)

        review = self.client.get(reverse("receipt_review", args=[payment.pk])).content.decode()
        self.assertIn(reverse("receipt_review_queue"), review)
        self.assertIn(reverse("payment_detail", args=[payment.pk]), review)
        self._expect_no_writes()
