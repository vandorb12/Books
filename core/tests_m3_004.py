"""M3-004 tests: correct an invoice that has payments (F1â€“F6).

Controlling documents: M3_004_TICKET.md acceptance F1â€“F6 and behavior 1â€“6;
M0_ACCOUNTING_CONTRACT.md ($400â†’$300 example); M3_M4_HANDOFF.md (funding
provenance, correction atomicity). Money is integer USD cents; no ledger posting
exists in M3. The tests exercise the funded-correction service boundary and the
accounting invariants (real receipts retained, applications moved atomically,
excess becomes explicit correction credit, no fabricated cash), not a UI path.
"""

import datetime
import re
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase

from . import corrections, funded_corrections, funds, payments
from .corrections import record_retraction, resume_abandoned_replacement
from .finalize import finalize_invoice, get_pdf_bytes, mark_submitted
from .invoice_documents import build_snapshot
from .invoices import add_allocation, create_draft
from .models import (
    APPLICATION_APPLIED,
    APPLICATION_REVERSED,
    CLIENT_PAYMENT_RECEIVED,
    COMPONENT_REVIEWED,
    COMPONENT_UNREVIEWED,
    FUNDING_KIND_CREDIT,
    FUNDING_KIND_DIRECT,
    FUND_PURPOSE_ACCIDENTAL_CREDIT,
    FUNDED_CORRECTION_CONFIRMED,
    FUNDED_CORRECTION_CANCELLED,
    FUNDED_CORRECTION_MODE_REPLACEMENT,
    FUNDED_CORRECTION_MODE_SAME_NUMBER,
    FUNDED_CORRECTION_OPEN,
    Business,
    Client,
    ClientPayment,
    EffectiveRate,
    Engagement,
    FinancialAccount,
    FundedCorrectionProposal,
    InvoicePDF,
    PaymentApplication,
    PaymentCorrection,
    Service,
    WorkWeek,
    WORK_WEEK_CONFIRMED,
)
from .receivables import is_active_receivable
from .tests_clock import pinned_book_clock

RATE = 10000  # $100/hr


def _make_base():
    Business.objects.get_or_create(name="Test Co")
    client = Client.objects.create(name="Acme Corp")
    service = Service.objects.create(name="IT Support")
    engagement = Engagement.objects.create(
        client=client, service=service, description="IT Support Retainer",
        expected_weekly_hours=Decimal("40"),
    )
    EffectiveRate.objects.create(
        engagement=engagement, effective_from=datetime.date(2026, 1, 1), hourly_cents=RATE
    )
    account = FinancialAccount.objects.create(name="Business Checking", account_type="bank", ownership="business")
    personal = FinancialAccount.objects.create(name="Personal Checking", account_type="bank", ownership="personal")
    return client, engagement, account, personal


def _finalize(client, engagement, week_start, due_date, hours, submit=True):
    week = WorkWeek.objects.create(
        engagement=engagement, service_start_date=week_start,
        service_end_date=week_start + datetime.timedelta(days=4),
        baseline_hours=Decimal(hours), status=WORK_WEEK_CONFIRMED,
        confirmed_at=datetime.datetime(2026, 3, 1, 12, 0, tzinfo=datetime.timezone.utc),
    )
    draft = create_draft(client)
    add_allocation(draft, week)
    with pinned_book_clock():
        invoice = finalize_invoice(draft, due_date)
        if submit:
            mark_submitted(invoice, f"BILL-{invoice.pk}")
    return invoice


def _received(client, account, amount_cents, request_id, received_on=datetime.date(2026, 3, 20)):
    payment = payments.record_payment(client, amount_cents, request_id=request_id)
    return payments.confirm_payment(payment, received_on, account, actor="owner")


def _apply(payment, invoice, amount_cents, effective=datetime.date(2026, 3, 20), funding_kind=None):
    item = {"invoice": invoice, "amount_cents": amount_cents, "effective_date": effective}
    if funding_kind:
        item["funding_kind"] = funding_kind
    return payments.apply_payment(payment, [item], actor="owner")[0]


def _set_draft_hours(draft, hours):
    """Edit a replacement draft's current rate segments to a target total."""
    from .models import InvoiceRateSegment
    alloc = draft.allocations.first()
    seg = alloc.segments.filter(is_current=True).first()
    seg.allocated_hours = Decimal(hours)
    seg.line_cents = int(Decimal(hours) * RATE)
    seg.save(update_fields=["allocated_hours", "line_cents"])


def _owner():
    return User.objects.create_user("owner", "o@example.com", "test-password-12345")


def _confirm_replacement(proposal):
    """Confirm a replacement as if the owner reviewed the current finalized draft."""
    return funded_corrections.confirm_funded_correction(
        proposal, actor="owner",
        preview_signature=funded_corrections.replacement_preview_signature(proposal),
    )


class F1_PartialFundedReplacementTest(TestCase):
    """F1: $400 paid toward a $1,000 submitted invoice; correction to $900 leaves
    the same $400 receipt, $400 applied and $500 due on a linked new-number
    replacement."""

    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10")
        self.payment = _received(self.client_obj, self.account, 40000, "req-f1")
        self.app = _apply(self.payment, self.invoice, 40000)

    def test_correction_moves_payment_to_replacement(self):
        record_retraction(self.invoice, datetime.datetime(2026, 3, 25, tzinfo=datetime.timezone.utc), "BILL-RETRACT")
        proposal = funded_corrections.propose_funded_correction(
            self.invoice, mode=FUNDED_CORRECTION_MODE_REPLACEMENT,
            reason="Overbilled one week.", actor="owner",
            due_date=datetime.date(2026, 4, 1), request_id="req-f1-prop",
        )
        replacement = proposal.replacement
        _set_draft_hours(replacement, "9")
        finalize_invoice(replacement, datetime.date(2026, 4, 1))

        result = _confirm_replacement(proposal)

        self.assertEqual(result["corrected_total_cents"], 90000)
        self.assertEqual(result["applied_cents"], 40000)
        self.assertEqual(result["excess_cents"], 0)
        # Same receipt, unchanged amount.
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount_cents, 40000)
        self.assertEqual(self.payment.consumed_cents, 40000)
        self.assertEqual(payments.available_funds_cents(self.payment), 0)
        # Old application history survives (reversed, not deleted).
        self.app.refresh_from_db()
        self.assertEqual(self.app.status, APPLICATION_REVERSED)
        # New application on the replacement, $400 applied, $500 due.
        new_app = PaymentApplication.objects.get(invoice=replacement, status=APPLICATION_APPLIED)
        self.assertEqual(new_app.amount_cents, 40000)
        self.assertEqual(new_app.funding_kind, FUNDING_KIND_DIRECT)
        self.assertEqual(payments.invoice_balance_cents(replacement), 50000)
        # Original is now historical; replacement is the active receivable.
        self.invoice.refresh_from_db()
        self.assertFalse(is_active_receivable(self.invoice))
        self.assertTrue(is_active_receivable(replacement))


class F2_ExcessCorrectionCreditTest(TestCase):
    """F2: same receipt / correction to $300 yields a $300 replacement application
    and a $100 explicit correction credit. Old application history survives; cash
    remains $400; the $100 refund is only possible after separate evidence."""

    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10")
        self.payment = _received(self.client_obj, self.account, 40000, "req-f2")
        self.app = _apply(self.payment, self.invoice, 40000)

    def test_excess_becomes_correction_credit(self):
        record_retraction(self.invoice, datetime.datetime(2026, 3, 25, tzinfo=datetime.timezone.utc), "BILL-RETRACT")
        proposal = funded_corrections.propose_funded_correction(
            self.invoice, mode=FUNDED_CORRECTION_MODE_REPLACEMENT,
            reason="Overbilled.", actor="owner", request_id="req-f2-prop",
        )
        replacement = proposal.replacement
        _set_draft_hours(replacement, "3")
        finalize_invoice(replacement, datetime.date(2026, 4, 1))

        result = _confirm_replacement(proposal)
        self.assertEqual(result["applied_cents"], 30000)
        self.assertEqual(result["excess_cents"], 10000)

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount_cents, 40000)  # cash unchanged
        self.assertEqual(self.payment.consumed_cents, 30000)
        self.assertEqual(payments.available_funds_cents(self.payment), 10000)
        self.assertEqual(funds.funding_kind_for(self.payment), FUNDING_KIND_CREDIT)

        # Explicit, audited correction-origin credit.
        credit = PaymentCorrection.objects.get(payment=self.payment, field="correction.credit")
        self.assertEqual(credit.new_value, "10000")

        self.app.refresh_from_db()
        self.assertEqual(self.app.status, APPLICATION_REVERSED)

        # The $100 refund requires separate evidence confirmation (M3-003). C4:
        # the excess is correction-origin credit, so the refund must be sourced
        # from that credit rather than silently consuming the credit pool.
        excess_credit = self.payment.correction_credits.first()
        intent = funds.create_refund_intent(self.client_obj, self.payment, 10000, request_id="req-f2-refund", actor="owner", correction_credit=excess_credit)
        refund = funds.confirm_refund(intent, self.personal, datetime.date(2026, 4, 2), request_id="req-f2-refund-c", actor="owner")
        self.payment.refresh_from_db()
        self.assertEqual(payments.available_funds_cents(self.payment), 0)
        self.assertEqual(self.payment.consumed_cents, 40000)


class F3_DistinctSourcesPreservedTest(TestCase):
    """F3: existing credit plus a new receipt fund the old invoice; the correction
    preserves each source, does not turn previously funded credit/advance into new
    cash, and shows the component change."""

    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.small = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "1")
        self.big = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 9), datetime.date(2026, 3, 24), "2")  # $200

    def test_credit_and_direct_survive_correction(self):
        # Payment 1: $200, $100 to small, remainder classified as a credit.
        credit_payment = _received(self.client_obj, self.account, 20000, "req-f3-1")
        _apply(credit_payment, self.small, 10000)
        funds.classify_funds(credit_payment, FUND_PURPOSE_ACCIDENTAL_CREDIT, actor="owner")
        credit_app = funds.apply_available_funds(
            credit_payment, [{"invoice": self.big, "amount_cents": 10000, "effective_date": datetime.date(2026, 3, 21)}],
            actor="owner",
        )[0]
        self.assertEqual(credit_app.funding_kind, FUNDING_KIND_CREDIT)

        # Payment 2: brand-new $100 direct receipt funds the same invoice.
        direct_payment = _received(self.client_obj, self.account, 10000, "req-f3-2")
        direct_app = _apply(direct_payment, self.big, 10000)

        record_retraction(self.big, datetime.datetime(2026, 3, 25, tzinfo=datetime.timezone.utc), "BILL-RETRACT")
        proposal = funded_corrections.propose_funded_correction(
            self.big, mode=FUNDED_CORRECTION_MODE_REPLACEMENT,
            reason="Reduce scope.", actor="owner", request_id="req-f3-prop",
        )
        replacement = proposal.replacement
        _set_draft_hours(replacement, "1.5")  # $150 corrected total
        finalize_invoice(replacement, datetime.date(2026, 4, 1))

        result = _confirm_replacement(proposal)
        self.assertEqual(result["corrected_total_cents"], 15000)
        self.assertEqual(result["applied_cents"], 15000)
        self.assertEqual(result["excess_cents"], 5000)

        new_apps = list(PaymentApplication.objects.filter(invoice=replacement, status=APPLICATION_APPLIED).order_by("amount_cents"))
        # Each source keeps its funding kind; credit never becomes new cash.
        kinds = sorted(a.funding_kind for a in new_apps)
        self.assertEqual(kinds, [FUNDING_KIND_CREDIT, FUNDING_KIND_DIRECT])
        credit_new = next(a for a in new_apps if a.funding_kind == FUNDING_KIND_CREDIT)
        direct_new = next(a for a in new_apps if a.funding_kind == FUNDING_KIND_DIRECT)
        self.assertEqual(credit_new.amount_cents, 10000)   # credit fully preserved
        self.assertEqual(direct_new.amount_cents, 5000)    # direct trimmed to fit

        credit_payment.refresh_from_db()
        direct_payment.refresh_from_db()
        self.assertEqual(payments.available_funds_cents(credit_payment), 0)   # credit fully applied
        self.assertEqual(payments.available_funds_cents(direct_payment), 5000)  # excess stays on the direct receipt
        self.assertEqual(ClientPayment.objects.count(), 2)  # no new cash invented


class F4_CancelStaleAndFailureTest(TestCase):
    """F4: cancel leaves applications unchanged; a new receipt while open makes the
    proposal stale; a renderer/storage failure leaves no half-moved funds; a retry
    issues no duplicate credit/successor."""

    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10")
        self.payment = _received(self.client_obj, self.account, 40000, "req-f4")
        _apply(self.payment, self.invoice, 40000)
        record_retraction(self.invoice, datetime.datetime(2026, 3, 25, tzinfo=datetime.timezone.utc), "BILL-RETRACT")

    def _propose(self, req):
        return funded_corrections.propose_funded_correction(
            self.invoice, mode=FUNDED_CORRECTION_MODE_REPLACEMENT,
            reason="Reduce.", actor="owner", request_id=req,
        )

    def test_cancel_leaves_applications_unchanged(self):
        proposal = self._propose("req-f4-cancel")
        funded_corrections.cancel_funded_correction(proposal, "Not now.", actor="owner")
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, FUNDED_CORRECTION_CANCELLED)
        # The original application is still applied and money unchanged.
        app = PaymentApplication.objects.get(invoice=self.invoice, status=APPLICATION_APPLIED)
        self.assertEqual(app.amount_cents, 40000)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.consumed_cents, 40000)

    def test_new_receipt_while_open_makes_proposal_stale(self):
        proposal = self._propose("req-f4-stale")
        # A new confirmed receipt for the same client changes the funding picture.
        new_payment = _received(self.client_obj, self.account, 5000, "req-f4-new", received_on=datetime.date(2026, 3, 26))
        with self.assertRaises(funded_corrections.StaleCorrectionError):
            funded_corrections.confirm_funded_correction(proposal, actor="owner")
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, FUNDED_CORRECTION_OPEN)

    def test_renderer_failure_leaves_no_half_moved_funds(self):
        # Same-number mode so a renderer failure happens inside the confirm atomic block.
        unsent = _finalize(self.client_obj, self.engagement, datetime.date(2026, 4, 6), datetime.date(2026, 4, 20), "10", submit=False)
        p = _received(self.client_obj, self.account, 40000, "req-f4-renderpay", received_on=datetime.date(2026, 4, 21))
        _apply(p, unsent, 40000, effective=datetime.date(2026, 4, 21))
        snapshot = build_snapshot(unsent)
        snapshot["service_lines"][0]["segments"][0]["hours"] = "5"  # $500
        proposal = funded_corrections.propose_funded_correction(
            unsent, mode=FUNDED_CORRECTION_MODE_SAME_NUMBER,
            reason="Reduce to $500.", actor="owner",
            proposed_snapshot=snapshot, request_id="req-f4-render",
        )
        with mock.patch("core.corrections.render_invoice_pdf", side_effect=RuntimeError("renderer boom")):
            with self.assertRaises(RuntimeError):
                funded_corrections.confirm_funded_correction(proposal, actor="owner")
        # No half-moved funds: original application intact, proposal still open.
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, FUNDED_CORRECTION_OPEN)
        p.refresh_from_db()
        self.assertEqual(p.consumed_cents, 40000)
        self.assertEqual(PaymentApplication.objects.filter(invoice=unsent, status=APPLICATION_APPLIED).count(), 1)

    def test_confirm_is_idempotent_no_duplicate_credit(self):
        proposal = self._propose("req-f4-idem")
        replacement = proposal.replacement
        _set_draft_hours(replacement, "3")
        finalize_invoice(replacement, datetime.date(2026, 4, 1))
        first = _confirm_replacement(proposal)
        second = _confirm_replacement(proposal)
        self.assertEqual(first["proposal"].pk, second["proposal"].pk)
        self.assertEqual(second["excess_cents"], 10000)
        # Exactly one successor and one credit audit, no duplicates.
        self.invoice.refresh_from_db()
        self.assertEqual(FundedCorrectionProposal.objects.filter(original=self.invoice, status=FUNDED_CORRECTION_CONFIRMED).count(), 1)
        self.assertEqual(PaymentCorrection.objects.filter(field="correction.credit").count(), 1)
        self.assertEqual(PaymentApplication.objects.filter(invoice=replacement, status=APPLICATION_APPLIED).count(), 1)


class F5_HistoryAndResumeTest(TestCase):
    """F5: old invoice/PDF versions remain downloadable; old source work stays
    reserved; a linked replacement draft can be abandoned/resumed without losing
    money or evidence; the historical original is excluded from active receivables
    and the pending correction is clearly visible."""

    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10")
        self.payment = _received(self.client_obj, self.account, 40000, "req-f5")
        _apply(self.payment, self.invoice, 40000)
        record_retraction(self.invoice, datetime.datetime(2026, 3, 25, tzinfo=datetime.timezone.utc), "BILL-RETRACT")

    def test_pdf_history_and_resume_and_visibility(self):
        proposal = funded_corrections.propose_funded_correction(
            self.invoice, mode=FUNDED_CORRECTION_MODE_REPLACEMENT,
            reason="Reduce.", actor="owner", request_id="req-f5-prop",
        )
        replacement = proposal.replacement

        # Pending correction clearly visible.
        self.assertIn(proposal, list(funded_corrections.open_funded_corrections()))

        # Old PDF versions remain downloadable (invoice-only).
        data, _content_type, _name = get_pdf_bytes(self.invoice)
        self.assertTrue(data.startswith(b"%PDF"))

        # Abandon then resume the replacement draft; money/evidence intact.
        replacement.abandoned_at = datetime.datetime(2026, 3, 26, tzinfo=datetime.timezone.utc)
        replacement.save(update_fields=["abandoned_at"])
        resume_abandoned_replacement(replacement)
        replacement.refresh_from_db()
        self.assertIsNone(replacement.abandoned_at)

        self.invoice.refresh_from_db()
        self.assertIsNotNone(self.invoice.retracted_at)
        self.assertIsNotNone(self.invoice.superseded_by_id)
        self.assertFalse(is_active_receivable(self.invoice))
        # Applications untouched until confirmation.
        self.assertEqual(PaymentApplication.objects.filter(invoice=self.invoice, status=APPLICATION_APPLIED).count(), 1)

        # Confirm: original stays historical, replacement becomes active.
        _set_draft_hours(replacement, "9")
        finalize_invoice(replacement, datetime.date(2026, 4, 1))
        _confirm_replacement(proposal)
        self.assertFalse(is_active_receivable(self.invoice))
        self.assertTrue(is_active_receivable(replacement))
        self.assertEqual(InvoicePDF.objects.filter(invoice=self.invoice).count(), 1)  # original v1 preserved


class F6_SameNumberFundedCorrectionTest(TestCase):
    """F6: an unsent funded correction preserves the same invoice number and the
    old PDF version through explicit review."""

    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10", submit=False)
        self.payment = _received(self.client_obj, self.account, 40000, "req-f6")
        _apply(self.payment, self.invoice, 40000)

    def test_same_number_preserves_versions_and_number(self):
        snapshot = build_snapshot(self.invoice)
        snapshot["service_lines"][0]["segments"][0]["hours"] = "3"  # $300 corrected
        proposal = funded_corrections.propose_funded_correction(
            self.invoice, mode=FUNDED_CORRECTION_MODE_SAME_NUMBER,
            reason="Reduce to $300.", actor="owner",
            proposed_snapshot=snapshot, request_id="req-f6-prop",
        )
        result = funded_corrections.confirm_funded_correction(proposal, actor="owner")

        self.invoice.refresh_from_db()
        self.assertEqual(result["corrected_total_cents"], 30000)
        self.assertEqual(result["applied_cents"], 30000)
        self.assertEqual(result["excess_cents"], 10000)
        # Same number preserved.
        self.assertTrue(self.invoice.number)
        # Old PDF version preserved and superseded; a new current version exists.
        versions = list(self.invoice.pdf_versions.order_by("version"))
        self.assertEqual(len(versions), 2)
        self.assertFalse(versions[0].is_current)
        self.assertTrue(versions[1].is_current)
        # Excess becomes correction credit on the same receipt.
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.amount_cents, 40000)
        self.assertEqual(self.payment.consumed_cents, 30000)
        self.assertEqual(payments.available_funds_cents(self.payment), 10000)

    def test_component_attribution_carried_when_amount_unchanged(self):
        # Mark the existing application's components reviewed with an exact split.
        app = PaymentApplication.objects.get(invoice=self.invoice, status=APPLICATION_APPLIED)
        app.component_review_status = COMPONENT_REVIEWED
        app.service_cents = 40000
        app.reimbursement_cents = 0
        app.save(update_fields=["component_review_status", "service_cents", "reimbursement_cents"])

        snapshot = build_snapshot(self.invoice)
        snapshot["service_lines"][0]["segments"][0]["hours"] = "4"  # $400 -> full amount preserved
        proposal = funded_corrections.propose_funded_correction(
            self.invoice, mode=FUNDED_CORRECTION_MODE_SAME_NUMBER,
            reason="Reissue same amount.", actor="owner",
            proposed_snapshot=snapshot, request_id="req-f6-comp",
        )
        funded_corrections.confirm_funded_correction(proposal, actor="owner")
        new_app = PaymentApplication.objects.filter(invoice=self.invoice, status=APPLICATION_APPLIED).get()
        self.assertEqual(new_app.amount_cents, 40000)
        self.assertEqual(new_app.component_review_status, COMPONENT_REVIEWED)
        self.assertEqual(new_app.service_cents, 40000)

    def test_component_attribution_unresolved_when_amount_changes(self):
        app = PaymentApplication.objects.get(invoice=self.invoice, status=APPLICATION_APPLIED)
        app.component_review_status = COMPONENT_REVIEWED
        app.service_cents = 40000
        app.reimbursement_cents = 0
        app.save(update_fields=["component_review_status", "service_cents", "reimbursement_cents"])

        snapshot = build_snapshot(self.invoice)
        snapshot["service_lines"][0]["segments"][0]["hours"] = "3"  # $300 -> amount changes
        proposal = funded_corrections.propose_funded_correction(
            self.invoice, mode=FUNDED_CORRECTION_MODE_SAME_NUMBER,
            reason="Reduce to $300.", actor="owner",
            proposed_snapshot=snapshot, request_id="req-f6-chg",
        )
        funded_corrections.confirm_funded_correction(proposal, actor="owner")
        new_app = PaymentApplication.objects.filter(invoice=self.invoice, status=APPLICATION_APPLIED).get()
        self.assertEqual(new_app.amount_cents, 30000)
        # Exact attribution no longer valid; stays explicitly unresolved (M4-PAY-001).
        self.assertEqual(new_app.component_review_status, COMPONENT_UNREVIEWED)
        self.assertIsNone(new_app.service_cents)


class FundedCorrectionViewTest(TestCase):
    """The funded-correction review, list and detail pages are reachable and a
    guided propose->confirm moves the money through the HTTP boundary."""

    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10")
        self.payment = _received(self.client_obj, self.account, 40000, "req-view")
        _apply(self.payment, self.invoice, 40000)
        record_retraction(self.invoice, datetime.datetime(2026, 3, 25, tzinfo=datetime.timezone.utc), "R")
        _owner()
        self.client.login(username="owner", password="test-password-12345")

    def test_review_list_and_confirm_flow(self):
        review = self.client.get(f"/invoices/{self.invoice.pk}/correct-funded/")
        self.assertEqual(review.status_code, 200)
        self.assertContains(review, "Funding sources")

        listing = self.client.get("/corrections/funded/")
        self.assertEqual(listing.status_code, 200)

        resp = self.client.post(
            f"/invoices/{self.invoice.pk}/correct-funded/propose/",
            {"mode": FUNDED_CORRECTION_MODE_REPLACEMENT, "reason": "Overbilled.", "due_date": "2026-04-01"},
        )
        self.assertEqual(resp.status_code, 302)
        proposal = FundedCorrectionProposal.objects.get(original=self.invoice)
        self.assertEqual(proposal.status, FUNDED_CORRECTION_OPEN)

        listing = self.client.get("/corrections/funded/")
        self.assertContains(listing, str(proposal.pk))

        _set_draft_hours(proposal.replacement, "9")
        finalize_invoice(proposal.replacement, datetime.date(2026, 4, 1))
        # R7b: the guided page renders the preview identity; the confirm form
        # submits it, so the confirmation is bound to what the owner reviewed.
        detail = self.client.get(f"/corrections/funded/{proposal.pk}/")
        self.assertEqual(detail.status_code, 200)
        token = re.search(r'name="preview_signature" value="([^"]+)"', detail.content.decode()).group(1)
        resp = self.client.post(f"/corrections/funded/{proposal.pk}/confirm/", {"preview_signature": token})
        self.assertEqual(resp.status_code, 302)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, FUNDED_CORRECTION_CONFIRMED)
        self.invoice.refresh_from_db()
        self.assertFalse(is_active_receivable(self.invoice))
        self.assertTrue(is_active_receivable(proposal.replacement))


class GuardBoundaryTest(TestCase):
    """The ordinary unpaid correction guard is not disabled: an unfunded invoice
    cannot use the funded path, and a funded invoice cannot use the unpaid path."""

    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()

    def test_unfunded_invoice_rejects_funded_proposal(self):
        invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10")
        record_retraction(invoice, datetime.datetime(2026, 3, 25, tzinfo=datetime.timezone.utc), "R")
        with self.assertRaises(funded_corrections.FundedCorrectionError):
            funded_corrections.propose_funded_correction(
                invoice, mode=FUNDED_CORRECTION_MODE_REPLACEMENT, reason="x", actor="owner", request_id="req-gb1",
            )

    def test_funded_invoice_still_blocked_by_unpaid_guard(self):
        invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10")
        payment = _received(self.client_obj, self.account, 40000, "req-gb2")
        _apply(payment, invoice, 40000)
        record_retraction(invoice, datetime.datetime(2026, 3, 25, tzinfo=datetime.timezone.utc), "R")
        with self.assertRaises(corrections.CorrectionServiceError):
            corrections.create_replacement(invoice, datetime.date(2026, 4, 1))


class B4_TargetFundingTest(TestCase):
    """B4: the replacement's own already-applied payments count against its total
    capacity, so the preview matches what confirmation can actually move."""

    def _proposal_with_funded_target(self, target_applied):
        invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10")
        payment1 = _received(self.client_obj, self.account, 40000, "req-b4t1")
        _apply(payment1, invoice, 40000)
        record_retraction(invoice, datetime.datetime(2026, 3, 25, tzinfo=datetime.timezone.utc), "B4")
        proposal = funded_corrections.propose_funded_correction(
            invoice, mode=FUNDED_CORRECTION_MODE_REPLACEMENT, reason="Overbilled.",
            actor="owner", due_date=datetime.date(2026, 4, 1), request_id="req-b4t-prop",
        )
        _set_draft_hours(proposal.replacement, "9")  # 90000 total
        finalize_invoice(proposal.replacement, datetime.date(2026, 4, 1))
        payment2 = _received(self.client_obj, self.account, target_applied, "req-b4t2")
        _apply(payment2, proposal.replacement, target_applied)
        return invoice, payment1, proposal

    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()

    def test_preview_counts_target_funding(self):
        invoice, payment1, proposal = self._proposal_with_funded_target(70000)
        plan = funded_corrections.correction_plan(proposal)
        self.assertEqual(plan["proposed_total_cents"], 90000)
        self.assertEqual(plan["target_applied_cents"], 70000)
        self.assertEqual(plan["retained_cents"], 20000)  # only 20000 of the 40000 fits
        self.assertEqual(plan["excess_cents"], 20000)

    def test_confirm_moves_only_the_capacity(self):
        invoice, payment1, proposal = self._proposal_with_funded_target(70000)
        # Funding the target after the proposal is opened makes the proposal stale
        # by design (F4). Re-open it against the current facts so this test isolates
        # the capacity accounting rather than the staleness guard.
        proposal.funding_signature = funded_corrections.funding_signature(invoice)
        proposal.content_signature = funded_corrections.content_signature(invoice)
        proposal.save(update_fields=["funding_signature", "content_signature"])
        result = _confirm_replacement(proposal)
        target = proposal.replacement
        target_applied = sum(
            int(a.amount_cents) for a in PaymentApplication.objects.filter(
                invoice=target, status=APPLICATION_APPLIED, payment__status=CLIENT_PAYMENT_RECEIVED
            )
        )
        self.assertEqual(target_applied, 90000)  # 70000 pre-existing + 20000 relocated
        self.assertEqual(result["applied_cents"], 20000)
        self.assertEqual(result["excess_cents"], 20000)
        self.assertEqual(funds.correction_credit_remaining_cents(payment1), 20000)
