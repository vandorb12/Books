"""M3-005 tests: legacy balances and attention integration (L1-L5).

Controlling documents: M3_005_TICKET.md (behavior 1-5, acceptance L1-L5),
M3_ROADMAP.md, M3_IMPLEMENTATION_HANDOFF.md (legacy interfaces),
M0_CUTOVER_CONTRACT.md (reviewed legacy baseline never overwritten),
M0_ACCOUNTING_CONTRACT.md (no cash-basis revenue from an application; external
settlement is not derived Paid), V1_PORTABILITY.md (stable IDs/links).

Money is integer USD cents. No ledger posting, no CSV match, no fake opening
receipt, no renumbering. A reviewed known balance is a baseline, not evidence of
a dated cash event.
"""

import datetime

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import payments
from .corrections import record_retraction
from .finalize import finalize_invoice, mark_submitted
from .tests_clock import start_pinned_book_clock
from .invoices import add_allocation, create_draft
from .models import (
    APPLICATION_REVERSED,
    Business,
    Client,
    EffectiveRate,
    Engagement,
    FinancialAccount,
    Invoice,
    LegacyInvoice,
    PaymentApplication,
    Service,
    WorkWeek,
    WORK_WEEK_CONFIRMED,
)
from .payments import PaymentServiceError
from .receivables import build_receivables, legacy_projection


def _make_base():
    Business.objects.get_or_create(name="Test Co")
    client = Client.objects.create(name="Acme Corp")
    service = Service.objects.create(name="IT Support")
    engagement = Engagement.objects.create(
        client=client, service=service, description="IT Support Retainer",
        expected_weekly_hours=10,
    )
    EffectiveRate.objects.create(
        engagement=engagement, effective_from=datetime.date(2026, 1, 1), hourly_cents=10000
    )
    account = FinancialAccount.objects.create(name="Business Checking", account_type="bank", ownership="business")
    return client, engagement, account


def _make_confirmed_week(engagement, start, hours=10):
    return WorkWeek.objects.create(
        engagement=engagement, service_start_date=start,
        service_end_date=start + datetime.timedelta(days=4),
        baseline_hours=hours, status=WORK_WEEK_CONFIRMED,
        confirmed_at=datetime.datetime(2026, 3, 1, 12, 0, tzinfo=datetime.timezone.utc),
    )


def _finalize(client, engagement, week_start, due_date):
    week = _make_confirmed_week(engagement, week_start)
    draft = create_draft(client)
    add_allocation(draft, week)
    return finalize_invoice(draft, due_date)


def _owner():
    return User.objects.create_user("owner", "o@example.com", "test-password-12345")


def _received(client, account, amount_cents, request_id, received_on):
    payment = payments.record_payment(client, amount_cents, request_id=request_id)
    return payments.confirm_payment(payment, received_on, account, actor="owner")


def _apply(payment, target, amount_cents, effective_date):
    return payments.apply_payment(
        payment, [{"invoice": target, "amount_cents": amount_cents, "effective_date": effective_date}], actor="owner"
    )


class L1_LegacyCommonApplicationTest(TestCase):
    """L1: a reviewed legacy archive with a $500 known open balance accepts
    evidenced $200 then $300 through the common application service. Balance
    $300 then $0; no new invoice number and no invented pre-cutover payment."""

    def setUp(self):
        self.client_obj, self.engagement, self.account = _make_base()
        self.legacy = LegacyInvoice.objects.create(
            client=self.client_obj, original_id="LEG-201", number="",
            issue_date=datetime.date(2025, 9, 1), due_date=datetime.date(2025, 9, 16),
            original_total_cents=90000, known_balance_cents=50000,
            externally_settled=False, payment_history_unknown=True,
            evidence_source="Prior billing archive", evidence_label="pdf_only",
            reviewed_at=timezone.now(), reviewer="owner",
        )

    def test_partial_then_covered(self):
        first = _received(self.client_obj, self.account, 20000, "req-l1-a", datetime.date(2026, 4, 1))
        _apply(first, self.legacy, 20000, datetime.date(2026, 4, 1))
        projection = legacy_projection(self.legacy, datetime.date(2026, 4, 20))
        self.assertEqual(projection["applied_cents"], 20000)
        self.assertEqual(projection["remaining_cents"], 30000)
        self.assertEqual(projection["status"], "open")

        second = _received(self.client_obj, self.account, 30000, "req-l1-b", datetime.date(2026, 4, 10))
        _apply(second, self.legacy, 30000, datetime.date(2026, 4, 10))
        projection = legacy_projection(self.legacy, datetime.date(2026, 4, 20))
        self.assertEqual(projection["applied_cents"], 50000)
        self.assertEqual(projection["remaining_cents"], 0)
        self.assertEqual(projection["status"], "covered")

    def test_baseline_preserved_no_invented_history(self):
        payment = _received(self.client_obj, self.account, 50000, "req-l1-c", datetime.date(2026, 4, 1))
        _apply(payment, self.legacy, 50000, datetime.date(2026, 4, 1))
        self.legacy.refresh_from_db()
        # Reviewed baseline is never overwritten and original total is preserved.
        self.assertEqual(self.legacy.known_balance_cents, 50000)
        self.assertEqual(self.legacy.original_total_cents, 90000)
        # No new invoice number and no invented pre-cutover invoice/receipt.
        self.assertEqual(Invoice.objects.count(), 0)
        self.assertEqual(self.legacy.number, "")
        # Exactly the confirmed application we created; nothing invented.
        self.assertEqual(PaymentApplication.objects.filter(legacy_invoice=self.legacy).count(), 1)


class L2_ReconstructionGapsTest(TestCase):
    """L2: an externally settled archive with unknown dates stays separately
    labeled and never becomes derived Paid; an unknown balance blocks allocation."""

    def setUp(self):
        self.client_obj, self.engagement, self.account = _make_base()

    def _externally_settled(self):
        return LegacyInvoice.objects.create(
            client=self.client_obj, original_id="OLD-118", number="2025-118",
            issue_date=datetime.date(2025, 11, 3), due_date=datetime.date(2025, 11, 18),
            original_total_cents=250000, known_balance_cents=0,
            externally_settled=True, payment_history_unknown=True,
            evidence_source="Prior billing archive", reviewed_at=timezone.now(), reviewer="owner",
        )

    def _unknown_balance(self):
        return LegacyInvoice.objects.create(
            client=self.client_obj, original_id="OLD-140", number="2025-140",
            issue_date=datetime.date(2025, 12, 3),
            original_total_cents=120000, known_balance_cents=None,
            externally_settled=False, payment_history_unknown=True,
            evidence_source="Prior billing archive", reviewed_at=timezone.now(), reviewer="owner",
        )

    def test_externally_settled_blocks_ordinary_application(self):
        archive = self._externally_settled()
        payment = _received(self.client_obj, self.account, 10000, "req-l2-a", datetime.date(2026, 4, 1))
        with self.assertRaises(PaymentServiceError):
            _apply(payment, archive, 10000, datetime.date(2026, 4, 1))
        self.assertEqual(PaymentApplication.objects.filter(legacy_invoice=archive).count(), 0)

    def test_unknown_balance_blocks_allocation(self):
        archive = self._unknown_balance()
        payment = _received(self.client_obj, self.account, 10000, "req-l2-b", datetime.date(2026, 4, 1))
        with self.assertRaises(PaymentServiceError):
            _apply(payment, archive, 10000, datetime.date(2026, 4, 1))
        self.assertEqual(PaymentApplication.objects.filter(legacy_invoice=archive).count(), 0)

    def test_reconstruction_gap_not_paid_not_aged(self):
        settled = self._externally_settled()
        unknown = self._unknown_balance()
        data = build_receivables(datetime.date(2026, 4, 20))
        reconstruction_ids = {row["legacy"].pk for row in data["legacy_reconstruction"]}
        self.assertIn(settled.pk, reconstruction_ids)
        self.assertIn(unknown.pk, reconstruction_ids)
        # Not counted as ordinary open legacy receivables.
        self.assertNotIn(settled.pk, {row["legacy"].pk for row in data["legacy_open"]})
        self.assertNotIn(unknown.pk, {row["legacy"].pk for row in data["legacy_open"]})
        # Not aged with ordinary open invoices and not derived Paid.
        for rows in data["aging_groups"].values():
            self.assertNotIn(settled.number, [p["invoice"].number for p in rows])
        self.assertEqual(data["attention"]["legacy_reconstruction_count"], 2)
        self.assertEqual(data["attention"]["legacy_open_count"], 0)


class L3_EvidenceReviewAndPreservationTest(TestCase):
    """L3: later matching evidence is flagged for review with stable IDs and no
    new event is assumed; reversing an application preserves the original and
    restores the reviewed baseline."""

    def setUp(self):
        self.client_obj, self.engagement, self.account = _make_base()
        self.legacy = LegacyInvoice.objects.create(
            client=self.client_obj, original_id="LEG-201", number="",
            issue_date=datetime.date(2025, 9, 1),
            original_total_cents=90000, known_balance_cents=50000,
            externally_settled=False, payment_history_unknown=True,
            evidence_source="Prior billing archive", reviewed_at=timezone.now(), reviewer="owner",
        )

    def test_duplicate_candidate_flagged_not_applied(self):
        first = _received(self.client_obj, self.account, 20000, "req-l3-a", datetime.date(2026, 4, 1))
        _apply(first, self.legacy, 20000, datetime.date(2026, 4, 1))
        # Same client/amount/date on a different request is a duplicate candidate.
        candidate = payments.record_payment(self.client_obj, 20000, request_id="req-l3-b")
        payments.confirm_payment(candidate, datetime.date(2026, 4, 1), self.account, actor="owner")
        candidate.refresh_from_db()
        first.refresh_from_db()
        self.assertTrue(candidate.duplicate_of_id == first.pk or candidate.needs_review)
        # A duplicate candidate is never auto-applied to the legacy archive.
        self.assertEqual(PaymentApplication.objects.filter(legacy_invoice=self.legacy).count(), 1)

    def test_reverse_preserves_original_and_baseline(self):
        payment = _received(self.client_obj, self.account, 30000, "req-l3-c", datetime.date(2026, 4, 1))
        application = _apply(payment, self.legacy, 30000, datetime.date(2026, 4, 1))[0]
        self.assertEqual(legacy_projection(self.legacy, datetime.date(2026, 4, 20))["remaining_cents"], 20000)
        payments.reverse_application(application, "Evidence re-examined", actor="owner")
        application.refresh_from_db()
        # Original application record preserved (status reversed), baseline intact.
        self.assertEqual(application.status, APPLICATION_REVERSED)
        self.legacy.refresh_from_db()
        self.assertEqual(self.legacy.known_balance_cents, 50000)
        projection = legacy_projection(self.legacy, datetime.date(2026, 4, 20))
        self.assertEqual(projection["applied_cents"], 0)
        self.assertEqual(projection["remaining_cents"], 50000)


class L1b_GuidedLegacyApplyTest(TestCase):
    """Guided owner path: a received payment's apply page offers the reviewed
    legacy archive, applies an evidenced amount, and the legacy detail shows the
    derived remaining without touching the reviewed baseline."""

    def setUp(self):
        self.client_obj, self.engagement, self.account = _make_base()
        self.legacy = LegacyInvoice.objects.create(
            client=self.client_obj, original_id="LEG-201", number="",
            issue_date=datetime.date(2025, 9, 1),
            original_total_cents=90000, known_balance_cents=50000,
            externally_settled=False, payment_history_unknown=True,
            evidence_source="Prior billing archive", reviewed_at=timezone.now(), reviewer="owner",
        )
        _owner()
        self.client.login(username="owner", password="test-password-12345")

    def test_apply_page_offers_legacy_and_applies(self):
        payment = _received(self.client_obj, self.account, 20000, "req-l1-http", datetime.date(2026, 4, 1))
        apply_page = self.client.get(reverse("payment_apply", args=[payment.pk]))
        self.assertContains(apply_page, "LEG-201")
        self.assertContains(apply_page, "legacy archive")
        response = self.client.post(
            reverse("payment_apply", args=[payment.pk]),
            {"effective_date": "2026-04-01", f"apply_legacy_{self.legacy.pk}": "200.00"},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        projection = legacy_projection(self.legacy, datetime.date(2026, 4, 20))
        self.assertEqual(projection["applied_cents"], 20000)
        self.assertEqual(projection["remaining_cents"], 30000)
        detail = self.client.get(reverse("legacy_detail", args=[self.legacy.pk]))
        self.assertContains(detail, "Derived remaining")
        self.assertContains(detail, "300.00")
        self.legacy.refresh_from_db()
        self.assertEqual(self.legacy.known_balance_cents, 50000)


class L4_OverviewCountsTest(TestCase):
    """L4: overview counts match source projections; a $4,000 submitted invoice,
    an unsent past-due invoice, a retracted historical invoice and a legacy
    archive land in the correct queues without double-counting historical totals."""

    def setUp(self):
        self.client_obj, self.engagement, self.account = _make_base()
        start_pinned_book_clock(self)
        # $4,000 submitted invoice (40 hours @ $100).
        self.submitted = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17))
        self.submitted.frozen_total_cents = 400000
        self.submitted.save(update_fields=["frozen_total_cents"])
        mark_submitted(self.submitted, "BILL-L4")
        # Unsent (awaiting submission) past-due invoice.
        self.unsent = _finalize(self.client_obj, self.engagement, datetime.date(2026, 2, 2), datetime.date(2026, 2, 17))
        # Retracted historical invoice (submitted, then externally retracted).
        self.historical = _finalize(self.client_obj, self.engagement, datetime.date(2026, 1, 5), datetime.date(2026, 1, 20))
        mark_submitted(self.historical, "BILL-L4H")
        record_retraction(self.historical, datetime.datetime(2026, 1, 25, 12, 0, tzinfo=datetime.timezone.utc), "Mistakenly finalized")
        # Legacy open archive.
        self.legacy = LegacyInvoice.objects.create(
            client=self.client_obj, original_id="LEG-330", number="",
            issue_date=datetime.date(2025, 8, 1), due_date=datetime.date(2025, 8, 16),
            original_total_cents=50000, known_balance_cents=50000,
            externally_settled=False, payment_history_unknown=True,
            evidence_source="Prior billing archive", reviewed_at=timezone.now(), reviewer="owner",
        )

    def test_queues_and_no_double_count(self):
        data = build_receivables(datetime.date(2026, 4, 20))
        attention = data["attention"]
        # Only the submitted open invoice counts toward ordinary outstanding.
        self.assertEqual(attention["open_count"], 1)
        self.assertEqual(attention["outstanding_cents"], 400000)
        # Awaiting-submission stays separate and is not aged as overdue open.
        self.assertEqual(attention["awaiting_count"], 1)
        self.assertIn(self.unsent.pk, {p["invoice"].pk for p in data["awaiting_submission"]})
        self.assertNotIn(self.unsent.pk, {p["invoice"].pk for p in data["open_submitted"]})
        # Historical/retracted totals do not inflate active balances.
        self.assertIn(self.historical.pk, {row["invoice"].pk for row in data["historical"]})
        self.assertNotIn(self.historical.pk, {p["invoice"].pk for p in data["open_submitted"]})
        # Legacy tracked in its own queue, never mixed into invoice outstanding.
        self.assertEqual(attention["legacy_open_count"], 1)
        self.assertEqual(attention["legacy_outstanding_cents"], 50000)
        # Aging only contains the submitted invoice.
        aged_ids = {p["invoice"].pk for rows in data["aging_groups"].values() for p in rows}
        self.assertEqual(aged_ids, {self.submitted.pk})


class L5_AccessAndReadOnlyTest(TestCase):
    """L5: anonymous access denied; repeated page views mutate nothing; M2
    unbilled/PDF/receipt-package links remain working."""

    def setUp(self):
        self.client_obj, self.engagement, self.account = _make_base()
        self.legacy = LegacyInvoice.objects.create(
            client=self.client_obj, original_id="LEG-400", number="",
            issue_date=datetime.date(2025, 7, 1),
            original_total_cents=30000, known_balance_cents=30000,
            externally_settled=False, payment_history_unknown=True,
            evidence_source="Prior billing archive", reviewed_at=timezone.now(), reviewer="owner",
        )
        _make_confirmed_week(self.engagement, datetime.date(2026, 5, 4))

    def test_anonymous_denied(self):
        response = self.client.get(reverse("receivables"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])

    def test_repeated_views_are_read_only(self):
        _owner()
        self.client.login(username="owner", password="test-password-12345")
        before = {
            "payments": Invoice.objects.count(),
            "apps": PaymentApplication.objects.count(),
            "legacy_balance": self.legacy.known_balance_cents,
        }
        for _ in range(3):
            receivables = self.client.get(reverse("receivables"))
            detail = self.client.get(reverse("legacy_detail", args=[self.legacy.pk]))
            self.assertEqual(receivables.status_code, 200)
            self.assertEqual(detail.status_code, 200)
        self.legacy.refresh_from_db()
        self.assertEqual(Invoice.objects.count(), before["payments"])
        self.assertEqual(PaymentApplication.objects.count(), before["apps"])
        self.assertEqual(self.legacy.known_balance_cents, before["legacy_balance"])

    def test_m2_unbilled_link_remains(self):
        _owner()
        self.client.login(username="owner", password="test-password-12345")
        response = self.client.get(reverse("receivables"))
        self.assertContains(response, reverse("workweek_unbilled_list"))
        data = build_receivables(timezone.localdate())
        self.assertEqual(data["attention"]["unbilled_count"], 1)
