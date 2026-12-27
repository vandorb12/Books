"""M4-005 C3 UI slice tests: the guided historical-backfill pages.

Controlling documents: M4_EXECUTION_PLAN.md C3 (queue -> selection -> signed
preview -> atomic confirm; duplicates, already-posted matches and missing facts
are shown, never hidden), M4_005_TICKET.md (guided backfill with no unrestricted
line editor; OPEN M4-UI-001), M0_CUTOVER_CONTRACT.md (the backfill window is
bounded by the verified checkpoint), and the accepted stage boundary used by the
C1b receipt-review and M4-005 opening pages: GET reads only, the confirm POST is
the only write path. Synthetic data only.

The tests also prove the browser cannot steer the ledger: a source outside the
server-derived candidate list, a post-anchor receipt, a tampered preview, or a
missing component split is refused before any write, and an exact repeat of a
confirmed preview posts nothing new.

The guided-correction tests (independent review F3) hold the same boundary for a
reviewed correction of a backfilled source: the history page and the correction
page read only, the confirm POST is the only write path, the corrected journal
lines and the revision being corrected are derived by the server, smuggled
journal fields are never used, and the original receipt and its accepted review
stay exactly as reviewed.
"""
import re
from datetime import date

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from core import ledger, ledger_cutover as cv
from core import payments as payment_service
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    CLIENT_PAYMENT_RECEIVED,
    Client,
    ClientPayment,
    FinancialAccount,
    HistoricalBackfillBatch,
    HistoricalBatchCorrection,
    HistoricalBatchItem,
    INVOICE_STATUS_FINALIZED,
    Invoice,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_PERSONAL,
    PostingRecord,
    ReceiptComponentReview,
    StatementReconciliation,
)

ANCHOR = date(2026, 8, 31)
PRE_ANCHOR = date(2026, 2, 15)
AFTER_ANCHOR = date(2026, 9, 20)
REVENUE = "4000"
SIGNATURE_RE = re.compile(r'name="preview_signature" value="([^"]+)"')
BATCH_KEY_RE = re.compile(r"Batch identity: <code>([^<]+)</code>")


def _make_owner():
    return User.objects.create_user(username="owner", password="test-password-12345")


class GuidedBackfillUiTests(TestCase):
    def setUp(self):
        _make_owner()
        self.client.login(username="owner", password="test-password-12345")
        self.bank = FinancialAccount.objects.create(
            name="Business Checking",
            account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_BUSINESS,
        )
        ledger.ensure_chart()
        self.bank_code = LedgerAccount.objects.get(source_account=self.bank).code
        self.acme = Client.objects.create(name="Acme")
        cv.record_opening_position(
            account=self.bank,
            closing_balance_cents=100000,
            economic_date=ANCHOR,
            source_ref={"kind": "statement", "ref": "stmt-aug-2026"},
            reviewer="owner",
        )

    # --- fixtures and reads ----------------------------------------------------
    def _receipt(self, amount_cents=20000, on=PRE_ANCHOR, **overrides):
        fields = {
            "client": self.acme,
            "request_id": f"req-{amount_cents}-{on}",
            "amount_cents": amount_cents,
            "status": CLIENT_PAYMENT_RECEIVED,
            "received_on": on,
            "destination_account": self.bank,
            "recorded_by": "owner",
            "reference": "bank-deposit-2026-02-15",
        }
        fields.update(overrides)
        return ClientPayment.objects.create(**fields)

    def _selection(self, payment, service="200.00", reimbursement="0", credit="0", advance="0", reason=None):
        return {
            f"select-{payment.pk}": "on",
            f"service-{payment.pk}": service,
            f"reimbursement-{payment.pk}": reimbursement,
            f"credit-{payment.pk}": credit,
            f"advance-{payment.pk}": advance,
            "reason": reason if reason is not None else "receipts from before the August statement",
        }

    def _state(self):
        return (
            JournalEntry.objects.count(),
            JournalLine.objects.count(),
            PostingRecord.objects.count(),
            ReceiptComponentReview.objects.count(),
            HistoricalBackfillBatch.objects.count(),
            HistoricalBatchItem.objects.count(),
        )

    def _net(self, code):
        debit = sum(
            line.amount_cents
            for line in JournalLine.objects.filter(account__code=code, direction="debit")
        )
        credit = sum(
            line.amount_cents
            for line in JournalLine.objects.filter(account__code=code, direction="credit")
        )
        return debit - credit

    def _preview(self, payment, **overrides):
        response = self.client.post(
            reverse("historical_backfill", args=[self.bank.pk]),
            self._selection(payment, **overrides),
        )
        self.assertEqual(response.status_code, 200)
        match = SIGNATURE_RE.search(response.content.decode("utf-8"))
        return response, (match.group(1) if match else None)

    def _confirm(self, payment, signature, **overrides):
        data = self._selection(payment, **overrides)
        data["preview_signature"] = signature or ""
        return self.client.post(
            reverse("historical_backfill_confirm", args=[self.bank.pk]), data, follow=True
        )

    # 1. Login gate --------------------------------------------------------------
    def test_every_backfill_page_requires_login_and_writes_nothing(self):
        self._receipt()
        before = self._state()
        self.client.logout()
        for url, method in (
            (reverse("historical_backfill_queue"), "get"),
            (reverse("historical_backfill", args=[self.bank.pk]), "get"),
            (reverse("historical_backfill_confirm", args=[self.bank.pk]), "post"),
        ):
            response = getattr(self.client, method)(url)
            self.assertEqual(response.status_code, 302)
            self.assertIn(reverse("login"), response.url)
        self.assertEqual(self._state(), before)

    # 2. The queue is an honest read, not a posting path --------------------------
    def test_queue_names_the_awaiting_history_and_posts_nothing(self):
        receipt = self._receipt()
        before = self._state()
        response = self.client.get(reverse("historical_backfill_queue"))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8")
        self.assertIn("Acme", content)
        self.assertIn("2026-02-15", content)
        self.assertIn("Needs your component split", content)
        self.assertIn("2026-08-31", content)
        self.assertEqual(self._state(), before)
        # A GET on the account page is also read-only, and the confirm URL only
        # accepts POST: a GET there is refused outright, and a POST without a
        # preview is refused before any write.
        response = self.client.get(reverse("historical_backfill", args=[self.bank.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._state(), before)
        self.assertEqual(
            self.client.get(reverse("historical_backfill_confirm", args=[self.bank.pk])).status_code,
            405,
        )
        self.assertEqual(self._state(), before)
        response = self.client.post(
            reverse("historical_backfill_confirm", args=[self.bank.pk]), follow=True
        )
        self.assertIn("No valid preview was attached", response.content.decode("utf-8"))
        self.assertEqual(self._state(), before)

    # 3. The selection POST previews exactly, and records nothing -----------------
    def test_preview_shows_the_exact_effect_without_recording_it(self):
        receipt = self._receipt()
        before = self._state()
        response, signature = self._preview(receipt)
        content = response.content.decode("utf-8")
        self.assertIsNotNone(signature)
        self.assertIn("2026-02-15", content)  # the original economic date
        self.assertIn("2026-08-31", content)  # the bridge is dated at the anchor
        self.assertIn("Opening Equity", content)
        self.assertIn("refused and nothing is recorded", content)
        self.assertEqual(self._state(), before)

    # 4. Confirm posts once, with its bridge, and records the batch ---------------
    def test_confirm_posts_the_batch_once(self):
        receipt = self._receipt()
        preview, signature = self._preview(receipt)
        shown_batch_key = BATCH_KEY_RE.search(preview.content.decode("utf-8")).group(1)
        response = self._confirm(receipt, signature)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8")
        self.assertIn("posted once at their original dates", content)

        self.assertEqual(HistoricalBackfillBatch.objects.count(), 1)
        batch = HistoricalBackfillBatch.objects.get()
        self.assertEqual(batch.account, self.bank)
        self.assertEqual(batch.anchor_date, ANCHOR)
        self.assertEqual(batch.anchor_balance_cents, 100000)
        self.assertEqual(batch.reviewer, "owner")
        # The batch carries the domain's own canonical signature of exactly what
        # was previewed, and the batch identity shown on the preview page.
        self.assertEqual(batch.batch_key, shown_batch_key)
        self.assertEqual(len(batch.review_signature), 64)
        int(batch.review_signature, 16)  # a hex digest, not browser-supplied text
        self.assertTrue(batch.batch_key.startswith(f"backfill-{self.bank.pk}-2026-08-31-"))
        self.assertIn(batch.review_signature[:16], batch.batch_key)
        self.assertEqual(HistoricalBatchItem.objects.filter(batch=batch).count(), 1)
        item = HistoricalBatchItem.objects.get(batch=batch)
        self.assertEqual(item.payment, receipt)
        self.assertEqual(item.event_key, f"evt-receipt-{receipt.pk}")
        self.assertEqual(item.economic_date, PRE_ANCHOR)
        self.assertIsNotNone(item.bridge_entry)

        # One accepted component review, linked to the posting it authorized.
        review = ReceiptComponentReview.objects.get(payment=receipt)
        self.assertEqual(review.service_cents, 20000)
        self.assertEqual(review.event_key, item.event_key)
        self.assertEqual(review.entry_id, item.entry_id)

        # The economic event posted once; the bridge keeps the verified anchor
        # balance at $1,000 and is not income.
        self.assertEqual(JournalEntry.objects.count(), 3)  # opening + event + bridge
        self.assertEqual(PostingRecord.objects.filter(event_key=item.event_key).count(), 1)
        self.assertEqual(self._net(self.bank_code), 100000)
        self.assertEqual(self._net("4000"), -20000)
        self.assertEqual(
            sorted(
                (line.account.code, line.direction, line.amount_cents)
                for line in JournalLine.objects.filter(entry=item.bridge_entry)
            ),
            sorted([(self.bank_code, "credit", 20000), ("3000", "debit", 20000)]),
        )

        # The account page now reports the receipt as already posted, not as
        # awaiting work: already-handled history is shown, never hidden.
        content = self.client.get(
            reverse("historical_backfill", args=[self.bank.pk])
        ).content.decode("utf-8")
        self.assertIn("Already posted in the journal", content)
        self.assertIn(f"evt-receipt-{receipt.pk}", content)
        # The queue is a work list: with nothing left awaiting a batch, this
        # account no longer asks for attention.
        queue = self.client.get(reverse("historical_backfill_queue")).content.decode("utf-8")
        self.assertIn("Nothing is awaiting a backfill batch", queue)

    # 5. An exact repeat posts nothing new -----------------------------------------
    def test_confirming_the_same_preview_again_records_nothing(self):
        receipt = self._receipt()
        _, signature = self._preview(receipt)
        self._confirm(receipt, signature)
        after_first = self._state()

        # A repeated submission of the same confirmed preview is recognized as the
        # batch that already stands, never as a fresh posting or a fresh refusal.
        response = self._confirm(receipt, signature)
        content = response.content.decode("utf-8")
        self.assertIn("already confirmed once", content)
        self.assertIn("Nothing was reviewed, posted or bridged a second time", content)
        self.assertEqual(self._state(), after_first)
        self.assertEqual(self._net(self.bank_code), 100000)

    # 6. A stale preview is refused, not silently re-based ------------------------
    def test_a_changed_source_refuses_the_confirmation_and_posts_nothing(self):
        receipt = self._receipt()
        _, signature = self._preview(receipt)
        ClientPayment.objects.filter(pk=receipt.pk).update(amount_cents=25000)
        before = self._state()
        response = self._confirm(receipt, signature)
        content = response.content.decode("utf-8")
        self.assertIn("Your selection was refused before anything was recorded", content)
        self.assertIn("must add up to that receipt exactly", content)
        self.assertIn("$250.00", content)  # the receipt as it now stands, not as previewed
        self.assertEqual(self._state(), before)
        self.assertEqual(HistoricalBackfillBatch.objects.count(), 0)
        self.assertEqual(ReceiptComponentReview.objects.count(), 0)

    # 7. A preview bound to a different account or owner is refused ---------------
    def test_a_preview_from_elsewhere_is_refused(self):
        receipt = self._receipt()
        _, signature = self._preview(receipt)
        other = FinancialAccount.objects.create(
            name="Other Checking", account_type=ACCOUNT_TYPE_CHECKING, ownership=OWNERSHIP_BUSINESS
        )
        before = self._state()
        smuggled = self._selection(receipt)
        smuggled["preview_signature"] = signature
        response = self.client.post(
            reverse("historical_backfill_confirm", args=[other.pk]),
            smuggled,
            follow=True,
        )
        content = response.content.decode("utf-8")
        self.assertIn("different account", content)
        self.assertEqual(self._state(), before)
        # The same token replayed by a different signed-in owner is refused too.
        self.client.logout()
        User.objects.create_user(username="someone", password="test-password-12345")
        self.client.login(username="someone", password="test-password-12345")
        response = self._confirm(receipt, signature)
        self.assertIn("different signed-in owner", response.content.decode("utf-8"))
        self.assertEqual(self._state(), before)

    # 8. Missing component amounts are never guessed ------------------------------
    def test_a_blank_component_is_refused_and_stays_needs_review(self):
        receipt = self._receipt()
        before = self._state()
        response = self.client.post(
            reverse("historical_backfill", args=[self.bank.pk]),
            self._selection(receipt, service="", reimbursement="0", credit="0", advance="0"),
        )
        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8")
        self.assertIn("not ready to confirm", content)
        self.assertIn("Nothing is guessed for you", content)
        self.assertEqual(self._state(), before)
        self.assertEqual(ReceiptComponentReview.objects.count(), 0)

    # 9. The selection cannot be steered at history the server did not list -------
    def test_post_anchor_and_foreign_sources_cannot_be_selected(self):
        listed = self._receipt()
        outside = self._receipt(amount_cents=50000, on=AFTER_ANCHOR, request_id="req-after-anchor")
        other_bank = FinancialAccount.objects.create(
            name="Second Checking", account_type=ACCOUNT_TYPE_CHECKING, ownership=OWNERSHIP_BUSINESS
        )
        foreign = self._receipt(
            amount_cents=30000, request_id="req-into-another-account", destination_account=other_bank
        )
        before = self._state()
        data = self._selection(listed)
        data[f"select-{outside.pk}"] = "on"
        data[f"select-{foreign.pk}"] = "on"
        response = self.client.post(reverse("historical_backfill", args=[self.bank.pk]), data)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8")
        # Neither smuggled source is offered as a selectable field, and the batch
        # that was previewed contains only the listed pre-anchor receipt.
        self.assertNotIn(f'service-{outside.pk}', content)
        self.assertNotIn(f'service-{foreign.pk}', content)
        self.assertIn(f'service-{listed.pk}', content)
        self.assertEqual(self._state(), before)
        # Even a confirm naming only the post-anchor source posts nothing: the
        # domain re-reads every source row itself.
        _, signature = self._preview(listed)
        data = self._selection(outside)
        data["preview_signature"] = signature
        response = self.client.post(
            reverse("historical_backfill_confirm", args=[self.bank.pk]), data, follow=True
        )
        content = response.content.decode("utf-8")
        self.assertIn("refused before anything was recorded", content)
        self.assertEqual(self._state(), before)
        self.assertEqual(PostingRecord.objects.filter(event_key=f"evt-receipt-{outside.pk}").count(), 0)

    # 10. A personal register gets no business batch or bridge --------------------
    def test_a_personal_account_is_offered_no_batch(self):
        personal = FinancialAccount.objects.create(
            name="Personal Current", account_type=ACCOUNT_TYPE_CHECKING, ownership=OWNERSHIP_PERSONAL
        )
        cv.record_opening_position(
            account=personal,
            closing_balance_cents=500000,
            economic_date=ANCHOR,
            source_ref={"kind": "statement", "ref": "stmt-personal-aug"},
            reviewer="owner",
        )
        receipt = self._receipt(destination_account=personal, request_id="req-personal-pre")
        before = self._state()
        content = self.client.get(
            reverse("historical_backfill", args=[personal.pk])
        ).content.decode("utf-8")
        self.assertIn("personal register", content)
        response = self.client.post(
            reverse("historical_backfill", args=[personal.pk]), self._selection(receipt)
        )
        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8")
        self.assertIn("Select at least one listed source receipt", content)
        self.assertEqual(self._state(), before)
        self.assertEqual(HistoricalBackfillBatch.objects.filter(account=personal).count(), 0)

    # --- the guided correction of a backfilled source (independent review F3) ------

    def _record_state(self):
        return self._state() + (HistoricalBatchCorrection.objects.count(),)

    def _backfill_one(self, payment=None):
        """Confirm one reviewed $200 backfill batch through the guided pages."""
        payment = payment or self._receipt()
        _response, signature = self._preview(payment)
        self._confirm(payment, signature)
        self.assertEqual(HistoricalBackfillBatch.objects.count(), 1)
        self.assertEqual(HistoricalBatchItem.objects.count(), 1)
        return payment

    def _correction_data(
        self,
        amount="150.00",
        service="150.00",
        reimbursement="0",
        credit="0",
        advance="0",
        reference="teller slip 150.00 for this deposit",
        **overrides
    ):
        """Only the owner-stated corrected source facts. No event key, revision,
        journal line, anchor date or anchor balance is ever named here."""
        data = {
            "amount": amount,
            "service": service,
            "reimbursement": reimbursement,
            "credit": credit,
            "advance": advance,
            "evidence_reference": reference,
            "evidence_note": "the deposit slip reads 150.00, not 200.00",
            "reason": "the deposit was $150, not $200",
        }
        data.update(overrides)
        return data

    def _correction_preview(self, payment, **overrides):
        response = self.client.post(
            reverse("historical_backfill_correction", args=[self.bank.pk, payment.pk]),
            self._correction_data(**overrides),
        )
        self.assertEqual(response.status_code, 200)
        match = SIGNATURE_RE.search(response.content.decode("utf-8"))
        return response, (match.group(1) if match else None)

    def _correction_confirm(self, payment, signature, **overrides):
        data = self._correction_data(**overrides)
        data["preview_signature"] = signature or ""
        return self.client.post(
            reverse("historical_backfill_correction_confirm", args=[self.bank.pk, payment.pk]),
            data,
            follow=True,
        )

    # 11. The correction pages are auth-gated and read-only -----------------------
    def test_correction_pages_require_login_and_read_nothing(self):
        payment = self._backfill_one()
        before = self._record_state()
        self.client.logout()
        for url, method in (
            (reverse("historical_backfill_history", args=[self.bank.pk]), "get"),
            (reverse("historical_backfill_correction", args=[self.bank.pk, payment.pk]), "get"),
            (
                reverse("historical_backfill_correction_confirm", args=[self.bank.pk, payment.pk]),
                "post",
            ),
        ):
            response = getattr(self.client, method)(url)
            self.assertEqual(response.status_code, 302)
            self.assertIn(reverse("login"), response.url)
        self.assertEqual(self._record_state(), before)

    # 12. The history page names what the batch reviewed and what stands now ------
    def test_history_page_shows_the_reviewed_batch_and_the_current_result(self):
        payment = self._backfill_one()
        before = self._record_state()
        content = self.client.get(
            reverse("historical_backfill_history", args=[self.bank.pk])
        ).content.decode("utf-8")
        self.assertIn("What the batch reviewed", content)
        self.assertIn("$200.00", content)
        self.assertIn("What stands now", content)
        self.assertIn("No correction has been recorded against this source", content)
        self.assertIn(
            reverse("historical_backfill_correction", args=[self.bank.pk, payment.pk]), content
        )
        # Opening the history is not a posting path.
        self.assertEqual(self._record_state(), before)

    # 13. The correction preview shows the server-derived effect, recording nothing
    def test_correction_preview_names_the_derived_effect_without_recording_it(self):
        payment = self._backfill_one()
        before = self._record_state()
        response, signature = self._correction_preview(payment)
        content = response.content.decode("utf-8")
        self.assertIsNotNone(signature)
        # The page names the revision the ledger derived, not anything typed.
        self.assertIn("posting revision", content)
        self.assertIn("<strong>1</strong>", content)
        self.assertIn("$150.00", content)
        self.assertIn("Its linked opening bridge is corrected with it", content)
        self.assertIn("are <strong>not</strong> rewritten by this correction", content)
        self.assertEqual(self._record_state(), before)
        self.assertEqual(self._net(self.bank_code), 100000)
        self.assertEqual(self._net(REVENUE), -20000)

    # 14. Confirming records the correction once and keeps the verified anchor ----
    def test_confirming_a_correction_records_it_once_and_keeps_the_anchor(self):
        payment = self._backfill_one()
        _preview, signature = self._correction_preview(payment)
        response = self._correction_confirm(payment, signature)
        content = response.content.decode("utf-8")
        self.assertIn("was corrected to revision", content)
        self.assertIn("The original receipt and its accepted review are unchanged", content)
        # Corrected $150 nets $150 historical revenue and the verified $1,000 anchor.
        self.assertEqual(self._net(self.bank_code), 100000)
        self.assertEqual(self._net(REVENUE), -15000)
        self.assertTrue(cv.trial_balance()["balanced"])
        # The original receipt and its accepted review are not rewritten.
        payment.refresh_from_db()
        self.assertEqual(payment.amount_cents, 20000)
        review = ReceiptComponentReview.objects.get(payment=payment)
        self.assertEqual(review.receipt_amount_cents, 20000)
        # The durable correction is the current result, linked to the batch source.
        row = HistoricalBatchCorrection.objects.get()
        self.assertEqual(row.previous_amount_cents, 20000)
        self.assertEqual(row.amount_cents, 15000)
        self.assertEqual(row.previous_revision, 1)
        self.assertGreater(row.revision, 1)
        self.assertEqual(row.payment_id, payment.pk)
        self.assertEqual(row.item_id, HistoricalBatchItem.objects.get().pk)
        # The history page now names the corrected current result and its chain.
        history = self.client.get(
            reverse("historical_backfill_history", args=[self.bank.pk])
        ).content.decode("utf-8")
        self.assertIn("after a reviewed correction", history)
        self.assertIn("$150.00", history)
        self.assertIn("200.00 → 150.00", history)

    # 15. An exact repeat of a confirmed correction records nothing new -----------
    def test_confirming_the_same_correction_again_records_nothing(self):
        payment = self._backfill_one()
        _preview, signature = self._correction_preview(payment)
        self._correction_confirm(payment, signature)
        before = self._record_state()
        response = self._correction_confirm(payment, signature)
        self.assertIn("already confirmed", response.content.decode("utf-8"))
        self.assertEqual(self._record_state(), before)
        self.assertEqual(self._net(REVENUE), -15000)
        self.assertEqual(self._net(self.bank_code), 100000)

    # 16. A correction with no valid attached preview is refused ------------------
    def test_a_correction_without_a_valid_preview_records_nothing(self):
        payment = self._backfill_one()
        before = self._record_state()
        response = self.client.post(
            reverse("historical_backfill_correction_confirm", args=[self.bank.pk, payment.pk]),
            self._correction_data(),
            follow=True,
        )
        self.assertIn("No valid preview was attached", response.content.decode("utf-8"))
        self.assertEqual(self._record_state(), before)
        self.assertEqual(self._net(REVENUE), -20000)
        # A forged signature is refused the same way.
        response = self._correction_confirm(payment, "forged-signature")
        self.assertIn("No valid preview was attached", response.content.decode("utf-8"))
        self.assertEqual(self._record_state(), before)

    # 17. Editing the corrected facts after the preview refuses the confirmation --
    def test_a_correction_changed_after_its_preview_records_nothing(self):
        payment = self._backfill_one()
        _preview, signature = self._correction_preview(payment)
        before = self._record_state()
        response = self._correction_confirm(payment, signature, amount="120.00", service="120.00")
        content = response.content.decode("utf-8")
        self.assertIn("no longer match the details that were previewed", content)
        self.assertEqual(self._record_state(), before)
        self.assertEqual(self._net(REVENUE), -20000)
        self.assertEqual(self._net(self.bank_code), 100000)

    # 18. Smuggled journal, revision and anchor fields are never used -------------
    def test_smuggled_journal_and_anchor_fields_are_never_used(self):
        payment = self._backfill_one()
        smuggled = {
            "revision": 99,
            "event_key": "some-other-event",
            "entry_id": 1,
            "anchor_date": "2030-01-01",
            "closing_balance_cents": 1,
            "lines": "debit 1.00",
        }
        response, signature = self._correction_preview(payment, **smuggled)
        content = response.content.decode("utf-8")
        # The page still names only the ledger-derived revision and the real anchor.
        self.assertIn("<strong>1</strong>", content)
        self.assertIn(ANCHOR.isoformat(), content)
        self.assertNotIn("2030-01-01", content)
        confirm_response = self._correction_confirm(payment, signature, **smuggled)
        self.assertIn("was corrected to revision", confirm_response.content.decode("utf-8"))
        row = HistoricalBatchCorrection.objects.get()
        self.assertEqual(row.event_key, f"evt-receipt-{payment.pk}")
        self.assertEqual(row.previous_revision, 1)
        self.assertEqual(row.amount_cents, 15000)
        # The real anchor is what the bridge was balanced against.
        self.assertEqual(self._net(self.bank_code), 100000)
        self.assertEqual(self._net(REVENUE), -15000)
        self.assertEqual(StatementReconciliation.objects.count(), 0)

    # 19. A blank corrected component or a wrong corrected total stays unresolved -
    def test_a_blank_corrected_component_is_refused(self):
        payment = self._backfill_one()
        before = self._record_state()
        response, signature = self._correction_preview(payment, service="", amount="150.00")
        content = response.content.decode("utf-8")
        self.assertIsNone(signature)
        self.assertIn("not ready to confirm", content)
        self.assertIn("nothing is inferred", content)
        self.assertEqual(self._record_state(), before)
        self.assertEqual(self._net(REVENUE), -20000)

    def test_corrected_components_that_do_not_add_up_are_refused(self):
        payment = self._backfill_one()
        before = self._record_state()
        response, signature = self._correction_preview(payment, amount="150.00", service="140.00")
        content = response.content.decode("utf-8")
        self.assertIsNone(signature)
        self.assertIn("must match that amount exactly", content)
        self.assertEqual(self._record_state(), before)
        self.assertEqual(self._net(REVENUE), -20000)

    # 20. Only a source a confirmed batch recorded can be corrected here ----------
    def test_a_source_the_batch_never_recorded_is_not_offered_for_correction(self):
        payment = self._backfill_one()
        unbackfilled = self._receipt(
            amount_cents=30000, on=date(2026, 4, 1), request_id="req-not-backfilled"
        )
        before = self._record_state()
        response = self.client.get(
            reverse("historical_backfill_correction", args=[self.bank.pk, unbackfilled.pk]),
            follow=True,
        )
        self.assertIn("not a source of a confirmed backfill batch", response.content.decode("utf-8"))
        # And its confirm path refuses too, without writing anything.
        response = self.client.post(
            reverse("historical_backfill_correction_confirm", args=[self.bank.pk, unbackfilled.pk]),
            self._correction_data(),
            follow=True,
        )
        self.assertIn("not a source of a confirmed backfill batch", response.content.decode("utf-8"))
        self.assertEqual(self._record_state(), before)
        self.assertEqual(HistoricalBatchCorrection.objects.count(), 0)
        self.assertEqual(self._net(REVENUE), -20000)

    # 21. A preview whose revision moved underneath it is refused, not re-based --
    def test_a_stale_correction_preview_is_refused_after_the_revision_moved(self):
        payment = self._backfill_one()
        _preview, signature = self._correction_preview(payment)
        # The canonical adapter corrects this event first, moving the revision.
        cv.correct_backfill_event(
            account=self.bank,
            item_event_key=f"evt-receipt-{payment.pk}",
            target_revision=1,
            replacement_lines=[
                {
                    "account_id": LedgerAccount.objects.get(code=self.bank_code).pk,
                    "direction": "debit",
                    "amount_cents": 18000,
                },
                {"account_id": LedgerAccount.objects.get(code=REVENUE).pk, "direction": "credit", "amount_cents": 18000},
            ],
            reviewer="owner",
            reason="the adapter corrected it to $180 first",
            anchor_date=ANCHOR,
        )
        before = self._record_state()
        response = self._correction_confirm(payment, signature)
        content = response.content.decode("utf-8")
        self.assertIn("refused before anything was recorded", content)
        self.assertEqual(self._record_state(), before)
        self.assertEqual(HistoricalBatchCorrection.objects.count(), 0)
        self.assertEqual(self._net(REVENUE), -18000)
        self.assertEqual(self._net(self.bank_code), 100000)

    # 22. Money committed after the preview cannot be erased by that preview -------
    def _commit(self, payment, cents, request_id):
        """Commit real operational money to this backfilled source."""
        invoice = Invoice.objects.create(
            client=self.acme, status=INVOICE_STATUS_FINALIZED, frozen_total_cents=cents
        )
        payment_service.apply_payment(
            payment,
            [{"invoice": invoice, "amount_cents": cents, "effective_date": date(2026, 3, 1)}],
            request_id=request_id,
        )
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, cents)
        return invoice

    def test_a_correction_preview_signed_before_money_was_committed_is_refused(self):
        payment = self._backfill_one()
        # Preview first; then real money is committed against this receipt. The
        # correction may not erase it with a preview that no longer describes it.
        _preview, signature = self._correction_preview(
            payment,
            amount="100.00",
            service="100.00",
            reason="the deposit was $100, not $200",
        )
        self._commit(payment, 15000, "apply-ui-f4-before")

        before = self._record_state()
        response = self._correction_confirm(
            payment,
            signature,
            amount="100.00",
            service="100.00",
            reason="the deposit was $100, not $200",
        )
        content = response.content.decode("utf-8")
        self.assertIn("no longer matches the current account, checkpoint, source receipt", content)
        self.assertIn("nothing was changed", content)
        # Refused atomically: no correction row, no new revision, no moved counter.
        self.assertEqual(self._record_state(), before)
        self.assertEqual(HistoricalBatchCorrection.objects.count(), 0)
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 15000, "the committed money stands")
        self.assertEqual(payment.amount_cents, 20000, "the original evidence stands")
        self.assertEqual(self._net(REVENUE), -20000)
        self.assertEqual(self._net(self.bank_code), 100000)

        # Previewing again now says why, in plain words, and offers nothing to confirm.
        again, second = self._correction_preview(
            payment,
            amount="100.00",
            service="100.00",
            reason="the deposit was $100, not $200",
        )
        plain = again.content.decode("utf-8")
        self.assertIn("money is already committed", plain)
        self.assertIn("Reverse those operations first", plain)
        self.assertIsNone(second)
        self.assertEqual(self._record_state(), before)

    # 23. The preview says the same thing in plain words, offering no signature ----
    def test_the_preview_refuses_an_over_committed_correction_in_plain_language(self):
        payment = self._backfill_one()
        self._commit(payment, 15000, "apply-ui-f4-preview")
        before = self._record_state()
        response, signature = self._correction_preview(
            payment,
            amount="100.00",
            service="100.00",
            reason="the deposit was $100, not $200",
        )
        content = response.content.decode("utf-8")
        self.assertIn("This correction is not ready to confirm", content)
        self.assertIn("already committed", content)
        self.assertIn("Reverse those operations first", content)
        # No confirmable preview is offered for a correction that was refused.
        self.assertIsNone(signature)
        self.assertEqual(self._record_state(), before)
        self.assertEqual(HistoricalBatchCorrection.objects.count(), 0)

    # 24. The corrected split may not delete pool money that is already committed --
    def test_a_corrected_split_below_committed_pool_funds_is_refused(self):
        payment = self._backfill_one()
        self._commit(payment, 15000, "apply-ui-f4-pool")
        before = self._record_state()
        response, signature = self._correction_preview(
            payment,
            amount="200.00",
            service="140.00",
            credit="60.00",
            reason="the deposit included $60 of overpayment",
        )
        content = response.content.decode("utf-8")
        self.assertIn("COMMITTED_POOL_EXCEEDS_CORRECTION", content)
        self.assertIn("already committed", content)
        self.assertIsNone(signature)
        self.assertEqual(self._record_state(), before)
        self.assertEqual(HistoricalBatchCorrection.objects.count(), 0)
        self.assertEqual(self._net(REVENUE), -20000)
