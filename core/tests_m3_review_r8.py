"""M3 code-review remediation R8: reviewed component attribution is re-validated
against the corrected invoice's component caps.

Controlling document: M3_CODE_REVIEW.md R8 (P1). When a funded correction keeps an
application's amount unchanged but the corrected invoice's service/reimbursement
caps no longer cover the reviewed split, the exact original component evidence is
preserved yet the attribution is marked unresolved for re-review - never silently
kept as reviewed. No guessed splits. Rule: M3-004 design3; M3-002 behavior5.
"""

import datetime
from decimal import Decimal

from django.test import TestCase

from . import funded_corrections, payments
from .finalize import finalize_invoice
from .invoice_documents import build_snapshot
from .invoices import add_allocation, create_draft
from .models import (
    APPLICATION_APPLIED,
    COMPONENT_REVIEWED,
    COMPONENT_UNREVIEWED,
    FUNDED_CORRECTION_MODE_SAME_NUMBER,
    PaymentApplication,
    PurchaseAllocation,
    ReimbursablePurchase,
)
from .tests_m3_004 import _apply, _finalize, _make_base, _received

RATE = 10000  # $100/hr


def _finalize_with_purchase(client, engagement, week_start, due_date, hours, purchase_cents):
    week = _make_week(engagement, week_start, hours)
    draft = create_draft(client)
    add_allocation(draft, week)
    purchase = ReimbursablePurchase.objects.create(
        client=client, purchase_date=week_start, description="Parts", amount_cents=purchase_cents
    )
    PurchaseAllocation.objects.create(invoice=draft, purchase=purchase, amount_cents_snapshot=purchase_cents)
    return finalize_invoice(draft, due_date)


def _make_week(engagement, week_start, hours):
    from .models import WorkWeek, WORK_WEEK_CONFIRMED

    return WorkWeek.objects.create(
        engagement=engagement, service_start_date=week_start,
        service_end_date=week_start + datetime.timedelta(days=4),
        baseline_hours=Decimal(hours), status=WORK_WEEK_CONFIRMED,
        confirmed_at=datetime.datetime(2026, 3, 1, 12, 0, tzinfo=datetime.timezone.utc),
    )


class ReviewedCapInvalidationTest(TestCase):
    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        # $1,000 services (10h) + $800 reimbursement.
        self.invoice = _finalize_with_purchase(
            self.client_obj, self.engagement, datetime.date(2026, 3, 2),
            datetime.date(2026, 3, 17), "10", 80000,
        )
        self.payment = _received(self.client_obj, self.account, 40000, "req-r8")
        app = _apply(self.payment, self.invoice, 40000)
        app.component_review_status = COMPONENT_REVIEWED
        app.service_cents = 40000
        app.reimbursement_cents = 0
        app.component_note = "All service."
        app.save(update_fields=["component_review_status", "service_cents", "reimbursement_cents", "component_note"])

    def _confirm_with_service_hours(self, hours, request_id):
        snapshot = build_snapshot(self.invoice)
        snapshot["service_lines"][0]["segments"][0]["hours"] = hours
        proposal = funded_corrections.propose_funded_correction(
            self.invoice, mode=FUNDED_CORRECTION_MODE_SAME_NUMBER,
            reason=f"Adjust service to {hours}h.", actor="owner",
            proposed_snapshot=snapshot, request_id=request_id,
        )
        return funded_corrections.confirm_funded_correction(proposal, actor="owner")

    def test_reviewed_split_exceeding_new_service_cap_is_marked_unresolved(self):
        # Services drop to $200 (2h); reimbursement stays $800; the $400 payment
        # amount is unchanged, but its reviewed service split no longer fits.
        self._confirm_with_service_hours("2", "req-r8-lower")
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.service_cents, 20000)
        self.assertEqual(self.invoice.reimbursements_cents, 80000)

        new_app = PaymentApplication.objects.get(invoice=self.invoice, status=APPLICATION_APPLIED)
        self.assertEqual(new_app.amount_cents, 40000)
        # No longer reviewed, but the exact original evidence is preserved.
        self.assertEqual(new_app.component_review_status, COMPONENT_UNREVIEWED)
        self.assertEqual(new_app.service_cents, 40000)
        self.assertEqual(new_app.reimbursement_cents, 0)
        self.assertIn("unresolved", new_app.component_note)

    def test_reviewed_split_within_new_caps_stays_reviewed(self):
        # Services drop to $400 (4h) so the reviewed $400 service split still fits.
        self._confirm_with_service_hours("4", "req-r8-fit")
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.service_cents, 40000)

        new_app = PaymentApplication.objects.get(invoice=self.invoice, status=APPLICATION_APPLIED)
        self.assertEqual(new_app.component_review_status, COMPONENT_REVIEWED)
        self.assertEqual(new_app.service_cents, 40000)
