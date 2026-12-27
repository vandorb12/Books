"""Owner-facing timezone behavior — third-round follow-up F3.

Storage remains canonical UTC; naive form input is interpreted in the
owner-approved display zone (America/Los_Angeles); invoice detail screens
render datetimes back in that same zone. The DST pair below pins identical
wall-clock inputs on opposite sides of the year's transitions: they must
store exactly one hour apart in canonical UTC.

All data is synthetic; PDFs land under a temporary DATA_DIR override.
"""
import datetime as dt
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from core.tests_m2_006 import _make_base, _make_confirmed_week, _make_owner
from core.invoices import create_draft, add_allocation
from core.finalize import finalize_invoice, mark_submitted
from core.tests_clock import pinned_book_clock
from core.models import Invoice


class RetractionTimezoneTest(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="m2-tz-")
        self.addCleanup(self.tmp.cleanup)
        settings = override_settings(DATA_DIR=Path(self.tmp.name))
        settings.enable()
        self.addCleanup(settings.disable)
        self.business, self.customer, _, self.engagement, self.rate = _make_base()
        self.owner = _make_owner()
        self.client.force_login(self.owner)
        self.week_a = _make_confirmed_week(self.engagement, dt.date(2026, 3, 2))
        self.week_b = _make_confirmed_week(self.engagement, dt.date(2026, 3, 9))

    def issued_with(self, week):
        invoice = create_draft(self.customer)
        add_allocation(invoice, week)
        return finalize_invoice(invoice, dt.date(2026, 10, 15))

    def post_retraction(self, invoice, local_time):
        response = self.client.post(
            reverse("invoice_create_replacement", args=[invoice.pk]),
            {"retraction_date": local_time, "reference": "synthetic"})
        self.assertEqual(response.status_code, 302)

    def test_local_input_stored_utc_displayed_la_across_dst_boundaries(self):
        with pinned_book_clock():
            winter = self.issued_with(self.week_a)   # retracted in PST (UTC-8)
            summer = self.issued_with(self.week_b)   # retracted in PDT (UTC-7)
            mark_submitted(winter)
            mark_submitted(summer)

            # Identical wall-clock input, opposite sides of the DST transitions:
            # Nov 2, 2026 is after the Nov 1 fallback (PST), Jun 2, 2026 is PDT.
            self.post_retraction(winter, "2026-11-02T09:30")
            self.post_retraction(summer, "2026-06-02T09:30")

            winter.refresh_from_db()
            summer.refresh_from_db()
            # Canonical UTC storage differs by exactly one hour for the same
            # wall-clock input on opposite sides of the DST transitions.
            self.assertEqual(
                winter.retracted_at, dt.datetime(2026, 11, 2, 17, 30, tzinfo=dt.timezone.utc))
            self.assertEqual(
                summer.retracted_at, dt.datetime(2026, 6, 2, 16, 30, tzinfo=dt.timezone.utc))

        # The owner-facing display of the retraction line (localized back to
        # the entered wall-clock time) is asserted by the third-round workflow
        # slice that ships the invoice-detail navigation surface rendering it.

    def test_fallback_day_input_after_local_two_am_is_pst(self):
        with pinned_book_clock():
            invoice = self.issued_with(self.week_a)
            mark_submitted(invoice)
            # Nov 1, 2026 is the fallback day; local 09:30 (after the repeated
            # hour) is unambiguous PST and must store at UTC-8, not PDT's UTC-7.
            # Pin the issue/submission fixture clock before the intended valid
            # Nov 1 input (as the DST sibling does) so the chronology guard sees
            # a real issue -> submission -> retraction order regardless of the
            # real run date; the UTC-8 assertion and the production guard are
            # unchanged.
            self.post_retraction(invoice, "2026-11-01T09:30")
            invoice.refresh_from_db()
            self.assertEqual(
                invoice.retracted_at, dt.datetime(2026, 11, 1, 17, 30, tzinfo=dt.timezone.utc))

    def test_nonexistent_and_repeated_local_times_rejected_without_retraction(self):
        invoice = self.issued_with(self.week_a)
        mark_submitted(invoice)
        url = reverse("invoice_create_replacement", args=[invoice.pk])
        for local_time in ("2026-03-08T02:30", "2026-11-01T01:30"):
            response = self.client.post(url, {"retraction_date": local_time,
                                              "reference": "must not save"})
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "couldn’t be interpreted")
            invoice.refresh_from_db()
            self.assertIsNone(invoice.retracted_at)
            self.assertFalse(Invoice.objects.filter(replacement_for=invoice).exists())

    def test_utc_new_year_uses_pacific_issue_date_and_number(self):
        instant = dt.datetime(2027, 1, 1, 4, 30, tzinfo=dt.timezone.utc)
        with patch("django.utils.timezone.now", return_value=instant):
            self.client.force_login(self.owner)
            self.assertEqual(timezone.localdate(), dt.date(2026, 12, 31))
            invoice = self.issued_with(self.week_a)
            self.assertEqual(invoice.issue_date, dt.date(2026, 12, 31))
            self.assertTrue(invoice.number.startswith("2026-"))
            draft = create_draft(self.customer)
            add_allocation(draft, self.week_b)
            response = self.client.get(reverse("invoice_finalize_review", args=[draft.pk]))
            self.assertEqual(response.context["issue_date"], dt.date(2026, 12, 31))
            self.assertContains(response, "2026-002")
