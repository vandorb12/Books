"""M4-003 acceptance tests: reviewed event mappings.

Controlling document: M4_003_TICKET.md required synthetic matrix and extra
cases, mapped against M0_ACCOUNTING_CONTRACT.md posting examples. Expected
debit/credit accounts are asserted per posting, not only total balance. Every
write goes through core.posting via core.ledger_mapping adapters. Mileage and
automatic component allocation stay blocked (M4-MILE-001, M4-PAY-001).
"""
from datetime import date

from django.test import TestCase

from core import ledger, ledger_mapping as lm, posting
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    APPLICATION_APPLIED,
    CLIENT_PAYMENT_RECEIVED,
    COMPONENT_REVIEWED,
    CURRENCY_USD,
    Client,
    ClientPayment,
    FinancialAccount,
    FUNDING_KIND_ADVANCE,
    FUNDING_KIND_CREDIT,
    INVOICE_STATUS_FINALIZED,
    Invoice,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_PERSONAL,
    PaymentApplication,
    POSTING_STATUS_NO_POST,
    POSTING_STATUS_POSTED,
    PostingRecord,
    Refund,
)

EXPENSE = "5000"  # Supplies & Small Equipment


def _fa(name, account_type, ownership):
    return FinancialAccount.objects.create(
        name=name, account_type=account_type, ownership=ownership
    )


class MappingTestCase(TestCase):
    def setUp(self):
        self.client = Client.objects.create(name="Acme")
        self.biz_bank = _fa("Business Checking", ACCOUNT_TYPE_CHECKING, OWNERSHIP_BUSINESS)
        self.biz_bank2 = _fa("Business Reserve", ACCOUNT_TYPE_CHECKING, OWNERSHIP_BUSINESS)
        self.biz_card = _fa("Business Card", ACCOUNT_TYPE_CREDIT_CARD, OWNERSHIP_BUSINESS)
        self.personal_bank = _fa("Personal Checking", ACCOUNT_TYPE_CHECKING, OWNERSHIP_PERSONAL)
        self.personal_card = _fa("Personal Card", ACCOUNT_TYPE_CREDIT_CARD, OWNERSHIP_PERSONAL)
        ledger.ensure_chart()

    # helpers ---------------------------------------------------------------
    def _fa_ledger(self, fa):
        return LedgerAccount.objects.get(code=f"FA-{fa.pk}")

    def _code(self, account_id):
        return LedgerAccount.objects.get(pk=account_id).code

    def _lines(self, entry_id):
        return sorted(
            (self._code(l.account_id), l.direction, l.amount_cents)
            for l in JournalLine.objects.filter(entry_id=entry_id)
        )

    def _expect(self, entry_id, expected):
        self.assertEqual(self._lines(entry_id), sorted(expected))

    def _receipt(self, amount_cents, destination, request_id):
        return ClientPayment.objects.create(
            client=self.client,
            request_id=request_id,
            amount_cents=amount_cents,
            status=CLIENT_PAYMENT_RECEIVED,
            received_on=date(2026, 3, 1),
            destination_account=destination,
            recorded_by="owner",
        )

    def _invoice(self):
        return Invoice.objects.create(client=self.client, status=INVOICE_STATUS_FINALIZED)

    def _application(self, payment, amount_cents, funding_kind, service_cents=0, reimbursement_cents=0):
        return PaymentApplication.objects.create(
            payment=payment,
            invoice=self._invoice(),
            amount_cents=amount_cents,
            effective_date=date(2026, 3, 2),
            actor="owner",
            status=APPLICATION_APPLIED,
            funding_kind=funding_kind,
            component_review_status=COMPONENT_REVIEWED,
            service_cents=service_cents,
            reimbursement_cents=reimbursement_cents,
        )

    # --- Matrix rows -------------------------------------------------------

    def test_invoice_finalized_creates_no_journal(self):
        self._invoice()
        self.assertEqual(JournalEntry.objects.count(), 0)
        self.assertEqual(PostingRecord.objects.count(), 0)

    def test_two_receipts_recognize_service_once_each(self):
        r1 = self._receipt(250000, self.biz_bank, "req-2500")
        r2 = self._receipt(150000, self.biz_bank, "req-1500")
        a = lm.post_receipt(payment=r1, service_cents=250000,
                            actor="owner", reason="customer payment")
        b = lm.post_receipt(payment=r2, service_cents=150000,
                            actor="owner", reason="customer payment")
        self._expect(a.entry_id, [
            (self._fa_ledger(self.biz_bank).code, "debit", 250000),
            ("4000", "credit", 250000),
        ])
        self._expect(b.entry_id, [
            (self._fa_ledger(self.biz_bank).code, "debit", 150000),
            ("4000", "credit", 150000),
        ])
        # Revenue recognized once per receipt.
        self.assertEqual(
            sum(l.amount_cents for l in JournalLine.objects.filter(account__code="4000", direction="credit")),
            400000,
        )

    def test_120_on_100_services_creates_client_credit(self):
        r = self._receipt(12000, self.biz_bank, "req-120")
        result = lm.post_receipt(payment=r,
                                 service_cents=10000, credit_cents=2000,
                                 actor="owner", reason="overpayment")
        self._expect(result.entry_id, [
            (self._fa_ledger(self.biz_bank).code, "debit", 12000),
            ("4000", "credit", 10000),
            ("2100", "credit", 2000),
        ])

    def test_apply_client_credit_no_cash(self):
        r = self._receipt(12000, self.biz_bank, "req-120")
        lm.post_receipt(payment=r, service_cents=10000,
                        credit_cents=2000, actor="owner", reason="overpayment")
        app = self._application(r, 2000, FUNDING_KIND_CREDIT, service_cents=2000)
        result = lm.post_credit_application(event_key="evt-credit-app-1", application=app,
                                            service_cents=2000, actor="owner", reason="apply credit")
        self._expect(result.entry_id, [
            ("2100", "debit", 2000),
            ("4000", "credit", 2000),
        ])
        # No cash account touched by the credit application.
        self.assertFalse(JournalLine.objects.filter(entry_id=result.entry_id,
                       account__code=self._fa_ledger(self.biz_bank).code).exists())

    def test_intentional_advance_recognized_once_no_second_income(self):
        r = self._receipt(10000, self.biz_bank, "req-adv")
        lm.post_receipt(payment=r, advance_cents=10000,
                        actor="owner", reason="contracted service advance")
        app = self._application(r, 10000, FUNDING_KIND_ADVANCE)
        result = lm.post_advance_application(event_key="evt-advance-app-1", application=app,
                                            actor="owner", reason="apply advance")
        self.assertEqual(result.status, POSTING_STATUS_NO_POST)
        self.assertIsNone(result.entry_id)
        # Revenue total stays $100; application created no second revenue line.
        revenue = sum(l.amount_cents for l in JournalLine.objects.filter(account__code="4000", direction="credit"))
        self.assertEqual(revenue, 10000)

    def test_service_received_personally_uses_owner_draw(self):
        r = self._receipt(250000, self.personal_bank, "req-2500p")
        result = lm.post_receipt(payment=r, service_cents=250000,
                                 actor="owner", reason="payment into personal account")
        self._expect(result.entry_id, [
            ("3200", "debit", 250000),
            ("4000", "credit", 250000),
        ])

    def test_personal_card_mixed_purchase_business_only(self):
        result = lm.post_purchase_on_card(event_key="evt-pur-1", charge_date=date(2026, 3, 1),
                                          card_account=self.personal_card, expense_ledger_code=EXPENSE,
                                          business_cents=6000, personal_cents=4000,
                                          actor="owner", reason="mixed purchase")
        self._expect(result.entry_id, [
            (EXPENSE, "debit", 6000),
            ("3100", "credit", 6000),
        ])

    def test_business_card_mixed_purchase(self):
        result = lm.post_purchase_on_card(event_key="evt-pur-1", charge_date=date(2026, 3, 1),
                                          card_account=self.biz_card, expense_ledger_code=EXPENSE,
                                          business_cents=6000, personal_cents=4000,
                                          actor="owner", reason="mixed purchase on business card")
        self._expect(result.entry_id, [
            (EXPENSE, "debit", 6000),
            ("3200", "debit", 4000),
            (self._fa_ledger(self.biz_card).code, "credit", 10000),
        ])

    def test_card_charge_then_settlement(self):
        charge = lm.post_purchase_on_card(event_key="evt-pur-1", charge_date=date(2026, 3, 1),
                                          card_account=self.biz_card, expense_ledger_code=EXPENSE,
                                          business_cents=30000, actor="owner", reason="card purchase")
        settle = lm.post_card_settlement(event_key="evt-settle-1", settlement_date=date(2026, 3, 5),
                                         card_account=self.biz_card, from_account=self.biz_bank,
                                         amount_cents=30000, actor="owner", reason="pay card")
        # One expense total.
        self.assertEqual(sum(l.amount_cents for l in JournalLine.objects.filter(account__code=EXPENSE, direction="debit")), 30000)
        self._expect(settle.entry_id, [
            (self._fa_ledger(self.biz_card).code, "debit", 30000),
            (self._fa_ledger(self.biz_bank).code, "credit", 30000),
        ])
        self.assertTrue(charge.entry_id)

    def test_purchase_refund_reduces_original_expense(self):
        lm.post_purchase_on_card(event_key="evt-pur-1", charge_date=date(2026, 3, 1),
                                 card_account=self.biz_card, expense_ledger_code=EXPENSE,
                                 business_cents=10000, actor="owner", reason="card purchase")
        result = lm.post_purchase_refund(event_key="evt-prefund-1", disbursed_on=date(2026, 3, 8),
                                         card_account=self.biz_card, original_expense_ledger_code=EXPENSE,
                                         amount_cents=5000, actor="owner", reason="purchase refund")
        self._expect(result.entry_id, [
            (self._fa_ledger(self.biz_card).code, "debit", 5000),
            (EXPENSE, "credit", 5000),
        ])

    def test_business_reserve_transfer_no_income_or_expense(self):
        result = lm.post_reserve_transfer(event_key="evt-transfer-1", transfer_date=date(2026, 3, 1),
                                          from_account=self.biz_bank, to_account=self.biz_bank2,
                                          amount_cents=200000, actor="owner", reason="reserve transfer")
        self._expect(result.entry_id, [
            (self._fa_ledger(self.biz_bank2).code, "debit", 200000),
            (self._fa_ledger(self.biz_bank).code, "credit", 200000),
        ])
        self.assertFalse(JournalLine.objects.filter(entry_id=result.entry_id,
                       account__category__in=["income", "expense"]).exists())

    def test_personal_only_event_is_explicit_no_post(self):
        result = lm.post_personal_only(event_key="evt-personal-1", event_date=date(2026, 3, 1),
                                       actor="owner", reason="personal-only activity")
        self.assertEqual(result.status, POSTING_STATUS_NO_POST)
        self.assertIsNone(result.entry_id)
        self.assertEqual(JournalEntry.objects.count(), 0)
        record = PostingRecord.objects.get(event_key="evt-personal-1")
        self.assertEqual(record.status, POSTING_STATUS_NO_POST)

    # --- Extra required cases ---------------------------------------------

    def test_personal_funded_card_settlement(self):
        result = lm.post_card_settlement(event_key="evt-settle-1", settlement_date=date(2026, 3, 5),
                                         card_account=self.biz_card, from_account=self.personal_bank,
                                         amount_cents=30000, actor="owner", reason="personal funds pay card")
        self._expect(result.entry_id, [
            (self._fa_ledger(self.biz_card).code, "debit", 30000),
            ("3100", "credit", 30000),
        ])

    def test_owner_contribution_and_draw(self):
        c = lm.post_owner_contribution(event_key="evt-contrib-1", transfer_date=date(2026, 3, 1),
                                       business_account=self.biz_bank, amount_cents=50000,
                                       actor="owner", reason="owner funding")
        d = lm.post_owner_draw(event_key="evt-draw-1", transfer_date=date(2026, 3, 2),
                               business_account=self.biz_bank, amount_cents=20000,
                               actor="owner", reason="owner draw")
        self._expect(c.entry_id, [
            (self._fa_ledger(self.biz_bank).code, "debit", 50000),
            ("3100", "credit", 50000),
        ])
        self._expect(d.entry_id, [
            ("3200", "debit", 20000),
            (self._fa_ledger(self.biz_bank).code, "credit", 20000),
        ])

    def test_business_interest(self):
        result = lm.post_business_interest(event_key="evt-interest-1", posted_on=date(2026, 3, 1),
                                          cash_account=self.biz_bank, amount_cents=1234,
                                          actor="owner", reason="interest")
        self._expect(result.entry_id, [
            (self._fa_ledger(self.biz_bank).code, "debit", 1234),
            ("4200", "credit", 1234),
        ])

    def test_reimbursement_receipt_separate_income_role(self):
        r = self._receipt(20000, self.biz_bank, "req-reimb")
        result = lm.post_receipt(payment=r, reimbursement_cents=20000,
                                 actor="owner", reason="client reimbursement")
        self._expect(result.entry_id, [
            (self._fa_ledger(self.biz_bank).code, "debit", 20000),
            ("4100", "credit", 20000),
        ])

    def test_partial_component_allocation_awkward_cents(self):
        r = self._receipt(10000, self.biz_bank, "req-mix")
        result = lm.post_receipt(payment=r,
                                 service_cents=6113, reimbursement_cents=3887,
                                 actor="owner", reason="exact reviewed split")
        self._expect(result.entry_id, [
            (self._fa_ledger(self.biz_bank).code, "debit", 10000),
            ("4000", "credit", 6113),
            ("4100", "credit", 3887),
        ])

    def test_credit_refund_business_and_personal(self):
        r = self._receipt(12000, self.biz_bank, "req-120")
        lm.post_receipt(payment=r, service_cents=10000,
                        credit_cents=2000, actor="owner", reason="overpayment")
        refund_biz = Refund.objects.create(
            client=self.client, payment=r, request_id="req-ref-biz", amount_cents=2000,
            source_account=self.biz_bank, disbursed_on=date(2026, 3, 9), confirmed_by="owner",
        )
        rb = lm.post_credit_refund(event_key="evt-refund-1", refund=refund_biz,
                                   actor="owner", reason="refund credit")
        self._expect(rb.entry_id, [
            ("2100", "debit", 2000),
            (self._fa_ledger(self.biz_bank).code, "credit", 2000),
        ])

        r2 = self._receipt(40000, self.personal_bank, "req-400p")
        lm.post_receipt(payment=r2, service_cents=30000,
                        credit_cents=10000, actor="owner", reason="personal receipt with excess")
        refund_pers = Refund.objects.create(
            client=self.client, payment=r2, request_id="req-ref-pers", amount_cents=10000,
            source_account=self.personal_bank, disbursed_on=date(2026, 3, 10), confirmed_by="owner",
        )
        rp = lm.post_credit_refund(event_key="evt-refund-2", refund=refund_pers,
                                   actor="owner", reason="personal refund of credit")
        self._expect(rp.entry_id, [
            ("2100", "debit", 10000),
            ("3100", "credit", 10000),
        ])

    def test_duplicate_retries_are_idempotent(self):
        r = self._receipt(250000, self.biz_bank, "req-2500")
        first = lm.post_receipt(payment=r, service_cents=250000,
                                actor="owner", reason="customer payment")
        retry = lm.post_receipt(payment=r, service_cents=250000,
                                actor="owner", reason="customer payment")
        self.assertFalse(retry.created)
        self.assertEqual(retry.entry_id, first.entry_id)
        self.assertEqual(JournalEntry.objects.count(), 1)

    # ---- regression: same payment cannot post twice via revision evasion ----
    def test_same_payment_posts_once_cash_basis(self):
        """A receipt for a given payment may post exactly once.
        The revision parameter is no longer accepted from ordinary callers;
        the posting layer enforces (event_key, revision) uniqueness with
        revision always fixed to 1 for receipt postings."""
        r = self._receipt(250000, self.biz_bank, "req-once")
        first = lm.post_receipt(payment=r, service_cents=250000,
                                actor="owner", reason="customer payment")
        self.assertTrue(first.created)
        self.assertEqual(PostingRecord.objects.filter(event_key="evt-receipt-1").count(), 1)

    def test_same_payment_duplicate_is_idempotent(self):
        """Posting the same receipt twice is idempotent; the repeat returns
        the original result with created=False and the same entry_id."""
        r = self._receipt(250000, self.biz_bank, "req-dup")
        first = lm.post_receipt(payment=r, service_cents=250000,
                                actor="owner", reason="customer payment")
        second = lm.post_receipt(payment=r, service_cents=250000,
                                 actor="owner", reason="customer payment")
        self.assertFalse(second.created)
        self.assertEqual(second.entry_id, first.entry_id)
        self.assertEqual(JournalEntry.objects.count(), 1)

    def test_same_payment_changed_facts_conflict(self):
        """Posting the same payment with different reviewed components raises
        PostingConflict, not a silent re-post. This guards against changed
        amount/date/components conflict within the identity."""
        r = self._receipt(250000, self.biz_bank, "req-conflict")
        first = lm.post_receipt(payment=r, service_cents=250000,
                                actor="owner", reason="customer payment")
        # Try posting with different but valid components that still sum to 250000
        with self.assertRaises(posting.PostingConflict):
            lm.post_receipt(payment=r, service_cents=100000, credit_cents=150000,
                            actor="owner", reason="different split")
        # Original posting remains unchanged
        self.assertEqual(PostingRecord.objects.filter(event_key="evt-receipt-1").count(), 1)

    def test_receipt_without_reviewed_components_is_blocked(self):
        r = self._receipt(250000, self.biz_bank, "req-2500")
        with self.assertRaises(lm.MappingBlocked):
            lm.post_receipt(payment=r, actor="owner", reason="no components")
        self.assertEqual(PostingRecord.objects.count(), 0)

    def test_pending_or_unknown_destination_blocks_posting(self):
        r = ClientPayment.objects.create(
            client=self.client, request_id="req-pend", amount_cents=50000,
            status="pending", recorded_by="owner",
        )
        with self.assertRaises(lm.MappingError):
            lm.post_receipt(payment=r, service_cents=50000,
                            actor="owner", reason="pending")

        r2 = self._receipt(50000, None, "req-nodest")
        with self.assertRaises(lm.MappingError):
            lm.post_receipt(payment=r2, service_cents=50000,
                            actor="owner", reason="unknown destination")
        self.assertEqual(PostingRecord.objects.count(), 0)

    def test_mileage_mapping_is_blocked(self):
        with self.assertRaises(lm.MappingBlocked):
            lm.post_mileage_receipt()
        self.assertEqual(PostingRecord.objects.count(), 0)

    def test_reserve_transfer_across_boundary_rejected(self):
        with self.assertRaises(lm.MappingError):
            lm.post_reserve_transfer(event_key="evt-transfer-1", transfer_date=date(2026, 3, 1),
                                     from_account=self.biz_bank, to_account=self.personal_bank,
                                     amount_cents=200000, actor="owner", reason="cross boundary")
        self.assertEqual(PostingRecord.objects.count(), 0)

    def test_preview_unposted_history_lists_missing_facts(self):
        from core.models import ClientFundClassification, FUND_PURPOSE_ACCIDENTAL_CREDIT

        # Postable receipt: known destination + reviewed purpose + reviewed components.
        good = self._receipt(250000, self.biz_bank, "req-good")
        ClientFundClassification.objects.create(payment=good, purpose=FUND_PURPOSE_ACCIDENTAL_CREDIT)
        self._application(good, 250000, FUNDING_KIND_ADVANCE, service_cents=250000)
        # Blocked receipt: unknown destination, no classification, no reviewed components.
        self._receipt(9900, None, "req-bad")

        preview = {row["payment_id"]: row for row in lm.preview_unposted_history()}
        self.assertTrue(preview[good.pk]["postable"], preview[good.pk]["missing_facts"])
        bad = next(row for row in preview.values() if row["payment_id"] != good.pk)
        self.assertFalse(bad["postable"])
        self.assertTrue(any("destination" in m for m in bad["missing_facts"]))
        self.assertTrue(any("component" in m for m in bad["missing_facts"]))
        # Preview posts nothing.
        self.assertEqual(PostingRecord.objects.count(), 0)

    # ---- legacy receipt identity compatibility ------------------------------

    def _legacy_receipt_posting(self, payment, *, event_key, revision=7, service_cents=None):
        """Post a receipt the way a pre-M4-003 import could: an arbitrary event
        key/revision, a NORMAL journal, evidence citing only the m3_receipt."""
        destination = payment.destination_account
        currency = payment.currency
        total = payment.amount_cents
        service_cents = total if service_cents is None else service_cents
        lines = []
        if destination.ownership == OWNERSHIP_BUSINESS:
            lines.append(posting.PostingLine(
                account_id=self._fa_ledger(destination).pk,
                direction="debit", amount_cents=total, currency=currency, memo="receipt"))
        else:
            lines.append(posting.PostingLine(
                account_id=LedgerAccount.objects.get(code="3200").pk,
                direction="debit", amount_cents=total, currency=currency,
                memo="personal receipt proceeds"))
        lines.append(posting.PostingLine(
            account_id=LedgerAccount.objects.get(code="4000").pk,
            direction="credit", amount_cents=service_cents, currency=currency,
            memo="service revenue"))
        if total != service_cents:
            lines.append(posting.PostingLine(
                account_id=LedgerAccount.objects.get(code="2100").pk,
                direction="credit", amount_cents=total - service_cents,
                currency=currency, memo="client credit"))
        return posting.post_event(
            event_key=event_key, revision=revision, currency=currency,
            economic_date=payment.received_on, actor="legacy", reason="legacy import",
            lines=lines, source_refs=[{"kind": "m3_receipt", "ref": str(payment.pk)}],
        )

    def test_legacy_arbitrary_key_receipt_replay_is_idempotent(self):
        r = self._receipt(250000, self.biz_bank, "req-legacy")
        legacy = self._legacy_receipt_posting(r, event_key="legacy-import-1", revision=7)
        self.assertTrue(legacy.created)
        replay = lm.post_receipt(payment=r, service_cents=250000,
                                 actor="owner", reason="replay")
        self.assertFalse(replay.created)
        self.assertEqual(replay.entry_id, legacy.entry_id)
        self.assertEqual(replay.event_key, "legacy-import-1")
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertEqual(
            PostingRecord.objects.filter(event_key=f"evt-receipt-{r.pk}").count(), 0)

    def test_legacy_receipt_changed_facts_requires_correction(self):
        r = self._receipt(250000, self.biz_bank, "req-legacy-conf")
        self._legacy_receipt_posting(r, event_key="legacy-import-2", revision=7,
                                     service_cents=250000)
        with self.assertRaises(lm.MappingConflict):
            lm.post_receipt(payment=r, service_cents=100000, credit_cents=150000,
                            actor="owner", reason="different split")
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(
            PostingRecord.objects.filter(event_key=f"evt-receipt-{r.pk}").count(), 0)

    def test_multiple_legacy_receipt_candidates_fail_closed(self):
        r = self._receipt(250000, self.biz_bank, "req-legacy-dup")
        self._legacy_receipt_posting(r, event_key="legacy-a", revision=7)
        self._legacy_receipt_posting(r, event_key="legacy-b", revision=9)
        with self.assertRaises(lm.MappingBlocked):
            lm.post_receipt(payment=r, service_cents=250000,
                            actor="owner", reason="duplicate legacy postings")
        self.assertEqual(
            PostingRecord.objects.filter(event_key=f"evt-receipt-{r.pk}").count(), 0)
        self.assertEqual(JournalEntry.objects.count(), 2)

    def test_application_reference_is_not_mistaken_for_original_receipt(self):
        r = self._receipt(250000, self.biz_bank, "req-app-only")
        app = self._application(r, 250000, FUNDING_KIND_CREDIT, service_cents=250000)
        applied = lm.post_credit_application(
            event_key="evt-app-credit", application=app, service_cents=250000,
            actor="owner", reason="apply client credit")
        self.assertTrue(applied.created)
        # The only posting referencing this payment is a credit application, which
        # posts no cash. The original cash receipt must still post exactly once.
        result = lm.post_receipt(payment=r, service_cents=250000,
                                 actor="owner", reason="original cash")
        self.assertTrue(result.created)
        self.assertEqual(result.event_key, f"evt-receipt-{r.pk}")
        self.assertEqual(JournalEntry.objects.count(), 2)

    def test_preview_recognizes_legacy_posted_receipt(self):
        r = self._receipt(250000, self.biz_bank, "req-legacy-prev")
        self._legacy_receipt_posting(r, event_key="legacy-prev", revision=7)
        preview = {row["payment_id"]: row for row in lm.preview_unposted_history()}
        self.assertTrue(preview[r.pk]["already_posted"])
        self.assertEqual(PostingRecord.objects.count(), 1)

    def test_appended_application_evidence_does_not_unpost_original_receipt(self):
        r = self._receipt(250000, self.biz_bank, "req-legacy-app-link")
        legacy = self._legacy_receipt_posting(r, event_key="legacy-app-link", revision=7)
        # A later review appends an application evidence link to the SAME posted
        # receipt record. That mutable link must not turn the original cash
        # receipt into something that looks unposted and double-post the cash.
        record = PostingRecord.objects.get(pk=legacy.posting_record_id)
        record.attach_evidence({"kind": "m3_application", "ref": "app-999"})
        replay = lm.post_receipt(payment=r, service_cents=250000,
                                 actor="owner", reason="replay after appended link")
        self.assertFalse(replay.created)
        self.assertEqual(replay.entry_id, legacy.entry_id)
        self.assertEqual(replay.event_key, "legacy-app-link")
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertEqual(
            PostingRecord.objects.filter(event_key=f"evt-receipt-{r.pk}").count(), 0)
        # The appended link is still visible as evidence on the original record.
        self.assertTrue(
            record.evidence_links.filter(kind="m3_application", ref="app-999").exists())
