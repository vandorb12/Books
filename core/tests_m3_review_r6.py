"""M3 code-review remediation R6: the application screen preserves funding provenance.

Controlling document: M3_CODE_REVIEW.md R6 (P1). The common guided apply path
must tag each application with the receipt's reviewed funding kind (advance /
credit / direct), never collapse a recognized advance or credit to `direct`.
Tests drive the actual payment_apply form submission.
"""

import datetime

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from . import funds, payments
from .finalize import finalize_invoice, mark_submitted
from .invoices import add_allocation, create_draft
from .models import (
    FUNDING_KIND_ADVANCE,
    FUNDING_KIND_CREDIT,
    FUNDING_KIND_DIRECT,
    FUND_PURPOSE_ACCIDENTAL_CREDIT,
    FUND_PURPOSE_SERVICE_ADVANCE,
    Business,
    Client,
    EffectiveRate,
    Engagement,
    FinancialAccount,
    PaymentApplication,
    Service,
    WorkWeek,
    WORK_WEEK_CONFIRMED,
)


def _base():
    Business.objects.get_or_create(name="Test Co")
    client = Client.objects.create(name="Acme Corp")
    service = Service.objects.create(name="IT Support")
    engagement = Engagement.objects.create(client=client, service=service, description="Retainer")
    EffectiveRate.objects.create(
        engagement=engagement, effective_from=datetime.date(2026, 1, 1), hourly_cents=10000
    )
    account = FinancialAccount.objects.create(
        name="Business Checking", account_type="bank", ownership="business"
    )
    return client, engagement, account


def _invoice(client, engagement, week_start, due_date):
    week = WorkWeek.objects.create(
        engagement=engagement, service_start_date=week_start,
        service_end_date=week_start + datetime.timedelta(days=4),
        baseline_hours=10, status=WORK_WEEK_CONFIRMED,
        confirmed_at=datetime.datetime(2026, 3, 1, 12, 0, tzinfo=datetime.timezone.utc),
    )
    draft = create_draft(client)
    add_allocation(draft, week)
    invoice = finalize_invoice(draft, due_date)
    mark_submitted(invoice, f"BILL-{invoice.pk}")
    return invoice


class ProvenanceServiceTests(TestCase):
    def test_apply_available_funds_tags_reviewed_provenance(self):
        client, engagement, account = _base()
        invoice = _invoice(client, engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 30))
        payment = payments.record_payment(client, 100000, request_id="pay-adv")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), account)
        funds.classify_funds(payment, FUND_PURPOSE_SERVICE_ADVANCE)
        apps = funds.apply_available_funds(
            payment, [{"invoice": invoice, "amount_cents": 40000, "effective_date": datetime.date(2026, 3, 20)}],
            actor="owner",
        )
        self.assertEqual(apps[0].funding_kind, FUNDING_KIND_ADVANCE)


class ProvenanceHttpTests(TestCase):
    def setUp(self):
        self.client_obj, self.engagement, self.account = _base()
        self.invoice = _invoice(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 30))
        User.objects.create_user(username="owner", password="pw-12345")
        self.client.login(username="owner", password="pw-12345")

    def _apply(self, payment):
        return self.client.post(
            reverse("payment_apply", kwargs={"pk": payment.pk}),
            {"effective_date": "2026-03-20", f"apply_{self.invoice.pk}": "400.00", "request_id": "apply-prov"},
        )

    def test_new_direct_receipt_applies_direct(self):
        payment = payments.record_payment(self.client_obj, 100000, request_id="pay-direct")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), self.account)
        self._apply(payment)
        app = PaymentApplication.objects.get()
        self.assertEqual(app.funding_kind, FUNDING_KIND_DIRECT)

    def test_reviewed_advance_keeps_advance_provenance(self):
        payment = payments.record_payment(self.client_obj, 100000, request_id="pay-adv2")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), self.account)
        funds.classify_funds(payment, FUND_PURPOSE_SERVICE_ADVANCE)
        self._apply(payment)
        app = PaymentApplication.objects.get()
        self.assertEqual(app.funding_kind, FUNDING_KIND_ADVANCE)

    def test_reviewed_credit_keeps_credit_provenance(self):
        payment = payments.record_payment(self.client_obj, 100000, request_id="pay-cre2")
        payments.confirm_payment(payment, datetime.date(2026, 3, 20), self.account)
        funds.classify_funds(payment, FUND_PURPOSE_ACCIDENTAL_CREDIT)
        self._apply(payment)
        app = PaymentApplication.objects.get()
        self.assertEqual(app.funding_kind, FUNDING_KIND_CREDIT)
