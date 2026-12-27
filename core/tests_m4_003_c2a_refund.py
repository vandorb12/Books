"""M4-003 C2a tests: actual M3 refund and reversal actions reach the ledger.

Controlling documents: M4_003_TICKET.md (reviewed event mappings) and
M4_EXECUTION_PLAN.md C2a ("Integrate actual operational actions, not just
standalone adapter fixtures"; "An actual credit refund uses its real funding
account; an intention posts nothing"; "Ledger failure rolls back the operational
action"; "prevent application/refund races from consuming the same funds twice");
M0_ACCOUNTING_CONTRACT.md rows 33-36 (receipt -> credit -> refund, business and
personal sources); M3_M4_HANDOFF.md (a refund returns the funding source being
returned, intentions are distinct from disbursements); M0_POSTING_RULES.md
invariants 1 and 5 (one economic event; corrections are auditable reversals).

These tests drive the REAL guided refund path end to end:
  reviewed receipt -> create_refund_intent (reserves, posts nothing)
  -> confirm_refund (the same service the guided confirm view calls)
  -> the posting boundary; and reverse_refund / reverse_application post the
  audited reversal exactly once and restore the source pool.
No adapter is called by hand: if the guided action does not reach posting, these
tests fail.
"""
from datetime import date
from unittest import mock

import threading

from django.db import connections
from django.db.utils import OperationalError
from django.test import TestCase, TransactionTestCase

from core import funds
from core import ledger
from core import ledger_mapping as lm
from core import payments
from core import receipt_review as rr
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    APPLICATION_APPLIED,
    APPLICATION_REVERSED,
    CLIENT_PAYMENT_RECEIVED,
    Client,
    ClientPayment,
    CorrectionCredit,
    FUNDING_KIND_CREDIT,
    FinancialAccount,
    INVOICE_STATUS_FINALIZED,
    Invoice,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_PERSONAL,
    PaymentApplication,
    POSTING_STATUS_POSTED,
    PostingRecord,
    REFUND_DISBURSED,
    REFUND_INTENT_PROPOSED,
    REFUND_REVERSED,
    Refund,
    RefundIntent,
)

MARCH = date(2026, 3, 1)
REVENUE = "4000"
CREDITS = "2100"
OWNER_CONTRIB = "3100"
JOURNAL_ENTRY_REVERSAL = "reversal"


def _fa(name, ownership=OWNERSHIP_BUSINESS):
    return FinancialAccount.objects.create(
        name=name, account_type=ACCOUNT_TYPE_CHECKING, ownership=ownership
    )


class ReviewedFundsFixture:
    """Shared fixture: an owner-reviewed receipt, the guided refund/application
    helpers, and ledger line readers. Mixed into both the posting tests and the
    shared-credit-pool tests so the same accepted review shape drives both paths.

    The fixture receipt is deliberately $120 = $100 reviewed service + $20
    reviewed credit, with the $100 service left operationally unapplied: the
    receipt's *total* headroom ($120) is therefore larger than the credit
    component ($20), so a test that wrongly used total headroom as the budget
    would pass while the component limit was being ignored.
    """

    def setUp(self):
        super().setUp()
        self.client = Client.objects.create(name="Acme")
        self.biz_bank = _fa("Business Checking")
        self.personal = _fa("Personal Checking", OWNERSHIP_PERSONAL)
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

    def _credit_receipt(self, request_id="req-120"):
        return self._reviewed_receipt(
            12000, self._comps(service=10000, credit=2000), request_id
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

    def _credit_net(self):
        return self._total(CREDITS, "credit") - self._total(CREDITS, "debit")

    def _revenue_net(self):
        """Recognized revenue net of any reversal debit."""
        return self._total(REVENUE, "credit") - self._total(REVENUE, "debit")

    def _posted_record(self, event_key):
        """The chain's first revision for an event that carries journal movement:
        the original posting a reversal links back to."""
        return (
            PostingRecord.objects.filter(event_key=event_key, entry__isnull=False)
            .order_by("revision")
            .first()
        )

    def _refund_record(self, refund):
        return self._posted_record(f"evt-refund-{refund.pk}")

    def _propose(self, payment, amount_cents, *, source_account=None, request_id="ri-1", **kw):
        return funds.create_refund_intent(
            payment.client,
            payment,
            amount_cents,
            request_id=request_id,
            intended_source_account=source_account,
            **kw,
        )

    def _confirm(self, intent, source_account, request_id="rc-1"):
        return funds.confirm_refund(
            intent, source_account, date(2026, 3, 5), request_id=request_id
        )

    def _apply_credit(self, payment, amount_cents, request_id):
        """Apply money to a new invoice drawing this receipt's reviewed credit."""
        invoice = Invoice.objects.create(
            client=self.client,
            status=INVOICE_STATUS_FINALIZED,
            frozen_total_cents=amount_cents,
        )
        return payments.apply_payment(
            payment,
            [{
                "invoice": invoice,
                "amount_cents": amount_cents,
                "effective_date": date(2026, 3, 2),
                "source_receipt_credit": True,
                "service_cents": amount_cents,
            }],
            actor="owner",
            request_id=request_id,
        )[0]

    def _claim_state(self, payment):
        """The operational credit claims currently held on this receipt."""
        payment.refresh_from_db()
        return {
            "applied": PaymentApplication.objects.filter(
                payment=payment, status=APPLICATION_APPLIED, funding_kind=FUNDING_KIND_CREDIT
            ).count(),
            "proposed": RefundIntent.objects.filter(
                payment=payment, status=REFUND_INTENT_PROPOSED, source_receipt_credit=True
            ).count(),
            "disbursed": Refund.objects.filter(
                payment=payment, status=REFUND_DISBURSED, intent__source_receipt_credit=True
            ).count(),
            "consumed": int(payment.consumed_cents),
            "reserved": int(payment.reserved_cents),
        }


class ReviewedRefundPostingTests(ReviewedFundsFixture, TestCase):
    """A $120 receipt reviewed as $100 service + $20 credit, then the $20 credit
    refunded: Dr Client Credits / Cr the real funding account (row 34/36), the
    intention posting nothing, and the reversal restoring the credit once."""

    # --- C2a: an actual credit refund reaches posting (row 34) ---------------

    def test_refund_intent_reserves_funds_but_posts_nothing(self):
        payment, _ = self._credit_receipt("req-intent")
        intent = self._propose(
            payment, 2000, source_receipt_credit=True, request_id="ri-intent"
        )
        self.assertEqual(intent.status, REFUND_INTENT_PROPOSED)
        payment.refresh_from_db()
        self.assertEqual(payment.reserved_cents, 2000)
        self.assertEqual(Refund.objects.filter(payment=payment).count(), 0)
        # An intention is not an economic event: only the receipt is posted.
        self.assertEqual(PostingRecord.objects.count(), 1)

    def test_confirm_credit_refund_posts_dr_credits_cr_business_cash(self):
        payment, _ = self._credit_receipt("req-refund")
        intent = self._propose(
            payment, 2000, source_account=self.biz_bank,
            source_receipt_credit=True, request_id="ri-refund",
        )
        refund = self._confirm(intent, self.biz_bank, "rc-refund")
        self.assertEqual(refund.status, REFUND_DISBURSED)

        record = self._refund_record(refund)
        self.assertIsNotNone(
            record,
            "the real confirm_refund action must reach the posting boundary for a "
            "reviewed client-credit refund",
        )
        self.assertEqual(record.status, POSTING_STATUS_POSTED)
        self._expect(record.entry_id, [
            (CREDITS, "debit", 2000),
            (self.bank_code, "credit", 2000),
        ])
        # The credit liability is fully discharged; no new expense or revenue cut.
        self.assertEqual(self._credit_net(), 0)
        self.assertEqual(self._total(REVENUE, "credit"), 10000)
        # Cash in once ($120), cash out once ($20).
        self.assertEqual(self._total(self.bank_code, "debit"), 12000)
        self.assertEqual(self._total(self.bank_code, "credit"), 2000)
        # Provenance links the refund and its originating receipt.
        entry_refs = {(r["kind"], r["ref"]) for r in record.entry.source_refs}
        self.assertIn(("m3_refund", str(refund.pk)), entry_refs)
        self.assertIn(("m3_receipt", str(payment.pk)), entry_refs)

    def test_confirm_credit_refund_from_personal_source_credits_owner_contribution(self):
        payment, _ = self._credit_receipt("req-personal")
        intent = self._propose(
            payment, 2000, source_account=self.biz_bank,
            source_receipt_credit=True, request_id="ri-personal",
        )
        refund = self._confirm(intent, self.personal, "rc-personal")
        record = self._refund_record(refund)
        self.assertIsNotNone(record)
        self._expect(record.entry_id, [
            (CREDITS, "debit", 2000),
            (OWNER_CONTRIB, "credit", 2000),
        ])
        # A personal refund never credits a business cash asset.
        self.assertFalse(
            JournalLine.objects.filter(
                entry_id=record.entry_id, account__code=self.bank_code
            ).exists()
        )

    def test_confirm_refund_replay_posts_exactly_once(self):
        payment, _ = self._credit_receipt("req-replay")
        intent = self._propose(
            payment, 2000, source_account=self.biz_bank,
            source_receipt_credit=True, request_id="ri-replay",
        )
        first = self._confirm(intent, self.biz_bank, "rc-replay")
        second = self._confirm(intent, self.biz_bank, "rc-replay")
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(Refund.objects.filter(payment=payment).count(), 1)
        self.assertEqual(
            PostingRecord.objects.filter(event_key=f"evt-refund-{first.pk}").count(), 1
        )
        self.assertEqual(self._total(CREDITS, "debit"), 2000)

    # --- C2a: reversing a refund posts the reversal once, restores the pool ---

    def test_reverse_refund_posts_mirrored_reversal_and_restores_credit(self):
        payment, _ = self._credit_receipt("req-rev")
        intent = self._propose(
            payment, 2000, source_account=self.biz_bank,
            source_receipt_credit=True, request_id="ri-rev",
        )
        refund = self._confirm(intent, self.biz_bank, "rc-rev")
        self.assertEqual(self._credit_net(), 0)

        reversed_refund = funds.reverse_refund(refund, "refund was a mistake", actor="owner")
        self.assertEqual(reversed_refund.status, REFUND_REVERSED)

        refund_entry = self._refund_record(refund).entry_id
        reversal = JournalEntry.objects.filter(
            reverses_id=refund_entry, entry_type=JOURNAL_ENTRY_REVERSAL
        ).first()
        self.assertIsNotNone(
            reversal,
            "reversing a posted refund must post an audited linked reversal, "
            "not merely release the operational funds",
        )
        self._expect(reversal.pk, [
            (CREDITS, "credit", 2000),
            (self.bank_code, "debit", 2000),
        ])
        # The credit pool is available again exactly once.
        self.assertEqual(self._credit_net(), 2000)

        # A second reversal is idempotent: no second reversal entry.
        funds.reverse_refund(reversed_refund, "repeat", actor="owner")
        self.assertEqual(
            JournalEntry.objects.filter(
                reverses_id=refund_entry, entry_type=JOURNAL_ENTRY_REVERSAL
            ).count(),
            1,
        )

    # --- C2a: reversing an application restores the credit pool --------------

    def test_reverse_application_posts_reversal_and_restores_credit(self):
        payment, _ = self._credit_receipt("req-apprev")
        application = self._apply_credit(payment, 2000, "apply-apprev")
        self.assertEqual(self._credit_net(), 0)
        self.assertEqual(self._revenue_net(), 12000)

        reversed_app = payments.reverse_application(application, "wrong invoice", actor="owner")
        self.assertEqual(reversed_app.status, APPLICATION_REVERSED)

        app_entry = self._posted_record(f"evt-application-{application.pk}").entry_id
        reversal = JournalEntry.objects.filter(
            reverses_id=app_entry, entry_type=JOURNAL_ENTRY_REVERSAL
        ).first()
        self.assertIsNotNone(
            reversal,
            "reversing a posted credit application must post an audited linked reversal",
        )
        self._expect(reversal.pk, [
            (CREDITS, "credit", 2000),
            (REVENUE, "debit", 2000),
        ])
        # Credit restored, income back to the single $100 recognition.
        self.assertEqual(self._credit_net(), 2000)
        self.assertEqual(self._revenue_net(), 10000)

        payments.reverse_application(reversed_app, "repeat", actor="owner")
        self.assertEqual(
            JournalEntry.objects.filter(
                reverses_id=app_entry, entry_type=JOURNAL_ENTRY_REVERSAL
            ).count(),
            1,
        )

    def test_reverse_advance_application_posts_no_second_movement(self):
        payment, _ = self._reviewed_receipt(
            10000, self._comps(advance=10000), "req-advrev"
        )
        application = payments.apply_payment(
            payment,
            [{
                "invoice": Invoice.objects.create(
                    client=self.client,
                    status=INVOICE_STATUS_FINALIZED,
                    frozen_total_cents=10000,
                ),
                "amount_cents": 10000,
                "effective_date": date(2026, 3, 2),
                "source_receipt_advance": True,
            }],
            actor="owner",
            request_id="apply-advrev",
        )[0]
        before_entries = JournalEntry.objects.count()

        payments.reverse_application(application, "wrong invoice", actor="owner")

        # An applied advance posted no journal movement, so reversing it posts none
        # either; revenue stays the single $100 recognition.
        self.assertEqual(JournalEntry.objects.count(), before_entries)
        self.assertEqual(self._total(REVENUE, "credit"), 10000)

    # --- C2a: application and refund cannot consume the same credit twice -----

    def test_reserved_credit_refund_blocks_an_application_of_the_same_credit(self):
        payment, _ = self._credit_receipt("req-race-a")
        self._propose(
            payment, 2000, source_account=self.biz_bank,
            source_receipt_credit=True, request_id="ri-race-a",
        )
        # The reviewed $20 credit is now reserved for the refund; an application
        # drawing the same pool must be refused.
        with self.assertRaises(payments.PaymentServiceError):
            self._apply_credit(payment, 2000, "apply-race-a")
        self.assertEqual(PaymentApplication.objects.filter(payment=payment).count(), 0)
        self.assertEqual(self._credit_net(), 2000)

    def test_applied_credit_blocks_a_refund_of_the_same_credit(self):
        payment, _ = self._credit_receipt("req-race-b")
        self._apply_credit(payment, 2000, "apply-race-b")
        with self.assertRaises(funds.FundsServiceError):
            self._propose(
                payment, 2000, source_account=self.biz_bank,
                source_receipt_credit=True, request_id="ri-race-b",
            )
        self.assertEqual(RefundIntent.objects.filter(payment=payment).count(), 0)

    # --- C2a: a posting failure rolls back the whole operational action -------

    def test_confirm_refund_posting_failure_rolls_back_the_transition(self):
        payment, _ = self._credit_receipt("req-fail-r")
        intent = self._propose(
            payment, 2000, source_account=self.biz_bank,
            source_receipt_credit=True, request_id="ri-fail-r",
        )
        with mock.patch.object(
            funds.lm, "post_credit_refund", side_effect=lm.MappingError("boom")
        ):
            with self.assertRaises(lm.MappingError):
                self._confirm(intent, self.biz_bank, "rc-fail-r")
        # Nothing half-committed: no refund row, the intent is still proposed, and
        # the reservation is intact (the whole transaction rolled back).
        self.assertEqual(Refund.objects.filter(payment=payment).count(), 0)
        intent.refresh_from_db()
        self.assertEqual(intent.status, REFUND_INTENT_PROPOSED)
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 0)
        self.assertEqual(payment.reserved_cents, 2000)
        self.assertEqual(self._credit_net(), 2000)

    def test_apply_payment_posting_failure_rolls_back_the_batch(self):
        payment, _ = self._credit_receipt("req-fail-a")
        with mock.patch.object(
            payments.lm, "post_credit_application", side_effect=lm.MappingError("boom")
        ):
            with self.assertRaises(lm.MappingError):
                self._apply_credit(payment, 2000, "apply-fail-a")
        # No half-applied, half-posted state survives.
        self.assertEqual(PaymentApplication.objects.filter(payment=payment).count(), 0)
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 0)
        self.assertEqual(self._credit_net(), 2000)


class SharedCreditPoolTests(ReviewedFundsFixture, TestCase):
    """M4_003_TICKET C2a source budget: the receipt's owner-reviewed client-credit
    component is one shared pool. Applications and refunds draw from it, a proposed
    intent counts while it is active, each claim counts once, and a release
    (cancel or reversal) restores exactly that pool once — never more.

    The fixture keeps the $100 reviewed service component unapplied throughout, so
    the receipt's total headroom ($120) can never stand in for the credit
    component's own limit ($20)."""

    def test_credit_component_limit_is_not_masked_by_total_headroom(self):
        payment, _ = self._credit_receipt("req-mask")
        self._apply_credit(payment, 2000, "apply-mask-1")

        # $100 of the receipt is still unapplied: total headroom looks ample.
        payment.refresh_from_db()
        self.assertEqual(payments.available_funds_cents(payment), 10000)

        # Yet the reviewed credit component is exhausted, so a second credit draw
        # is refused even though the receipt as a whole could fund it.
        with self.assertRaises(payments.PaymentServiceError):
            self._apply_credit(payment, 2000, "apply-mask-2")
        with self.assertRaises(funds.FundsServiceError):
            self._propose(
                payment, 2000, source_account=self.biz_bank,
                source_receipt_credit=True, request_id="ri-mask",
            )
        state = self._claim_state(payment)
        self.assertEqual(state["applied"], 1)
        self.assertEqual(state["consumed"], 2000)
        self.assertEqual(state["reserved"], 0)

    def test_confirmed_refund_counts_once_not_twice_in_the_shared_pool(self):
        # A wider credit component so a double-count would change the outcome:
        # $120 reviewed as $80 service + $40 credit.
        payment, _ = self._reviewed_receipt(
            12000, self._comps(service=8000, credit=4000), "req-count"
        )
        intent = self._propose(
            payment, 2000, source_account=self.biz_bank,
            source_receipt_credit=True, request_id="ri-count",
        )
        self._confirm(intent, self.biz_bank, "rc-count")

        # The confirmed refund is one claim (the intent it came from is no longer
        # active), leaving $20 of the reviewed credit still drawable.
        self._apply_credit(payment, 2000, "apply-count")
        self.assertEqual(self._credit_net(), 0)
        self.assertEqual(self._claim_state(payment)["consumed"], 4000)

        # The pool is now fully committed even though $80 of the receipt is
        # unapplied: neither an application nor a refund may draw more credit.
        with self.assertRaises(payments.PaymentServiceError):
            self._apply_credit(payment, 2000, "apply-count-2")
        with self.assertRaises(funds.FundsServiceError):
            self._propose(
                payment, 2000, source_account=self.biz_bank,
                source_receipt_credit=True, request_id="ri-count-2",
            )

    def test_cancelled_intent_releases_the_credit_pool_exactly_once(self):
        payment, _ = self._credit_receipt("req-cancel")
        intent = self._propose(
            payment, 2000, source_account=self.biz_bank,
            source_receipt_credit=True, request_id="ri-cancel",
        )
        with self.assertRaises(payments.PaymentServiceError):
            self._apply_credit(payment, 2000, "apply-cancel-blocked")

        funds.cancel_refund_intent(intent, "client will pay separately", actor="owner")
        # A repeat cancellation releases nothing a second time.
        funds.cancel_refund_intent(intent, "repeat", actor="owner")

        # The credit is drawable again — once.
        self._apply_credit(payment, 2000, "apply-cancel-ok")
        with self.assertRaises(payments.PaymentServiceError):
            self._apply_credit(payment, 2000, "apply-cancel-second")
        state = self._claim_state(payment)
        self.assertEqual((state["applied"], state["proposed"]), (1, 0))
        self.assertEqual((state["consumed"], state["reserved"]), (2000, 0))
        self.assertEqual(self._credit_net(), 0)

    def test_reversed_refund_restores_the_credit_pool_exactly_once(self):
        payment, _ = self._credit_receipt("req-restore")
        intent = self._propose(
            payment, 2000, source_account=self.biz_bank,
            source_receipt_credit=True, request_id="ri-restore",
        )
        refund = self._confirm(intent, self.biz_bank, "rc-restore")
        with self.assertRaises(payments.PaymentServiceError):
            self._apply_credit(payment, 2000, "apply-restore-blocked")

        funds.reverse_refund(refund, "refunded the wrong client", actor="owner")
        # A repeat reversal restores nothing a second time.
        funds.reverse_refund(refund, "repeat", actor="owner")

        self._apply_credit(payment, 2000, "apply-restore-ok")
        with self.assertRaises(payments.PaymentServiceError):
            self._apply_credit(payment, 2000, "apply-restore-second")
        state = self._claim_state(payment)
        self.assertEqual((state["consumed"], state["reserved"]), (2000, 0))
        # Receipt credit $20, refund Dr $20, reversal Cr $20, application Dr $20.
        self.assertEqual(self._credit_net(), 0)

    def test_refund_of_a_reviewed_credit_still_respects_the_receipt_total(self):
        # The shared pool must never exceed what the receipt actually holds.
        payment, _ = self._reviewed_receipt(
            12000, self._comps(service=8000, credit=4000), "req-total"
        )
        self._apply_credit(payment, 4000, "apply-total-1")
        with self.assertRaises(funds.FundsServiceError):
            self._propose(
                payment, 2000, source_account=self.biz_bank,
                source_receipt_credit=True, request_id="ri-total",
            )
        with self.assertRaises(funds.FundsServiceError):
            self._propose(
                payment, 10000, source_account=self.biz_bank,
                source_receipt_credit=True, request_id="ri-total-big",
            )


class CorrectionCreditPostingGateTests(ReviewedFundsFixture, TestCase):
    """M4 boundary check found during the C2a self-review.

    core.funded_corrections states "no ledger posting" as its boundary, and the
    funded-correction → ledger package is C2b, not C2a. A CorrectionCredit row is
    therefore an operational credit with no reviewed ledger credit behind it. If a
    correction-credit application posted Dr Client Credits / Cr income, the ledger
    would debit a credit it never recognized and recognize income it never saw —
    a false Posted record (non-negotiable rule 5/6). Until C2b posts the funded
    correction, the application stays an operational row and posts nothing."""

    def _correction_draw(self, payment, cents, request_id):
        credit = CorrectionCredit.objects.create(
            payment=payment, amount_cents=cents, remaining_cents=cents
        )
        invoice = Invoice.objects.create(
            client=self.client,
            status=INVOICE_STATUS_FINALIZED,
            frozen_total_cents=cents,
        )
        application = payments.apply_payment(
            payment,
            [{
                "invoice": invoice,
                "amount_cents": cents,
                "effective_date": date(2026, 3, 2),
                "source_credit": credit,
                "service_cents": cents,
                "reimbursement_cents": 0,
            }],
            actor="owner",
            request_id=request_id,
        )[0]
        return credit, application

    def test_correction_credit_draw_consumes_operationally_but_posts_nothing(self):
        payment, _ = self._credit_receipt("req-corr-gate")
        credit, application = self._correction_draw(payment, 3000, "apply-corr-gate")

        # The operational facts are real and exact.
        self.assertEqual(application.funding_kind, FUNDING_KIND_CREDIT)
        self.assertEqual(application.correction_credit_id, credit.pk)
        credit.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(credit.remaining_cents, 0)
        self.assertEqual(payment.consumed_cents, 3000)

        # ...and nothing was invented in the ledger: no posting record at all,
        # Client Credits keeps the $20 the accepted review recognized, and revenue
        # stays at the reviewed $100 service component (the $20 credit is not
        # income until it is applied, so it must not appear here either).
        self.assertIsNone(
            PostingRecord.objects.filter(
                event_key=lm.derived_application_event_key(application.pk)
            ).first()
        )
        self.assertEqual(PostingRecord.objects.count(), 1)  # the receipt post only
        self.assertEqual(self._credit_net(), 2000)
        self.assertEqual(self._revenue_net(), 10000)

    def test_adapter_alone_refuses_a_correction_origin_credit(self):
        # The gate is in the adapter, not just in payments.post_application, so a
        # direct adapter call with a correction-funded application is refused too.
        payment, _ = self._credit_receipt("req-corr-adapter")
        _credit, application = self._correction_draw(payment, 3000, "apply-corr-adapter")
        with self.assertRaises(lm.MappingBlocked) as ctx:
            lm.post_credit_application(
                event_key=lm.derived_application_event_key(application.pk),
                application=application,
                service_cents=3000,
                actor="owner",
                reason="correction credit draw",
            )
        self.assertIn("C2b", str(ctx.exception))
        self.assertEqual(self._credit_net(), 2000)

    def test_reviewed_pool_draw_still_posts_after_the_gate(self):
        # The gate must not swallow the accepted case: the receipt's own reviewed
        # credit still posts Dr Client Credits / Cr reviewed income (row 34 inverse).
        payment, _ = self._credit_receipt("req-corr-ok")
        application = self._apply_credit(payment, 2000, "apply-corr-ok")
        record = self._posted_record(f"evt-application-{application.pk}")
        self.assertIsNotNone(record)
        self._expect(record.entry_id, [(CREDITS, "debit", 2000), (REVENUE, "credit", 2000)])
        self.assertEqual(self._credit_net(), 0)
        self.assertEqual(self._revenue_net(), 12000)


class ApplicationRefundRaceTests(ReviewedFundsFixture, TransactionTestCase):
    """C2a: two real simultaneous SQLite connections — an application and a refund
    intent — claim the same $20 reviewed credit component. Exactly one claim may
    land; the losing writer gets a plain domain error, never a raw database lock,
    and resolving the winner restores the pool exactly once.

    TransactionTestCase is used (not TestCase) so each writer's commit is visible
    to the other's separate connection. The $100 service component stays
    unapplied, so the race is decided by the credit component limit, not by
    receipt-wide availability, which both claims would fit.

    Like the other M4 race classes, these tests commit posted journal rows, so the
    normal TransactionTestCase teardown ``flush`` would collide with the posted-
    record immutability triggers. The teardown drops the ledger guards, flushes,
    and re-arms **exactly** the trigger definitions the migrations installed, read
    back from ``sqlite_master`` rather than copied here, and asserts they were
    present before the drop and identical after the restore. This is test-only
    cleanup of the test database; the production boundary stays armed for every
    other test class in the run."""

    GUARDED_TABLES = (
        "ledger_journal_entry",
        "ledger_journal_line",
        "ledger_posting_record",
        "ledger_receipt_component_review",
    )
    # The guards the current migrations arm (0033, 0034, 0038, 0039). A missing
    # guard is a failure: the teardown must restore the real boundary, not a
    # weaker one.
    EXPECTED_GUARD_TRIGGERS = (
        "ledger_journal_entry_no_update",
        "ledger_journal_entry_no_delete",
        "ledger_journal_line_no_update",
        "ledger_journal_line_no_delete",
        "ledger_journal_line_no_insert_after_seal",
        "ledger_posting_record_no_identity_update",
        "ledger_posting_record_no_delete",
        "ledger_receipt_component_review_no_update",
        "ledger_receipt_component_review_no_delete",
    )

    def _guard_rows(self, cursor):
        placeholders = ", ".join(["%s"] * len(self.GUARDED_TABLES))
        cursor.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' "
            f"AND tbl_name IN ({placeholders}) ORDER BY name",
            list(self.GUARDED_TABLES),
        )
        return cursor.fetchall()

    def _fixture_teardown(self):
        cursor = connections["default"].cursor()
        guards = self._guard_rows(cursor)
        names = {name for name, _sql in guards}
        self.assertTrue(guards, "no posted-record guards exist to restore")
        self.assertEqual(
            set(self.EXPECTED_GUARD_TRIGGERS) - names, set(),
            "the ledger immutability guards are missing from the test database",
        )
        for name, _sql in guards:
            cursor.execute(f"DROP TRIGGER IF EXISTS {name};")
        try:
            super()._fixture_teardown()
        finally:
            cursor = connections["default"].cursor()
            for _name, sql in guards:
                cursor.execute(sql)
            restored = self._guard_rows(cursor)
            self.assertEqual(
                {(name, sql) for name, sql in restored},
                {(name, sql) for name, sql in guards},
                "the posted-record guards were not re-armed exactly as the migrations armed them",
            )

    def setUp(self):
        # Test-only setup: ask the *test* database for WAL so a second writer
        # reports the real locking behaviour instead of an in-memory artifact.
        # Nothing here changes settings, apps.py, or the real database.
        super().setUp()
        cursor = connections["default"].cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        self.test_journal_mode = cursor.fetchone()[0]

    def test_wal_is_the_real_test_database_mode(self):
        # The race assertions below are only meaningful against a real on-disk
        # database in WAL mode, not an in-memory artifact.
        self.assertEqual(self.test_journal_mode.lower(), "wal")

    def test_concurrent_application_and_refund_claim_the_credit_once(self):
        payment, _ = self._credit_receipt("req-wal-race")
        invoice = Invoice.objects.create(
            client=self.client,
            status=INVOICE_STATUS_FINALIZED,
            frozen_total_cents=2000,
        )

        barrier = threading.Barrier(2)
        outcomes: list[tuple[str, object]] = []
        lock = threading.Lock()

        def writer(label: str) -> None:
            try:
                # Fresh reads on this thread's own connection, then start together.
                fresh_payment = ClientPayment.objects.get(pk=payment.pk)
                fresh_invoice = Invoice.objects.get(pk=invoice.pk)
                barrier.wait(timeout=10)
                try:
                    if label == "apply":
                        payments.apply_payment(
                            fresh_payment,
                            [{
                                "invoice": fresh_invoice,
                                "amount_cents": 2000,
                                "effective_date": date(2026, 3, 2),
                                "source_receipt_credit": True,
                                "service_cents": 2000,
                            }],
                            actor="owner",
                            request_id="apply-wal-race",
                        )
                    else:
                        funds.create_refund_intent(
                            Client.objects.get(pk=fresh_payment.client_id),
                            fresh_payment,
                            2000,
                            request_id="ri-wal-race",
                            intended_source_account=FinancialAccount.objects.get(
                                pk=self.biz_bank.pk
                            ),
                            source_receipt_credit=True,
                        )
                    result = ("ok", None)
                except Exception as exc:  # noqa: BLE001 - classified below
                    result = ("err", exc)
            finally:
                connections.close_all()
            with lock:
                outcomes.append((label, result))

        threads = [
            threading.Thread(target=writer, args=(label,))
            for label in ("apply", "refund")
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(len(outcomes), 2)
        kinds = [status for _label, (status, _exc) in outcomes]
        exceptions = [exc for _label, (_status, exc) in outcomes if exc is not None]

        for exc in exceptions:
            self.assertNotIsInstance(
                exc, OperationalError, "a raw database lock must not reach the caller"
            )
        self.assertEqual(
            kinds.count("ok"), 1, f"exactly one credit claim may land, got {kinds}"
        )
        self.assertTrue(
            all(
                isinstance(exc, (payments.PaymentServiceError, funds.FundsServiceError))
                for exc in exceptions
            ),
            "the losing writer must get a reviewed domain error, not a database error",
        )

        # One credit claim, never two: the reviewed $20 is either applied or
        # reserved, and the receipt has committed exactly $20 either way.
        state = self._claim_state(ClientPayment.objects.get(pk=payment.pk))
        self.assertEqual(state["applied"] + state["proposed"], 1)
        self.assertEqual(state["disbursed"], 0)
        self.assertEqual(state["consumed"] + state["reserved"], 2000)
        # The credit liability is only reduced by an application that actually won.
        self.assertEqual(self._credit_net(), 2000 if state["applied"] == 0 else 0)

        # Resolving the single winner releases the pool exactly once, so the
        # credit becomes claimable again — and only once.
        intent = RefundIntent.objects.filter(
            payment_id=payment.pk, status=REFUND_INTENT_PROPOSED
        ).first()
        application = PaymentApplication.objects.filter(
            payment_id=payment.pk, status=APPLICATION_APPLIED
        ).first()
        if intent is not None:
            funds.cancel_refund_intent(intent, "not needed after all", actor="owner")
            funds.cancel_refund_intent(intent, "repeat", actor="owner")
        else:
            payments.reverse_application(application, "wrong invoice", actor="owner")
            payments.reverse_application(application, "repeat", actor="owner")

        state = self._claim_state(ClientPayment.objects.get(pk=payment.pk))
        self.assertEqual((state["consumed"], state["reserved"]), (0, 0))

        self._apply_credit(ClientPayment.objects.get(pk=payment.pk), 2000, "apply-after-race")
        with self.assertRaises(payments.PaymentServiceError):
            self._apply_credit(
                ClientPayment.objects.get(pk=payment.pk), 2000, "apply-after-race-2"
            )
        state = self._claim_state(ClientPayment.objects.get(pk=payment.pk))
        self.assertEqual((state["applied"], state["consumed"]), (1, 2000))

    def test_two_concurrent_applications_cannot_both_draw_the_same_credit(self):
        """C2a self-review: the reviewed component limit must hold between two
        applications too, not only between an application and a refund.

        Both draws fit the receipt's total headroom ($120 receipt, two $20 draws),
        and they land on different invoices so no per-invoice cap decides the
        outcome. Only the $20 reviewed credit component can. A per-pool limit that
        is merely read before a receipt-wide reservation would let both writers see
        an empty pool and both land.
        """
        payment, _ = self._credit_receipt("req-pool-race")
        invoices = [
            Invoice.objects.create(
                client=self.client,
                status=INVOICE_STATUS_FINALIZED,
                frozen_total_cents=2000,
            )
            for _ in range(2)
        ]

        barrier = threading.Barrier(2)
        outcomes: list[tuple[str, tuple[str, object]]] = []
        lock = threading.Lock()

        def writer(index: int) -> None:
            result: tuple[str, object]
            try:
                fresh_payment = ClientPayment.objects.get(pk=payment.pk)
                fresh_invoice = Invoice.objects.get(pk=invoices[index].pk)
                barrier.wait(timeout=10)
                try:
                    payments.apply_payment(
                        fresh_payment,
                        [{
                            "invoice": fresh_invoice,
                            "amount_cents": 2000,
                            "effective_date": date(2026, 3, 2),
                            "source_receipt_credit": True,
                            "service_cents": 2000,
                        }],
                        actor="owner",
                        request_id=f"apply-pool-race-{index}",
                    )
                    result = ("ok", None)
                except Exception as exc:  # noqa: BLE001 - classified below
                    result = ("err", exc)
            finally:
                connections.close_all()
            with lock:
                outcomes.append((f"apply-{index}", result))

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(len(outcomes), 2)
        kinds = [status for _label, (status, _exc) in outcomes]
        exceptions = [exc for _label, (_status, exc) in outcomes if exc is not None]
        for exc in exceptions:
            self.assertNotIsInstance(
                exc, OperationalError, "a raw database lock must not reach the caller"
            )
        self.assertEqual(
            kinds.count("ok"), 1, f"the reviewed $20 credit may be drawn once, got {kinds}"
        )
        self.assertTrue(
            all(isinstance(exc, payments.PaymentServiceError) for exc in exceptions),
            "the losing application must get a reviewed domain error, not a database error",
        )

        state = self._claim_state(ClientPayment.objects.get(pk=payment.pk))
        self.assertEqual(state["applied"], 1)
        self.assertEqual((state["consumed"], state["reserved"]), (2000, 0))
        # The credit liability moves exactly once, and the receipt's own reviewed
        # credit is not over-drawn.
        self.assertEqual(self._credit_net(), 0)
        self.assertEqual(
            sum(
                int(a.amount_cents)
                for a in PaymentApplication.objects.filter(
                    payment_id=payment.pk,
                    status=APPLICATION_APPLIED,
                    funding_kind=FUNDING_KIND_CREDIT,
                )
            ),
            2000,
        )
