"""M3 round-2 B7: legacy applications capture a frozen reviewed baseline.

Controlling documents: M3_005_TICKET.md behavior 2, R9 frozen review identity,
M0_CUTOVER_CONTRACT.md (a reviewed legacy baseline is never overwritten),
M0_ACCOUNTING_CONTRACT.md (an application is not a cash-basis revenue event).

A legacy application stores the exact reviewed baseline/version it was applied
against (reviewer, evidence, coverage, reviewed balance) plus a signature. A later
archive re-review/edit must not rewrite that application's historical identity, and
no pre-cutover cash event is inferred.
"""

import datetime

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import payments
from .models import (
    CorrectionCredit,
    FUNDING_KIND_DIRECT,
    ClientPayment,
    LegacyCoverage,
    LegacyInvoice,
    PaymentApplication,
    WorkWeek,
    WORK_WEEK_CONFIRMED,
)
from .payments import legacy_review_baseline
from .tests_m3_005 import _apply, _make_base, _received


class B7BaselineCaptureTest(TestCase):
    def setUp(self):
        self.client_obj, self.engagement, self.account = _make_base()
        self.legacy = LegacyInvoice.objects.create(
            client=self.client_obj, original_id="LEG-B7", number="",
            issue_date=datetime.date(2025, 9, 1), due_date=datetime.date(2025, 9, 16),
            original_total_cents=90000, known_balance_cents=50000,
            externally_settled=False, payment_history_unknown=True,
            evidence_source="Prior billing archive", evidence_label="reviewed_coverage",
            document_sha256="a" * 64,
            reviewed_at=timezone.now(), reviewer="owner",
        )
        week = WorkWeek.objects.create(
            engagement=self.engagement, service_start_date=datetime.date(2025, 9, 1),
            service_end_date=datetime.date(2025, 9, 5), baseline_hours=10,
            status=WORK_WEEK_CONFIRMED,
            confirmed_at=datetime.datetime(2025, 9, 6, tzinfo=datetime.timezone.utc),
        )
        LegacyCoverage.objects.create(
            legacy_invoice=self.legacy, week=week, original_invoice_id="LEG-B7",
            evidence_label="reviewed_coverage", is_reviewed=True, reviewer="owner",
            reviewed_at=self.legacy.reviewed_at,
        )

    def _apply_one(self, amount=50000, request_id="req-b7-a", on=datetime.date(2026, 4, 1)):
        payment = _received(self.client_obj, self.account, amount, request_id, on)
        return _apply(payment, self.legacy, amount, on)[0]

    def test_application_freezes_reviewed_baseline(self):
        signature, snapshot = legacy_review_baseline(self.legacy)
        app = self._apply_one()
        app.refresh_from_db()
        self.assertEqual(app.legacy_review_signature, signature)
        self.assertEqual(app.legacy_baseline["reviewer"], "owner")
        self.assertEqual(app.legacy_baseline["evidence_label"], "reviewed_coverage")
        self.assertEqual(app.legacy_baseline["known_balance_cents"], 50000)
        self.assertEqual(len(app.legacy_baseline["coverage"]), 1)
        self.assertTrue(app.legacy_baseline["coverage"][0]["is_reviewed"])

    def test_rereview_after_application_does_not_rewrite_history(self):
        app = self._apply_one()
        original_signature = app.legacy_review_signature
        # A later re-review/edit changes the archive's mutable review state.
        self.legacy.reviewer = "later-reviewer"
        self.legacy.evidence_label = "pdf_only"
        self.legacy.known_balance_cents = 40000
        self.legacy.reviewed_at = timezone.now() + datetime.timedelta(days=30)
        self.legacy.save(update_fields=["reviewer", "evidence_label", "known_balance_cents", "reviewed_at"])
        self.legacy.coverage.update(reviewer="later-reviewer", evidence_label="pdf_only")

        app.refresh_from_db()
        new_signature, _ = legacy_review_baseline(self.legacy)
        self.assertNotEqual(original_signature, new_signature)
        # The application keeps the baseline it was applied against.
        self.assertEqual(app.legacy_review_signature, original_signature)
        self.assertEqual(app.legacy_baseline["reviewer"], "owner")
        self.assertEqual(app.legacy_baseline["evidence_label"], "reviewed_coverage")
        self.assertEqual(app.legacy_baseline["known_balance_cents"], 50000)

    def test_no_pre_cutover_cash_event_inferred(self):
        app = self._apply_one()
        app.refresh_from_db()
        # Exactly one confirmed receipt already existed; nothing new invented.
        self.assertEqual(ClientPayment.objects.filter(client=self.client_obj).count(), 1)
        # The application stays a direct application, not a credit/receipt invention.
        self.assertEqual(app.funding_kind, FUNDING_KIND_DIRECT)
        self.assertIsNone(app.correction_credit_id)
        self.assertEqual(CorrectionCredit.objects.count(), 0)
        # No new legacy archive or invoice was created.
        self.assertEqual(LegacyInvoice.objects.count(), 1)


class B7RenderedHttpTest(TestCase):
    def setUp(self):
        self.client_obj, self.engagement, self.account = _make_base()
        self.user = User.objects.create_user("owner", "o@example.com", "test-password-12345")
        self.legacy = LegacyInvoice.objects.create(
            client=self.client_obj, original_id="LEG-B7H", number="",
            original_total_cents=90000, known_balance_cents=50000,
            evidence_source="Prior billing archive", evidence_label="reviewed_coverage",
            reviewed_at=timezone.now(), reviewer="owner",
        )
        payment = _received(self.client_obj, self.account, 50000, "req-b7-http", datetime.date(2026, 4, 1))
        self.app = _apply(payment, self.legacy, 50000, datetime.date(2026, 4, 1))[0]
        self.payment_id = payment.pk

    def test_detail_shows_frozen_baseline_after_rereview(self):
        # Re-review the archive with a different reviewer after application.
        self.legacy.reviewer = "later-reviewer"
        self.legacy.save(update_fields=["reviewer"])
        self.client.login(username="owner", password="test-password-12345")
        response = self.client.get(reverse("payment_detail", args=[self.payment_id]))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        # The rendered row preserves the baseline the application was made against.
        self.assertIn("Applied against reviewed baseline: owner", content)
        self.assertNotIn("reviewed baseline: later-reviewer", content)
