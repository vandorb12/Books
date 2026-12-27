"""M3-001 tests: Receivables visibility (R1, R3, R4, R5 + aging/projection).

Controlling documents: M3_001_TICKET.md (synthetic acceptance R1–R5),
M3_ROADMAP.md (DEC-M3-QUEUE-001), M0_INVOICE_CONTRACT.md (lifecycle separate
from payment status), M0_ACCEPTANCE.md A-01/A-02/A-14/A-17.

R2 (payment-driven Partially Paid / Paid transitions) is an M3-002 dependency
and is deliberately NOT claimed here; M3-001 must instead prove the derived
zero-applied projection and the absence of any writable paid flag.
"""

import datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .invoices import add_allocation, create_draft
from .finalize import finalize_invoice, mark_submitted
from .tests_clock import start_pinned_book_clock
from .models import (
    Business,
    Client,
    EffectiveRate,
    Engagement,
    Invoice,
    InvoiceNumberReservation,
    InvoicePDF,
    LegacyInvoice,
    Service,
    WorkWeek,
    WORK_WEEK_CONFIRMED,
)
from .receivables import (
    AGING_1_30,
    AGING_31_60,
    AGING_61_90,
    AGING_91_PLUS,
    AGING_CURRENT,
    PAYMENT_STATUS_PAID,
    PAYMENT_STATUS_PARTIAL,
    PAYMENT_STATUS_UNPAID,
    aging_bucket,
    build_receivables,
    invoice_projection,
)


def _make_base():
    business = Business.objects.create(name="Test Co")
    client = Client.objects.create(name="Acme Corp")
    service = Service.objects.create(name="IT Support")
    engagement = Engagement.objects.create(
        client=client, service=service,
        description="IT Support Retainer", expected_weekly_hours=Decimal("40"),
    )
    rate = EffectiveRate.objects.create(
        engagement=engagement,
        effective_from=datetime.date(2026, 1, 1),
        hourly_cents=10000,
    )
    return business, client, service, engagement, rate


def _make_confirmed_week(engagement, start, hours=Decimal("40")):
    return WorkWeek.objects.create(
        engagement=engagement,
        service_start_date=start,
        service_end_date=start + datetime.timedelta(days=4),
        baseline_hours=hours,
        status=WORK_WEEK_CONFIRMED,
        confirmed_at=datetime.datetime(2026, 3, 1, 12, 0, tzinfo=datetime.timezone.utc),
    )


def _make_owner():
    return User.objects.create_user("owner", "o@example.com", "test-password-12345")


def _finalize_invoice(client, engagement, week_start, due_date):
    week = _make_confirmed_week(engagement, week_start)
    draft = create_draft(client)
    add_allocation(draft, week)
    return finalize_invoice(draft, due_date)


class AgingBucketTest(TestCase):
    """Proposed aging boundaries: current, 1–30, 31–60, 61–90, 91+."""

    def test_bucket_boundaries(self):
        self.assertEqual(aging_bucket(0), AGING_CURRENT)
        self.assertEqual(aging_bucket(-3), AGING_CURRENT)
        self.assertEqual(aging_bucket(1), AGING_1_30)
        self.assertEqual(aging_bucket(30), AGING_1_30)
        self.assertEqual(aging_bucket(31), AGING_31_60)
        self.assertEqual(aging_bucket(60), AGING_31_60)
        self.assertEqual(aging_bucket(61), AGING_61_90)
        self.assertEqual(aging_bucket(90), AGING_61_90)
        self.assertEqual(aging_bucket(91), AGING_91_PLUS)
        self.assertEqual(aging_bucket(400), AGING_91_PLUS)


class ProjectionServiceTest(TestCase):
    """R2 dependency, recorded not claimed: with no payment model the
    projection shows zero applied and the full amount outstanding, derived —
    there is no writable paid flag and no fabricated payment state."""

    def setUp(self):
        self.business, self.acme, self.service, self.engagement, self.rate = _make_base()

    def test_unpaid_projection_before_m3_002(self):
        invoice = _finalize_invoice(
            self.acme, self.engagement, datetime.date(2026, 3, 2),
            datetime.date(2026, 3, 17),
        )
        projection = invoice_projection(invoice, datetime.date(2026, 3, 10))
        self.assertEqual(projection["total_cents"], 400000)
        self.assertEqual(projection["applied_cents"], 0)
        self.assertEqual(projection["balance_cents"], 400000)
        self.assertEqual(projection["payment_status"], PAYMENT_STATUS_UNPAID)
        self.assertFalse(projection["is_overdue"])
        self.assertEqual(projection["aging_bucket"], AGING_CURRENT)
        # The lifecycle status is not a payment flag.
        self.assertEqual(invoice.status, "finalized")
        self.assertFalse(hasattr(invoice, "paid"))

    def test_issued_total_does_not_reprice_when_source_work_changes(self):
        """The projection uses the frozen issued snapshot. Editing the source
        week's own hours changes the work record, not the issued invoice
        amount; the guided correction path is the only way to reissue."""
        invoice = _finalize_invoice(
            self.acme, self.engagement, datetime.date(2026, 3, 2),
            datetime.date(2026, 3, 17),
        )
        week = invoice.allocations.first().work_week
        week.baseline_hours = Decimal("10")
        week.save()
        week.refresh_from_db()
        invoice.refresh_from_db()
        projection = invoice_projection(invoice, datetime.date(2026, 3, 10))
        self.assertEqual(projection["total_cents"], 400000)  # frozen $4,000
        self.assertEqual(invoice.frozen_total_cents, 400000)
        self.assertEqual(week.effective_hours, Decimal("10"))  # source record changed
        self.assertEqual(invoice.pdf_versions.first().snapshot["total_cents"], 400000)

    def test_status_labels_are_derived_from_applications(self):
        # No payments exist in M3-001, so Paid/Partial never appear.
        invoice = _finalize_invoice(
            self.acme, self.engagement, datetime.date(2026, 3, 2),
            datetime.date(2026, 3, 17),
        )
        data = build_receivables(datetime.date(2026, 3, 10))
        self.assertEqual(data["paid"], [])
        statuses = {p["payment_status"] for p in data["open_submitted"] + data["awaiting_submission"]}
        self.assertEqual(statuses, {PAYMENT_STATUS_UNPAID})
        self.assertNotIn(PAYMENT_STATUS_PAID, statuses)
        self.assertNotIn(PAYMENT_STATUS_PARTIAL, statuses)


class R1_AwaitingSubmissionTest(TestCase):
    """R1: finalized unsent invoice with a past due date is Awaiting
    submission with a due-date warning, never submitted-overdue. After M2
    submission it becomes open submitted and overdue as of today."""

    def setUp(self):
        self.business, self.acme, self.service, self.engagement, self.rate = _make_base()
        self.owner = _make_owner()
        self.client.login(username="owner", password="test-password-12345")

    def test_awaiting_with_past_due_warning_not_overdue(self):
        today = timezone.localdate()
        invoice = _finalize_invoice(
            self.acme, self.engagement, datetime.date(2026, 3, 2),
            today - datetime.timedelta(days=1),
        )
        response = self.client.get(reverse("receivables"))
        self.assertEqual(response.status_code, 200)
        data = build_receivables(today)
        awaiting_numbers = [p["invoice"].number for p in data["awaiting_submission"]]
        open_numbers = [p["invoice"].number for p in data["open_submitted"]]
        self.assertIn(invoice.number, awaiting_numbers)
        self.assertNotIn(invoice.number, open_numbers)

        projection = next(p for p in data["awaiting_submission"] if p["invoice"].number == invoice.number)
        self.assertTrue(projection["due_date_passed"])
        self.assertFalse(projection["is_overdue"])
        self.assertEqual(projection["days_past_due"], 0)

        content = response.content.decode()
        self.assertIn(invoice.number, content)
        self.assertIn("due date passed", content)
        self.assertNotIn("days past due", content)

    def test_after_submission_it_is_open_and_overdue(self):
        today = timezone.localdate()
        invoice = _finalize_invoice(
            self.acme, self.engagement, datetime.date(2026, 3, 2),
            today - datetime.timedelta(days=1),
        )
        mark_submitted(invoice, "BILL-1")
        data = build_receivables(today)
        awaiting_numbers = [p["invoice"].number for p in data["awaiting_submission"]]
        self.assertNotIn(invoice.number, awaiting_numbers)
        self.assertIn(invoice.number, [p["invoice"].number for p in data["open_submitted"]])
        bucketed = data["aging_groups"][AGING_1_30]
        self.assertIn(invoice.number, [p["invoice"].number for p in bucketed])

        response = self.client.get(reverse("receivables"))
        content = response.content.decode()
        self.assertIn("1 days past due", content)
        # No payment or revenue is fabricated by viewing it.
        self.assertEqual(InvoicePDF.objects.count(), 1)
        self.assertEqual(InvoiceNumberReservation.objects.filter(status="consumed").count(), 1)

    def test_as_of_date_controls_aging(self):
        invoice = _finalize_invoice(
            self.acme, self.engagement, datetime.date(2026, 3, 2),
            datetime.date(2026, 3, 17),
        )
        mark_submitted(invoice, "BILL-2")
        on_due_day = build_receivables(datetime.date(2026, 3, 17))
        self.assertEqual(on_due_day["attention"]["overdue_count"], 0)
        self.assertIn(invoice.number, [p["invoice"].number for p in on_due_day["aging_groups"][AGING_CURRENT]])
        later = build_receivables(datetime.date(2026, 5, 20))  # 64 days past due
        self.assertIn(invoice.number, [p["invoice"].number for p in later["aging_groups"][AGING_61_90]])

        response = self.client.get(reverse("receivables"), {"as_of": "2026-05-20"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["as_of"], datetime.date(2026, 5, 20))
        bad = self.client.get(reverse("receivables"), {"as_of": "not-a-date"})
        self.assertEqual(bad.status_code, 200)
        self.assertEqual(bad.context["as_of"], timezone.localdate())


class R3_HistoricalAndReplacementTest(TestCase):
    """R3: retract an unpaid submitted invoice through M2 and issue a linked
    replacement. The old amount is historical and absent from active A/R;
    only the replacement becomes current once submitted. Number and PDF
    links survive."""

    def setUp(self):
        self.business, self.acme, self.service, self.engagement, self.rate = _make_base()
        self.owner = _make_owner()
        self.client.login(username="owner", password="test-password-12345")
        start_pinned_book_clock(self)

    def test_replaced_original_leaves_active_receivables(self):
        from .corrections import create_replacement, record_retraction

        invoice = _finalize_invoice(
            self.acme, self.engagement, datetime.date(2026, 3, 2),
            datetime.date(2026, 3, 17),
        )
        mark_submitted(invoice, "BILL-3")
        self.client.get(reverse("receivables"))

        record_retraction(invoice, datetime.datetime(2026, 3, 20, 12, 0, tzinfo=datetime.timezone.utc), "EXT-9")
        replacement = create_replacement(invoice, datetime.date(2026, 3, 20))

        as_of = datetime.date(2026, 3, 25)
        data = build_receivables(as_of)
        open_numbers = [p["invoice"].number for p in data["open_submitted"]]
        self.assertNotIn(invoice.number, open_numbers)
        self.assertNotIn(invoice.number, [p["invoice"].number for p in data["awaiting_submission"]])
        self.assertNotIn(invoice.number, [p["invoice"].number for p in data["paid"]])

        historical = {row["invoice"].pk: row for row in data["historical"]}
        self.assertIn(invoice.pk, historical)
        self.assertEqual(historical[invoice.pk]["kind"], "Replaced (historical)")
        self.assertEqual(historical[invoice.pk]["total_cents"], 400000)  # amount stays inspectable
        self.assertIn(replacement.pk, historical)
        self.assertEqual(historical[replacement.pk]["kind"], "Replacement draft in progress")

        # Number and PDF links survive on the historical original.
        invoice.refresh_from_db()
        self.assertTrue(invoice.number)
        self.assertTrue(invoice.pdf_versions.filter(is_current=False).exists()
                        or invoice.pdf_versions.exists())
        self.assertEqual(invoice.superseded_by_id, replacement.pk)

        response = self.client.get(reverse("receivables"))
        content = response.content.decode()
        self.assertIn(invoice.number, content)  # still searchable
        self.assertIn("Replaced (historical)", content)

        # Once the replacement is submitted it becomes the active invoice.
        replacement_week = replacement.allocations.first().work_week
        replacement_draft = replacement
        replacement_draft.status = "draft"  # already draft; finalize directly
        finalized_replacement = finalize_invoice(replacement_draft, datetime.date(2026, 4, 10))
        mark_submitted(finalized_replacement, "BILL-4")
        data2 = build_receivables(datetime.date(2026, 4, 15))
        open_numbers2 = [p["invoice"].number for p in data2["open_submitted"]]
        self.assertIn(finalized_replacement.number, open_numbers2)
        self.assertNotIn(invoice.number, open_numbers2)
        self.assertNotIn(finalized_replacement.number,
                         [row["invoice"].number for row in data2["historical"]])

    def test_retracted_before_replacement_leaves_active_receivables(self):
        """RECOVERY_HANDOFF review item 1: a submitted invoice whose external
        retraction is recorded but whose linked replacement has not yet been
        created (superseded_by still empty) must leave active A/R immediately
        and appear as historical 'Retracted (awaiting replacement)'."""
        from .corrections import record_retraction
        from .receivables import is_active_receivable

        invoice = _finalize_invoice(
            self.acme, self.engagement, datetime.date(2026, 3, 2),
            datetime.date(2026, 3, 17),
        )
        mark_submitted(invoice, "BILL-3B")
        invoice.refresh_from_db()
        self.assertTrue(is_active_receivable(invoice))  # active before retraction

        record_retraction(
            invoice, datetime.datetime(2026, 3, 20, 12, 0, tzinfo=datetime.timezone.utc), "EXT-9B"
        )
        invoice.refresh_from_db()
        self.assertIsNotNone(invoice.retracted_at)
        self.assertIsNone(invoice.superseded_by_id)  # intermediate state
        self.assertFalse(is_active_receivable(invoice))  # must be excluded now

        data = build_receivables(datetime.date(2026, 3, 25))
        self.assertNotIn(invoice.number, [p["invoice"].number for p in data["open_submitted"]])
        self.assertNotIn(invoice.number, [p["invoice"].number for p in data["awaiting_submission"]])
        kinds = {row["invoice"].pk: row["kind"] for row in data["historical"]}
        self.assertEqual(kinds[invoice.pk], "Retracted (awaiting replacement)")

    def test_voided_invoice_is_historical_not_open(self):
        from .corrections import void_invoice

        invoice = _finalize_invoice(
            self.acme, self.engagement, datetime.date(2026, 3, 2),
            datetime.date(2026, 3, 17),
        )
        void_invoice(invoice, "Duplicate of a prior invoice")
        data = build_receivables(datetime.date(2026, 3, 20))
        self.assertNotIn(invoice.number, [p["invoice"].number for p in data["open_submitted"]])
        kinds = {row["invoice"].pk: row["kind"] for row in data["historical"]}
        self.assertEqual(kinds[invoice.pk], "Void")


class R4_LegacyReconstructionTest(TestCase):
    """R4: an externally settled legacy archive with unknown receipt dates is
    in the reconstruction view, not ordinary Paid or overdue aging."""

    def setUp(self):
        self.business, self.acme, self.service, self.engagement, self.rate = _make_base()
        self.owner = _make_owner()
        self.client.login(username="owner", password="test-password-12345")

    def _make_legacy(self):
        return LegacyInvoice.objects.create(
            client=self.acme, original_id="OLD-118", number="2025-118",
            issue_date=datetime.date(2025, 11, 3),
            due_date=datetime.date(2025, 11, 18),
            original_total_cents=250000, known_balance_cents=0,
            externally_settled=True, payment_history_unknown=True,
            evidence_source="Prior billing archive",
            reviewed_at=timezone.now(), reviewer="owner",
        )

    def test_legacy_is_separate_from_paid_and_aging(self):
        archive = self._make_legacy()
        open_invoice = _finalize_invoice(
            self.acme, self.engagement, datetime.date(2026, 3, 2),
            datetime.date(2026, 2, 1),
        )
        mark_submitted(open_invoice, "BILL-5")

        data = build_receivables(datetime.date(2026, 3, 20))
        legacy_pks = [row["legacy"].pk for row in data["legacy"]]
        self.assertIn(archive.pk, legacy_pks)
        # Legacy archives are a different record type: no Invoice projection
        # may carry their number, and their own pk never enters the sections.
        legacy_number = archive.number
        self.assertNotIn(legacy_number, [p["invoice"].number for p in data["paid"]])
        self.assertNotIn(legacy_number, [p["invoice"].number for p in data["open_submitted"]])
        self.assertNotIn(legacy_number, [p["invoice"].number for p in data["awaiting_submission"]])
        for rows in data["aging_groups"].values():
            self.assertNotIn(legacy_number, [p["invoice"].number for p in rows])
        self.assertNotIn(legacy_number, [row["invoice"].number for row in data["historical"]])
        self.assertEqual(Invoice.objects.filter(pk=archive.pk, number=legacy_number).exists(), False)
        # The ordinary open invoice is aged; the legacy archive is not.
        self.assertEqual(data["attention"]["overdue_count"], 1)

        response = self.client.get(reverse("receivables"))
        content = response.content.decode()
        self.assertIn("2025-118", content)
        self.assertIn("Externally settled — payment history pending", content)


class R5_AccessAndNoMutationTest(TestCase):
    """R5: anonymous access is denied; repeated page loads do not mutate
    invoice, work, receipt or ledger tables; the M2 unbilled link reaches
    the existing queue."""

    def setUp(self):
        self.business, self.acme, self.service, self.engagement, self.rate = _make_base()
        self.owner = _make_owner()
        self.week = _make_confirmed_week(self.engagement, datetime.date(2026, 3, 2))
        invoice = _finalize_invoice(
            self.acme, self.engagement, datetime.date(2026, 3, 9),
            datetime.date(2026, 3, 24),
        )
        mark_submitted(invoice, "BILL-6")

    def test_anonymous_is_denied(self):
        response = self.client.get(reverse("receivables"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response.url)
        self.assertIn(reverse("receivables"), response.url)

    def test_repeated_loads_do_not_mutate(self):
        self.client.login(username="owner", password="test-password-12345")
        before = {
            "invoices": Invoice.objects.count(),
            "weeks": WorkWeek.objects.count(),
            "pdfs": InvoicePDF.objects.count(),
            "reservations": InvoiceNumberReservation.objects.count(),
            "legacy": LegacyInvoice.objects.count(),
            "week_status": sorted(WorkWeek.objects.values_list("status", flat=True)),
            "invoice_status": sorted(Invoice.objects.values_list("status", flat=True)),
        }
        for _ in range(3):
            response = self.client.get(reverse("receivables"))
            self.assertEqual(response.status_code, 200)
        after = {
            "invoices": Invoice.objects.count(),
            "weeks": WorkWeek.objects.count(),
            "pdfs": InvoicePDF.objects.count(),
            "reservations": InvoiceNumberReservation.objects.count(),
            "legacy": LegacyInvoice.objects.count(),
            "week_status": sorted(WorkWeek.objects.values_list("status", flat=True)),
            "invoice_status": sorted(Invoice.objects.values_list("status", flat=True)),
        }
        self.assertEqual(before, after)

    def test_only_get_is_accepted(self):
        self.client.login(username="owner", password="test-password-12345")
        response = self.client.post(reverse("receivables"))
        self.assertEqual(response.status_code, 405)

    def test_unbilled_link_reaches_existing_queue(self):
        self.client.login(username="owner", password="test-password-12345")
        response = self.client.get(reverse("receivables"))
        content = response.content.decode()
        self.assertIn(reverse("workweek_unbilled_list"), content)
        data = build_receivables(timezone.localdate())
        self.assertEqual(data["attention"]["unbilled_count"], 1)
        queue = self.client.get(reverse("workweek_unbilled_list"))
        self.assertEqual(queue.status_code, 200)
