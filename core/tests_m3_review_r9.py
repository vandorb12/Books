"""M3 code-review remediation R9: unreviewed legacy archives are not reviewed
receivables.

Controlling document: M3_CODE_REVIEW.md R9 (P2). An unreviewed archive
(`reviewed_at` is null) must never be shown or counted as an "Open reviewed
balance" and must not be an ordinary application target, even when it carries an
imported known balance. It stays in the reconstruction/review queue and outside
reviewed totals until a reviewer establishes the baseline; the reviewed baseline
guard is enforced at the common service boundary and the review identity is
preserved on the resulting application for future exports. Rule: M3-005
deliverable/behaviors 1-3.
"""

import datetime

from django.test import TestCase
from django.utils import timezone

from . import payments
from .models import (
    APPLICATION_APPLIED,
    Business,
    Client,
    EffectiveRate,
    Engagement,
    FinancialAccount,
    LegacyInvoice,
    PaymentApplication,
    Service,
)
from .payments import PaymentServiceError
from .receivables import build_receivables, legacy_projection


def _base():
    Business.objects.get_or_create(name="Test Co")
    client = Client.objects.create(name="Acme Corp")
    service = Service.objects.create(name="IT Support")
    engagement = Engagement.objects.create(client=client, service=service, description="Retainer")
    EffectiveRate.objects.create(
        engagement=engagement, effective_from=datetime.date(2026, 1, 1), hourly_cents=10000
    )
    account = FinancialAccount.objects.create(name="Business Checking", account_type="bank", ownership="business")
    return client, engagement, account


def _archive(client, reviewed=False):
    archive = LegacyInvoice.objects.create(
        client=client, original_id="LEG-R9", number="",
        issue_date=datetime.date(2025, 9, 1), due_date=datetime.date(2025, 9, 16),
        original_total_cents=90000, known_balance_cents=50000,
        externally_settled=False, payment_history_unknown=True,
        evidence_source="Prior billing archive", evidence_label="pdf_only",
    )
    if reviewed:
        archive.reviewed_at = timezone.now()
        archive.reviewer = "owner"
        archive.save(update_fields=["reviewed_at", "reviewer"])
    return archive


def _received(client, account, amount_cents, request_id):
    payment = payments.record_payment(client, amount_cents, request_id=request_id)
    return payments.confirm_payment(payment, datetime.date(2026, 4, 1), account, actor="owner")


class UnreviewedArchiveNotReviewedReceivableTest(TestCase):
    def setUp(self):
        self.client_obj, self.engagement, self.account = _base()

    def test_unreviewed_known_balance_archive_is_not_open_reviewed_balance(self):
        archive = _archive(self.client_obj, reviewed=False)
        projection = legacy_projection(archive, datetime.date(2026, 4, 20))
        self.assertEqual(projection["status"], "needs_review")
        self.assertIsNone(projection["remaining_cents"])
        self.assertTrue(projection["needs_reconstruction"])

        data = build_receivables(datetime.date(2026, 4, 20))
        self.assertNotIn(archive.pk, {row["legacy"].pk for row in data["legacy_open"]})
        self.assertIn(archive.pk, {row["legacy"].pk for row in data["legacy_reconstruction"]})
        self.assertEqual(data["attention"]["legacy_open_count"], 0)
        self.assertEqual(data["attention"]["legacy_outstanding_cents"], 0)
        self.assertEqual(data["attention"]["legacy_reconstruction_count"], 1)

    def test_service_boundary_rejects_application_to_unreviewed_archive(self):
        archive = _archive(self.client_obj, reviewed=False)
        payment = _received(self.client_obj, self.account, 20000, "req-r9-1")
        with self.assertRaises(PaymentServiceError) as ctx:
            payments.apply_payment(
                payment, [{"invoice": archive, "amount_cents": 20000, "effective_date": datetime.date(2026, 4, 1)}],
                actor="owner",
            )
        self.assertIn("reviewed", str(ctx.exception))
        self.assertEqual(
            PaymentApplication.objects.filter(status=APPLICATION_APPLIED).count(), 0
        )
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 0)

    def test_reviewed_archive_becomes_open_and_applicable_with_review_identity(self):
        archive = _archive(self.client_obj, reviewed=True)
        archive.refresh_from_db()
        projection = legacy_projection(archive, datetime.date(2026, 4, 20))
        self.assertEqual(projection["status"], "open")
        self.assertEqual(projection["remaining_cents"], 50000)

        payment = _received(self.client_obj, self.account, 20000, "req-r9-2")
        apps = payments.apply_payment(
            payment, [{"invoice": archive, "amount_cents": 20000, "effective_date": datetime.date(2026, 4, 1)}],
            actor="owner",
        )
        self.assertEqual(len(apps), 1)
        self.assertEqual(apps[0].legacy_invoice_id, archive.pk)
        # Review identity/version is preserved on the target the application links
        # to, so a later export can attribute the application to a reviewed baseline.
        self.assertIsNotNone(apps[0].legacy_invoice.reviewed_at)
        self.assertEqual(apps[0].legacy_invoice.reviewer, "owner")

        data = build_receivables(datetime.date(2026, 4, 20))
        self.assertIn(archive.pk, {row["legacy"].pk for row in data["legacy_open"]})
        self.assertEqual(data["attention"]["legacy_open_count"], 1)
        self.assertEqual(data["attention"]["legacy_outstanding_cents"], 30000)
