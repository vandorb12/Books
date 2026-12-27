"""M4-003 C2a tests: actual M3 application actions reach the ledger.

Controlling documents: M4_003_TICKET.md (reviewed event mappings) and
M4_EXECUTION_PLAN.md C2a ("Integrate actual operational actions, not just
standalone adapter fixtures"); M3_M4_HANDOFF.md (funding provenance: a
credit/advance consumption is never a second new receipt);
M0_ACCOUNTING_CONTRACT.md rows 28-34; M0_POSTING_RULES.md invariants 1-4; and
OPEN M4-PAY-001 (no automatic component allocation: an application posts only
when the owner supplied exact component amounts).

These tests drive the REAL production path end to end:
  record receipt -> confirm_receipt_review (posts the receipt once)
  -> payments.apply_payment (the same service the guided apply view calls)
  -> the posting boundary (PostingRecord/JournalEntry/JournalLine).
No adapter is called by hand here: if the guided action does not reach posting,
these tests fail.
"""
from datetime import date

from django.test import TestCase

from core import ledger
from core import payments
from core import receipt_review as rr
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    CLIENT_PAYMENT_RECEIVED,
    COMPONENT_REVIEWED,
    COMPONENT_UNREVIEWED,
    Client,
    ClientPayment,
    FinancialAccount,
    FUNDING_KIND_ADVANCE,
    FUNDING_KIND_CREDIT,
    FUNDING_KIND_DIRECT,
    INVOICE_STATUS_FINALIZED,
    Invoice,
    JournalLine,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    PaymentApplication,
    POSTING_STATUS_NO_POST,
    POSTING_STATUS_POSTED,
    PostingRecord,
)

MARCH = date(2026, 3, 1)
REVENUE = "4000"
REIMBURSEMENTS = "4100"
CREDITS = "2100"


def _fa(name):
    return FinancialAccount.objects.create(
        name=name, account_type=ACCOUNT_TYPE_CHECKING, ownership=OWNERSHIP_BUSINESS
    )


class ReviewedApplicationPostingTests(TestCase):
    """A $120 receipt reviewed as $100 service + $20 credit, then the $20
    credit applied to a later invoice: Dr Client Credits / Cr reviewed income,
    no cash, and no second recognition of the $100."""

    def setUp(self):
        self.client = Client.objects.create(name="Acme")
        self.biz_bank = _fa("Business Checking")
        ledger.ensure_chart()
        self.bank_code = LedgerAccount.objects.get(source_account=self.biz_bank).code

    # helpers ---------------------------------------------------------------
    def _comps(self, service=0, reimbursement=0, credit=0, advance=0):
        return {
            "service_cents": service,
            "reimbursement_cents": reimbursement,
            "credit_cents": credit,
            "advance_cents": advance,
        }

    def _reviewed_receipt(self, amount_cents, comps, request_id="req-1"):
        """The real guided receipt path: explicit review, then confirm/post."""
        payment = ClientPayment.objects.create(
            client=self.client,
            request_id=request_id,
            amount_cents=amount_cents,
            status=CLIENT_PAYMENT_RECEIVED,
            received_on=MARCH,
            destination_account=self.biz_bank,
            recorded_by="owner",
        )
        plan = rr.prepare_receipt_review(payment, comps)
        outcome = rr.confirm_receipt_review(
            payment,
            comps,
            actor="owner",
            reason="reviewed receipt",
            expected_signature=plan.signature,
            reviewed_on=MARCH,
        )
        return payment, outcome

    def _invoice(self, total_cents):
        return Invoice.objects.create(
            client=self.client,
            status=INVOICE_STATUS_FINALIZED,
            frozen_total_cents=total_cents,
        )

    def _code(self, account_id):
        return LedgerAccount.objects.get(pk=account_id).code

    def _lines(self, entry_id):
        return sorted(
            (self._code(l.account_id), l.direction, l.amount_cents)
            for l in JournalLine.objects.filter(entry_id=entry_id)
        )

    def _expect(self, entry_id, expected):
        self.assertEqual(self._lines(entry_id), sorted(expected))

    def _total(self, code, direction):
        return sum(
            l.amount_cents
            for l in JournalLine.objects.filter(account__code=code, direction=direction)
        )

    def _application(self, payment, amount_cents, **item_extras):
        item = {
            "invoice": self._invoice(amount_cents),
            "amount_cents": amount_cents,
            "effective_date": date(2026, 3, 2),
        }
        item.update(item_extras)
        return payments.apply_payment(
            payment, [item], actor="owner", request_id=item.pop("request_id", None)
        )[0]

    def _posted_for(self, application):
        """The posting the real apply action must have produced for this row."""
        return PostingRecord.objects.filter(
            event_key=f"evt-application-{application.pk}"
        ).first()

    # --- C2a core: the credit-funded application reaches posting -------------

    def test_reviewed_credit_component_application_posts_credit_income_no_cash(self):
        payment, receipt = self._reviewed_receipt(
            12000, self._comps(service=10000, credit=2000), "req-120"
        )
        self._expect(receipt.entry_id, [
            (self.bank_code, "debit", 12000),
            (REVENUE, "credit", 10000),
            (CREDITS, "credit", 2000),
        ])

        application = self._application(
            payment,
            2000,
            source_receipt_credit=True,
            service_cents=2000,
            request_id="apply-credit-1",
        )
        self.assertEqual(application.funding_kind, FUNDING_KIND_CREDIT)
        self.assertEqual(application.component_review_status, COMPONENT_REVIEWED)
        self.assertEqual(application.service_cents, 2000)

        record = self._posted_for(application)
        self.assertIsNotNone(
            record,
            "the real apply_payment action must reach the posting boundary for a "
            "reviewed credit-funded application",
        )
        self.assertEqual(record.status, POSTING_STATUS_POSTED)
        self._expect(record.entry_id, [
            (CREDITS, "debit", 2000),
            (REVENUE, "credit", 2000),
        ])
        # No cash movement: the credit application never re-receipts the money.
        self.assertFalse(
            JournalLine.objects.filter(
                entry_id=record.entry_id, account__code=self.bank_code
            ).exists()
        )
        # Cash recognized once ($120); income recognized exactly once each part.
        self.assertEqual(self._total(self.bank_code, "debit"), 12000)
        self.assertEqual(self._total(REVENUE, "credit"), 12000)
        # The credit liability is fully consumed.
        self.assertEqual(self._total(CREDITS, "credit") - self._total(CREDITS, "debit"), 0)

    def test_reviewed_credit_application_links_receipt_and_application_evidence(self):
        payment, _receipt = self._reviewed_receipt(
            12000, self._comps(service=10000, credit=2000), "req-120b"
        )
        application = self._application(
            payment, 2000, source_receipt_credit=True, service_cents=2000
        )
        record = self._posted_for(application)
        self.assertIsNotNone(record)
        # V1_PORTABILITY: the posted journal carries the exact source identity of
        # both the application and the receipt it draws from.
        entry_refs = {(r["kind"], r["ref"]) for r in record.entry.source_refs}
        self.assertIn(("m3_application", str(application.pk)), entry_refs)
        self.assertIn(("m3_receipt", str(payment.pk)), entry_refs)
        cached_refs = {(r["kind"], r["ref"]) for r in record.evidence_refs}
        self.assertIn(("m3_application", str(application.pk)), cached_refs)
        self.assertIn(("m3_receipt", str(payment.pk)), cached_refs)

    def test_credit_application_replay_posts_exactly_once(self):
        payment, _receipt = self._reviewed_receipt(
            12000, self._comps(service=10000, credit=2000), "req-120c"
        )
        invoice = self._invoice(2000)
        item = {
            "invoice": invoice,
            "amount_cents": 2000,
            "effective_date": date(2026, 3, 2),
            "source_receipt_credit": True,
            "service_cents": 2000,
        }
        first = payments.apply_payment(payment, [item], actor="owner", request_id="apply-once")
        second = payments.apply_payment(payment, [item], actor="owner", request_id="apply-once")

        self.assertEqual(
            [a.pk for a in first], [a.pk for a in second], "replay must return the original rows"
        )
        self.assertEqual(PaymentApplication.objects.filter(payment=payment).count(), 1)
        self.assertEqual(
            PostingRecord.objects.filter(event_key=f"evt-application-{first[0].pk}").count(), 1
        )
        self.assertEqual(self._total(CREDITS, "debit"), 2000)
        self.assertEqual(self._total(REVENUE, "credit"), 12000)

    # --- C2a: advance and direct provenance -----------------------------------

    def test_reviewed_advance_application_records_no_second_income(self):
        payment, _receipt = self._reviewed_receipt(
            10000, self._comps(advance=10000), "req-adv"
        )
        application = self._application(
            payment, 10000, source_receipt_advance=True, request_id="apply-adv"
        )
        self.assertEqual(application.funding_kind, FUNDING_KIND_ADVANCE)

        record = self._posted_for(application)
        self.assertIsNotNone(
            record,
            "an applied reviewed advance must record an explicit no-business-posting "
            "decision, not nothing at all",
        )
        self.assertEqual(record.status, POSTING_STATUS_NO_POST)
        self.assertIsNone(record.entry_id)
        # Revenue stays $100: applying an advance never recognizes it twice.
        self.assertEqual(self._total(REVENUE, "credit"), 10000)
        self.assertEqual(self._total(self.bank_code, "debit"), 10000)

    def test_direct_application_on_reviewed_receipt_never_double_counts_cash_or_income(self):
        payment, _receipt = self._reviewed_receipt(
            10000, self._comps(service=10000), "req-direct"
        )
        application = self._application(payment, 10000, request_id="apply-direct")
        self.assertEqual(application.funding_kind, FUNDING_KIND_DIRECT)

        record = self._posted_for(application)
        self.assertIsNotNone(
            record,
            "a reviewed direct application must record why it posts nothing "
            "(the receipt already recognized the cash and income)",
        )
        self.assertEqual(record.status, POSTING_STATUS_NO_POST)
        self.assertEqual(self._total(self.bank_code, "debit"), 10000)
        self.assertEqual(self._total(REVENUE, "credit"), 10000)

    # --- C2a: reviewed pools are real limits ---------------------------------

    def test_credit_draw_cannot_exceed_the_reviewed_credit_component(self):
        payment, _receipt = self._reviewed_receipt(
            12000, self._comps(service=10000, credit=2000), "req-pool-1"
        )
        with self.assertRaises(payments.PaymentServiceError):
            self._application(
                payment, 2500, source_receipt_credit=True, service_cents=2500
            )
        # Refusal leaves no residue: no application row, no posting.
        self.assertEqual(PaymentApplication.objects.filter(payment=payment).count(), 0)
        self.assertEqual(PostingRecord.objects.count(), 1)  # only the receipt
        self.assertEqual(self._total(CREDITS, "debit"), 0)

    def test_direct_draw_cannot_silently_consume_a_reviewed_credit_component(self):
        payment, _receipt = self._reviewed_receipt(
            12000, self._comps(service=10000, credit=2000), "req-pool-2"
        )
        # $10,000 of reviewed service money is available directly; the $20 credit
        # is a separate reviewed pool and a direct draw may not spend it.
        with self.assertRaises(payments.PaymentServiceError):
            self._application(payment, 10001)
        self.assertEqual(PaymentApplication.objects.filter(payment=payment).count(), 0)

    def test_reviewed_components_must_be_exact_before_anything_posts(self):
        payment, _receipt = self._reviewed_receipt(
            12000, self._comps(service=10000, credit=2000), "req-exact"
        )
        # A reviewed application whose components do not sum to the applied amount
        # is refused (M4-PAY-001: nothing is inferred to fill the gap).
        with self.assertRaises(payments.PaymentServiceError):
            self._application(
                payment, 2000, source_receipt_credit=True, service_cents=1500
            )
        self.assertEqual(PaymentApplication.objects.filter(payment=payment).count(), 0)
        self.assertEqual(PostingRecord.objects.count(), 1)

    # --- C2a: the accepted unreviewed operational flow stays unposted ---------

    def test_unreviewed_application_stays_operational_and_needs_review(self):
        payment, _receipt = self._reviewed_receipt(
            12000, self._comps(service=10000, credit=2000), "req-unreviewed"
        )
        application = self._application(
            payment, 2000, source_receipt_credit=True, request_id="apply-plain"
        )
        # No automatic allocation: components stay unreviewed and nothing posts.
        self.assertEqual(application.component_review_status, COMPONENT_UNREVIEWED)
        self.assertIsNone(application.service_cents)
        self.assertIsNone(self._posted_for(application))
        self.assertEqual(PostingRecord.objects.count(), 1)  # only the receipt
        self.assertEqual(self._total(CREDITS, "debit"), 0)
        # The operational money effect is still real and visible.
        self.assertEqual(payments.invoice_balance_cents(application.invoice), 0)
        status = rr.receipt_review_status(payment)
        self.assertTrue(status["reviewed"])
        self.assertTrue(status["posted"])

    def test_posting_never_happens_on_a_read(self):
        payment, _receipt = self._reviewed_receipt(
            12000, self._comps(service=10000, credit=2000), "req-reads"
        )
        before = PostingRecord.objects.count()
        payments.available_funds_cents(payment)
        payments.invoice_applied_cents(self._invoice(1))
        rr.receipt_review_status(payment)
        self.assertEqual(PostingRecord.objects.count(), before)
