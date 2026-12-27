"""M4-003 C2a tests: the reviewed funding provenance is reachable from the real
guided screens, not only from the service API.

Controlling documents: M4_003_TICKET.md (reviewed event mappings), M4_EXECUTION_PLAN.md
C2a ("Integrate actual operational actions, not just standalone adapter fixtures";
"prevent application/refund races from consuming the same funds twice"), and
M0_ACCOUNTING_CONTRACT.md rows 32-36.

The C2a service boundary added two provenance facts the guided screens could not
express before: an application drawing from the receipt's own owner-reviewed
client-credit or service-advance pool, and a refund returning that reviewed
credit. Without input on the real forms those reviewed APIs would be unreachable
from the app, so these tests drive the actual routes:

  payment_apply   -> PaymentApplyForm source choice + exact reviewed components
  refund_create   -> RefundIntentForm source choice (reviewed client credit)
  refund_confirm  -> the existing confirm route, now posting once
  funds_list / payment_apply GET -> the reviewed pool is shown as a real limit

Each test asserts the operational result *and* the ledger result, and the pool
guard is asserted at the form boundary with the same number the service enforces.
"""

from datetime import date
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from core import ledger
from core import ledger_corrections as corrections
from core import ledger_mapping as lm
from core import payments
from core import receipt_review as rr
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    APPLICATION_APPLIED,
    CLIENT_PAYMENT_RECEIVED,
    Client,
    ClientPayment,
    CorrectionCredit,
    FUNDING_KIND_ADVANCE,
    FUNDING_KIND_CREDIT,
    FinancialAccount,
    INVOICE_STATUS_FINALIZED,
    Invoice,
    JOURNAL_ENTRY_REVERSAL,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    PostingRecord,
    REFUND_DISBURSED,
    REFUND_INTENT_CANCELLED,
    Refund,
    RefundIntent,
)

MARCH = date(2026, 3, 1)
CREDITS = "2100"
REVENUE = "4000"


def _fa(name, ownership=OWNERSHIP_BUSINESS):
    return FinancialAccount.objects.create(
        name=name, account_type=ACCOUNT_TYPE_CHECKING, ownership=ownership
    )


class GuidedReviewedSourceTests(TestCase):
    """The guided apply and refund forms expose the receipt's reviewed pools as
    real funding sources, with the same component limit the service enforces."""

    def setUp(self):
        self.client_obj = Client.objects.create(name="Acme")
        self.biz_bank = _fa("Business Checking")
        ledger.ensure_chart()
        self.bank_code = LedgerAccount.objects.get(source_account=self.biz_bank).code
        User.objects.create_user("owner", "o@example.com", "test-password-12345")
        self.client.login(username="owner", password="test-password-12345")

    # helpers ---------------------------------------------------------------
    def _comps(self, service=0, reimbursement=0, credit=0, advance=0):
        return {
            "service_cents": service,
            "reimbursement_cents": reimbursement,
            "credit_cents": credit,
            "advance_cents": advance,
        }

    def _reviewed_receipt(self, amount_cents, comps, request_id="req-wire"):
        payment = ClientPayment.objects.create(
            client=self.client_obj,
            request_id=request_id,
            amount_cents=amount_cents,
            status=CLIENT_PAYMENT_RECEIVED,
            received_on=MARCH,
            destination_account=self.biz_bank,
            recorded_by="owner",
        )
        plan = rr.prepare_receipt_review(payment, comps)
        rr.confirm_receipt_review(
            payment,
            comps,
            actor="owner",
            reason="reviewed receipt",
            expected_signature=plan.signature,
            reviewed_on=MARCH,
        )
        return payment

    def _invoice(self, cents, number="INV-WIRE"):
        return Invoice.objects.create(
            client=self.client_obj,
            number=number,
            status=INVOICE_STATUS_FINALIZED,
            frozen_total_cents=cents,
            issue_date=MARCH,
            due_date=date(2026, 3, 16),
        )

    def _lines(self, entry_id):
        return sorted(
            (
                LedgerAccount.objects.get(pk=l.account_id).code,
                l.direction,
                l.amount_cents,
            )
            for l in JournalLine.objects.filter(entry_id=entry_id)
        )

    def _posted_entry(self, event_key):
        record = (
            PostingRecord.objects.filter(event_key=event_key, entry__isnull=False)
            .order_by("revision")
            .first()
        )
        return record.entry_id if record else None

    # --- apply: the reviewed client-credit source ---------------------------
    def test_apply_page_offers_the_reviewed_credit_pool_as_a_source(self):
        payment = self._reviewed_receipt(12000, self._comps(service=10000, credit=2000))
        self._invoice(5000)
        resp = self.client.get(reverse("payment_apply", kwargs={"pk": payment.pk}))
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertIn("receipt_credit", content)
        self.assertIn("Reviewed client credit", content)
        # The reviewed credit is shown as its own limit, separate from the total.
        self.assertIn("20.00", content)

    def test_guided_apply_draws_the_reviewed_credit_and_posts_once(self):
        payment = self._reviewed_receipt(12000, self._comps(service=10000, credit=2000))
        invoice = self._invoice(2000)
        resp = self.client.post(
            reverse("payment_apply", kwargs={"pk": payment.pk}),
            {
                "effective_date": "2026-03-02",
                f"apply_{invoice.pk}": "20.00",
                f"source_invoice_{invoice.pk}": "receipt_credit",
                f"service_invoice_{invoice.pk}": "20.00",
                f"reimb_invoice_{invoice.pk}": "0.00",
                "request_id": "apply-wire-credit",
            },
        )
        self.assertEqual(resp.status_code, 302)
        application = payments.PaymentApplication.objects.get(payment=payment)
        self.assertEqual(application.status, APPLICATION_APPLIED)
        self.assertEqual(application.funding_kind, FUNDING_KIND_CREDIT)
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 2000)

        entry_id = self._posted_entry(f"evt-application-{application.pk}")
        self.assertIsNotNone(entry_id, "the guided credit application must reach posting")
        self.assertEqual(
            self._lines(entry_id),
            sorted(
                [
                    (CREDITS, "debit", 2000),
                    (REVENUE, "credit", 2000),
                ]
            ),
        )

    def test_guided_apply_refuses_more_than_the_reviewed_credit_component(self):
        # $100 of the receipt is still unapplied, so receipt-wide availability is
        # ample; the reviewed credit component is the real limit.
        payment = self._reviewed_receipt(12000, self._comps(service=10000, credit=2000))
        invoice = self._invoice(5000)
        resp = self.client.post(
            reverse("payment_apply", kwargs={"pk": payment.pk}),
            {
                "effective_date": "2026-03-02",
                f"apply_{invoice.pk}": "30.00",
                f"source_invoice_{invoice.pk}": "receipt_credit",
                f"service_invoice_{invoice.pk}": "30.00",
                f"reimb_invoice_{invoice.pk}": "0.00",
                "request_id": "apply-wire-over",
            },
        )
        self.assertEqual(resp.status_code, 200, "the form must refuse, not redirect")
        self.assertEqual(payments.PaymentApplication.objects.filter(payment=payment).count(), 0)
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 0)
        self.assertEqual(PostingRecord.objects.count(), 1)  # the receipt post only
        # The screen states the component limit the service enforces.
        content = resp.content.decode()
        self.assertIn("Reviewed client credit has only $20.00 left", content)

    def test_guided_apply_requires_exact_reviewed_components_on_a_pool_draw(self):
        # Stating only part of the split is refused rather than inferred.
        payment = self._reviewed_receipt(12000, self._comps(service=10000, credit=2000))
        invoice = self._invoice(2000)
        resp = self.client.post(
            reverse("payment_apply", kwargs={"pk": payment.pk}),
            {
                "effective_date": "2026-03-02",
                f"apply_{invoice.pk}": "20.00",
                f"source_invoice_{invoice.pk}": "receipt_credit",
                f"service_invoice_{invoice.pk}": "15.00",
                "request_id": "apply-wire-partial",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(payments.PaymentApplication.objects.filter(payment=payment).count(), 0)

    def test_guided_apply_draws_the_reviewed_advance_without_second_income(self):
        payment = self._reviewed_receipt(12000, self._comps(service=10000, advance=2000))
        invoice = self._invoice(2000)
        resp = self.client.post(
            reverse("payment_apply", kwargs={"pk": payment.pk}),
            {
                "effective_date": "2026-03-02",
                f"apply_{invoice.pk}": "20.00",
                f"source_invoice_{invoice.pk}": "receipt_advance",
                "request_id": "apply-wire-advance",
            },
        )
        self.assertEqual(resp.status_code, 302)
        application = payments.PaymentApplication.objects.get(payment=payment)
        self.assertEqual(application.funding_kind, FUNDING_KIND_ADVANCE)

        record = PostingRecord.objects.filter(
            event_key=f"evt-application-{application.pk}"
        ).first()
        self.assertIsNotNone(record, "the no-post decision must be recorded, not missing")
        self.assertIsNone(record.entry_id)
        # The receipt's own reviewed income is service $100 + advance $20, both
        # recognized once at the accepted review (M3_M4_HANDOFF provenance table).
        # Applying the advance must not recognize it a second time.
        self.assertEqual(
            sum(
                l.amount_cents
                for l in JournalLine.objects.filter(
                    account__code=REVENUE, direction="credit"
                )
            ),
            12000,
        )

    # --- refund: the reviewed client-credit source --------------------------
    def test_refund_page_offers_the_reviewed_credit_as_a_source(self):
        self._reviewed_receipt(12000, self._comps(service=10000, credit=2000))
        resp = self.client.get(reverse("funds_list"))
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertIn("receipt_credit", content)
        self.assertIn("Reviewed client credit", content)

    def test_guided_refund_proposes_the_reviewed_credit_and_posts_nothing(self):
        payment = self._reviewed_receipt(12000, self._comps(service=10000, credit=2000))
        resp = self.client.post(
            reverse("refund_create", kwargs={"pk": payment.pk}),
            {
                "amount": "20.00",
                "correction_credit": "receipt_credit",
                "request_id": "ri-wire-credit",
                "note": "return the reviewed client credit",
            },
        )
        self.assertEqual(resp.status_code, 302)
        intent = RefundIntent.objects.get(payment=payment)
        self.assertTrue(
            intent.source_receipt_credit,
            "the guided form must record the reviewed-credit provenance explicitly",
        )
        self.assertIsNone(intent.correction_credit_id)
        payment.refresh_from_db()
        self.assertEqual((payment.consumed_cents, payment.reserved_cents), (0, 2000))
        self.assertEqual(PostingRecord.objects.count(), 1)  # the receipt post only

    def test_guided_refund_confirm_posts_the_credit_refund_once(self):
        payment = self._reviewed_receipt(12000, self._comps(service=10000, credit=2000))
        self.client.post(
            reverse("refund_create", kwargs={"pk": payment.pk}),
            {
                "amount": "20.00",
                "correction_credit": "receipt_credit",
                "request_id": "ri-wire-confirm",
            },
        )
        intent = RefundIntent.objects.get(payment=payment)
        resp = self.client.post(
            reverse("refund_confirm", kwargs={"pk": intent.pk}),
            {
                "source_account": self.biz_bank.pk,
                "disbursed_on": "2026-03-05",
                "evidence_reference": "BANK-WIRE-1",
                "request_id": "rc-wire-confirm",
            },
        )
        self.assertEqual(resp.status_code, 302)
        refund = Refund.objects.get(intent=intent)
        self.assertEqual(refund.status, REFUND_DISBURSED)

        entry_id = self._posted_entry(f"evt-refund-{refund.pk}")
        self.assertIsNotNone(entry_id, "the guided refund must reach posting")
        self.assertEqual(
            self._lines(entry_id),
            sorted([(CREDITS, "debit", 2000), (self.bank_code, "credit", 2000)]),
        )
        self.assertEqual(PostingRecord.objects.filter(entry__isnull=False).count(), 2)

        # Confirming the guided refund consumes the reviewed credit pool: the
        # guided apply can no longer draw it.
        invoice = self._invoice(2000)
        blocked = self.client.post(
            reverse("payment_apply", kwargs={"pk": payment.pk}),
            {
                "effective_date": "2026-03-06",
                f"apply_{invoice.pk}": "20.00",
                f"source_invoice_{invoice.pk}": "receipt_credit",
                f"service_invoice_{invoice.pk}": "20.00",
                f"reimb_invoice_{invoice.pk}": "0.00",
                "request_id": "apply-wire-after-refund",
            },
        )
        self.assertEqual(blocked.status_code, 200)
        self.assertEqual(
            payments.PaymentApplication.objects.filter(payment=payment).count(), 0
        )

    def test_guided_refund_reverse_route_reverses_the_credit_refund_once(self):
        payment = self._reviewed_receipt(12000, self._comps(service=10000, credit=2000))
        self.client.post(
            reverse("refund_create", kwargs={"pk": payment.pk}),
            {
                "amount": "20.00",
                "correction_credit": "receipt_credit",
                "request_id": "ri-wire-rev",
            },
        )
        intent = RefundIntent.objects.get(payment=payment)
        self.client.post(
            reverse("refund_confirm", kwargs={"pk": intent.pk}),
            {
                "source_account": self.biz_bank.pk,
                "disbursed_on": "2026-03-05",
                "request_id": "rc-wire-rev",
            },
        )
        refund = Refund.objects.get(intent=intent)
        resp = self.client.post(
            reverse("refund_reverse", kwargs={"pk": refund.pk}),
            {"reason": "refunded the wrong client"},
        )
        self.assertEqual(resp.status_code, 302)
        entry_id = self._posted_entry(f"evt-refund-{refund.pk}")
        reversal = JournalEntry.objects.get(reverses_id=entry_id, entry_type=JOURNAL_ENTRY_REVERSAL)
        self.assertEqual(
            self._lines(reversal.pk),
            sorted([(CREDITS, "credit", 2000), (self.bank_code, "debit", 2000)]),
        )
        # The credit pool is drawable again through the guided apply — once.
        invoice = self._invoice(2000)
        ok = self.client.post(
            reverse("payment_apply", kwargs={"pk": payment.pk}),
            {
                "effective_date": "2026-03-07",
                f"apply_{invoice.pk}": "20.00",
                f"source_invoice_{invoice.pk}": "receipt_credit",
                f"service_invoice_{invoice.pk}": "20.00",
                f"reimb_invoice_{invoice.pk}": "0.00",
                "request_id": "apply-wire-after-rev",
            },
        )
        self.assertEqual(ok.status_code, 302)
        second = self.client.post(
            reverse("payment_apply", kwargs={"pk": payment.pk}),
            {
                "effective_date": "2026-03-07",
                f"apply_{invoice.pk}": "20.00",
                f"source_invoice_{invoice.pk}": "receipt_credit",
                f"service_invoice_{invoice.pk}": "20.00",
                f"reimb_invoice_{invoice.pk}": "0.00",
                "request_id": "apply-wire-after-rev-2",
            },
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(
            payments.PaymentApplication.objects.filter(
                payment=payment, status=APPLICATION_APPLIED
            ).count(),
            1,
        )

    def test_guided_refund_refuses_more_than_the_reviewed_credit_pool(self):
        payment = self._reviewed_receipt(12000, self._comps(service=10000, credit=2000))
        resp = self.client.post(
            reverse("refund_create", kwargs={"pk": payment.pk}),
            {
                "amount": "30.00",
                "correction_credit": "receipt_credit",
                "request_id": "ri-wire-over",
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200, "the refusal must come back with its reason")
        self.assertEqual(RefundIntent.objects.filter(payment=payment).count(), 0)
        payment.refresh_from_db()
        self.assertEqual(payment.reserved_cents, 0)
        self.assertEqual(PostingRecord.objects.count(), 1)  # the receipt post only
        # The screen states the pool's own limit, not a generic amount complaint.
        messages = [str(m) for m in resp.context["messages"]]
        self.assertTrue(
            any("reviewed client credit has only $20.00 left" in m for m in messages),
            messages,
        )

    # --- the shared pool is enforced through the screens --------------------
    def test_pending_guided_refund_blocks_the_same_reviewed_credit_application(self):
        payment = self._reviewed_receipt(12000, self._comps(service=10000, credit=2000))
        self.client.post(
            reverse("refund_create", kwargs={"pk": payment.pk}),
            {
                "amount": "20.00",
                "correction_credit": "receipt_credit",
                "request_id": "ri-wire-share",
            },
        )
        invoice = self._invoice(2000)
        blocked = self.client.post(
            reverse("payment_apply", kwargs={"pk": payment.pk}),
            {
                "effective_date": "2026-03-03",
                f"apply_{invoice.pk}": "20.00",
                f"source_invoice_{invoice.pk}": "receipt_credit",
                f"service_invoice_{invoice.pk}": "20.00",
                f"reimb_invoice_{invoice.pk}": "0.00",
                "request_id": "apply-wire-share",
            },
        )
        self.assertEqual(blocked.status_code, 200)
        self.assertEqual(payments.PaymentApplication.objects.filter(payment=payment).count(), 0)

        # Cancelling the proposal releases the pool, and the apply then succeeds.
        intent = RefundIntent.objects.get(payment=payment)
        self.client.post(reverse("refund_cancel", kwargs={"pk": intent.pk}), {"reason": "not needed"})
        intent.refresh_from_db()
        self.assertEqual(intent.status, REFUND_INTENT_CANCELLED)
        ok = self.client.post(
            reverse("payment_apply", kwargs={"pk": payment.pk}),
            {
                "effective_date": "2026-03-03",
                f"apply_{invoice.pk}": "20.00",
                f"source_invoice_{invoice.pk}": "receipt_credit",
                f"service_invoice_{invoice.pk}": "20.00",
                f"reimb_invoice_{invoice.pk}": "0.00",
                "request_id": "apply-wire-share-2",
            },
        )
        self.assertEqual(ok.status_code, 302)
        self.assertEqual(
            payments.PaymentApplication.objects.filter(
                payment=payment, status=APPLICATION_APPLIED
            ).count(),
            1,
        )

    def test_funds_list_reports_the_reviewed_pool_as_a_separate_limit(self):
        payment = self._reviewed_receipt(12000, self._comps(service=10000, credit=2000))
        self._apply_via_http(payment, 2000, "apply-wire-list")
        resp = self.client.get(reverse("funds_list"))
        content = resp.content.decode()
        self.assertIn("reviewed client credit", content.lower())
        # Applied credit leaves $0 of the reviewed credit pool, while the receipt
        # still shows $100 unapplied: the two numbers stay separate.
        self.assertIn("reviewed client credit $0.00 left of $20.00", content.lower())

    # --- correction credits and posting refusals stay visible, never false Posted
    def _correction_credit(self, payment, cents):
        return CorrectionCredit.objects.create(
            payment=payment, amount_cents=cents, remaining_cents=cents
        )

    def test_correction_credit_application_posts_nothing_until_c2b(self):
        # core.funded_corrections states "no ledger posting" as its boundary, and
        # C2b is the package that will give a funded correction its own posting.
        # Until then a correction-credit draw must not debit Client Credits the
        # ledger never credited, nor recognize income the ledger never saw.
        payment = self._reviewed_receipt(12000, self._comps(service=10000, credit=2000))
        credit = self._correction_credit(payment, 3000)
        invoice = self._invoice(3000)
        resp = self.client.post(
            reverse("payment_apply", kwargs={"pk": payment.pk}),
            {
                "effective_date": "2026-03-02",
                f"apply_{invoice.pk}": "30.00",
                f"source_invoice_{invoice.pk}": str(credit.pk),
                f"service_invoice_{invoice.pk}": "30.00",
                f"reimb_invoice_{invoice.pk}": "0.00",
                "request_id": "apply-wire-correction",
            },
        )
        self.assertEqual(resp.status_code, 302)
        application = payments.PaymentApplication.objects.get(payment=payment)
        self.assertEqual(application.funding_kind, FUNDING_KIND_CREDIT)
        self.assertEqual(application.correction_credit_id, credit.pk)
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 3000)
        credit.refresh_from_db()
        self.assertEqual(credit.remaining_cents, 0)

        # No ledger movement of any kind beyond the receipt's own review posting.
        self.assertIsNone(
            PostingRecord.objects.filter(
                event_key=f"evt-application-{application.pk}"
            ).first(),
            "a correction-credit draw has no reviewed posting yet (C2b gate)",
        )
        self.assertEqual(PostingRecord.objects.count(), 1)  # the receipt post only
        self.assertEqual(
            sum(
                l.amount_cents
                for l in JournalLine.objects.filter(account__code=CREDITS, direction="debit")
            ),
            0,
        )
        self.assertEqual(
            sum(
                l.amount_cents
                for l in JournalLine.objects.filter(account__code=REVENUE, direction="credit")
            ),
            10000,
            "the reviewed $20 credit is not income until applied; a correction draw "
            "must not recognize it either",
        )

    def test_adapter_refuses_a_correction_credit_pool_draw(self):
        # The gate lives in the adapter too, so a direct service call cannot walk
        # around the guided route's protection.
        payment = self._reviewed_receipt(12000, self._comps(service=10000, credit=2000))
        credit = self._correction_credit(payment, 3000)
        application = payments.apply_payment(
            payment,
            [
                {
                    "invoice": self._invoice(3000),
                    "amount_cents": 3000,
                    "effective_date": date(2026, 3, 2),
                    "source_credit": credit,
                    "service_cents": 3000,
                    "reimbursement_cents": 0,
                }
            ],
            actor="owner",
            request_id="adapter-correction-gate",
        )[0]
        with self.assertRaises(lm.MappingBlocked) as ctx:
            lm.post_credit_application(
                event_key=lm.derived_application_event_key(application.pk),
                application=application,
                service_cents=3000,
                actor="owner",
                reason="correction credit draw",
            )
        self.assertIn("correction", str(ctx.exception).lower())

    def test_guided_apply_states_a_posting_refusal_and_rolls_back(self):
        # C2a acceptance: "if ledger posting fails the operational action rolls
        # back." The refusal must reach the owner as a readable message, not an
        # unhandled error page or a silently half-done application.
        payment = self._reviewed_receipt(12000, self._comps(service=10000, credit=2000))
        invoice = self._invoice(2000)
        with patch(
            "core.payments.lm.post_credit_application",
            side_effect=lm.MappingBlocked("the posting gate refuses this event"),
        ):
            resp = self.client.post(
                reverse("payment_apply", kwargs={"pk": payment.pk}),
                {
                    "effective_date": "2026-03-02",
                    f"apply_{invoice.pk}": "20.00",
                    f"source_invoice_{invoice.pk}": "receipt_credit",
                    f"service_invoice_{invoice.pk}": "20.00",
                    f"reimb_invoice_{invoice.pk}": "0.00",
                    "request_id": "apply-wire-refusal",
                },
                follow=True,
            )
        self.assertEqual(resp.status_code, 200, "the refusal must come back with its reason")
        self.assertEqual(payments.PaymentApplication.objects.filter(payment=payment).count(), 0)
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 0)
        self.assertEqual(PostingRecord.objects.count(), 1)  # the receipt post only
        messages = [str(m) for m in resp.context["messages"]]
        self.assertTrue(
            any("posting gate refuses this event" in m for m in messages),
            messages,
        )

    def test_guided_application_reverse_states_a_correction_refusal(self):
        # The linked reversal goes through the correction boundary, which already
        # enforces locked periods (ledger_corrections._refuse_locked_periods). A
        # blocked reversal must keep the application intact and say why.
        payment = self._reviewed_receipt(12000, self._comps(service=10000, credit=2000))
        invoice = self._invoice(2000)
        application = payments.apply_payment(
            payment,
            [
                {
                    "invoice": invoice,
                    "amount_cents": 2000,
                    "effective_date": date(2026, 3, 2),
                    "source_receipt_credit": True,
                    "service_cents": 2000,
                }
            ],
            actor="owner",
            request_id="reverse-wire-setup",
        )[0]
        with patch(
            "core.payments.lc.reverse_to_no_post",
            side_effect=corrections.LedgerCorrectionBlocked("the period is locked"),
        ):
            resp = self.client.post(
                reverse("payment_application_reverse", kwargs={"pk": application.pk}),
                {"reason": "applied to the wrong invoice"},
                follow=True,
            )
        self.assertEqual(resp.status_code, 200)
        application.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(application.status, APPLICATION_APPLIED)
        self.assertEqual(payment.consumed_cents, 2000)
        messages = [str(m) for m in resp.context["messages"]]
        self.assertTrue(any("period is locked" in m for m in messages), messages)

    def test_guided_refund_confirm_states_a_posting_refusal(self):
        payment = self._reviewed_receipt(12000, self._comps(service=10000, credit=2000))
        self.client.post(
            reverse("refund_create", kwargs={"pk": payment.pk}),
            {
                "amount": "20.00",
                "correction_credit": "receipt_credit",
                "request_id": "ri-wire-refusal",
            },
        )
        intent = RefundIntent.objects.get(payment=payment)
        with patch(
            "core.funds.lm.post_credit_refund",
            side_effect=lm.MappingError("the refund posting gate is closed"),
        ):
            resp = self.client.post(
                reverse("refund_confirm", kwargs={"pk": intent.pk}),
                {
                    "source_account": self.biz_bank.pk,
                    "disbursed_on": "2026-03-05",
                    "evidence_reference": "BANK-WIRE-REFUSE",
                    "request_id": "rc-wire-refusal",
                },
                follow=True,
            )
        self.assertEqual(resp.status_code, 200)
        intent.refresh_from_db()
        self.assertEqual(Refund.objects.filter(intent=intent).count(), 0)
        payment.refresh_from_db()
        self.assertEqual((payment.consumed_cents, payment.reserved_cents), (0, 2000))
        self.assertEqual(PostingRecord.objects.count(), 1)  # the receipt post only
        messages = [str(m) for m in resp.context["messages"]]
        self.assertTrue(any("refund posting gate is closed" in m for m in messages), messages)

    def _apply_via_http(self, payment, cents, request_id):
        invoice = self._invoice(cents, number=f"INV-{request_id}")
        resp = self.client.post(
            reverse("payment_apply", kwargs={"pk": payment.pk}),
            {
                "effective_date": "2026-03-04",
                f"apply_{invoice.pk}": f"{cents / 100:.2f}",
                f"source_invoice_{invoice.pk}": "receipt_credit",
                f"service_invoice_{invoice.pk}": f"{cents / 100:.2f}",
                f"reimb_invoice_{invoice.pk}": "0.00",
                "request_id": request_id,
            },
        )
        self.assertEqual(resp.status_code, 302)
        return invoice
