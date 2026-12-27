"""M3 code-review remediation R11: configured local date for defaults and
DST-aware retraction evidence.

Controlling document: M3_CODE_REVIEW.md R11 (P2) plus the 2026-10-11 owner
remediation. Customer date defaults must use Django's configured localdate, and
retraction evidence (ordinary AND funded) must be captured as an explicit
Pacific date/time that Django resolves to a DST-aware UTC instant - never an
invented midnight or noon. Tested on both sides of a DST transition. Rule:
M3-005 behavior4; accepted America/Los_Angeles display/input policy.
"""

import datetime

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .funded_correction_forms import RetractionForm as FundedRetractionForm
from .models import CLIENT_PAYMENT_RECEIVED
from .tests_m3_004 import _finalize, _make_base, _received


class FundedRetractionEvidenceTest(TestCase):
    """The funded retraction form captures the same explicit Pacific date/time
    evidence as the ordinary retraction and resolves it to the correct DST-aware
    UTC instant (no invented midnight/noon)."""

    def test_pacific_standard_time_evidence(self):
        # 2026-03-06 is Pacific Standard Time (UTC-8).
        with timezone.override("America/Los_Angeles"):
            form = FundedRetractionForm({"retracted_on": "2026-03-06T12:00", "reference": "R11"})
            self.assertTrue(form.is_valid(), form.errors)
            aware = form.cleaned_data["retracted_on"]
            self.assertEqual(aware.utcoffset(), datetime.timedelta(hours=-8))
            self.assertEqual(aware, datetime.datetime(2026, 3, 6, 20, 0, tzinfo=datetime.timezone.utc))

    def test_pacific_daylight_time_evidence(self):
        # 2026-03-09 is Pacific Daylight Time (UTC-7); DST starts 2026-03-08.
        with timezone.override("America/Los_Angeles"):
            form = FundedRetractionForm({"retracted_on": "2026-03-09T12:00", "reference": "R11"})
            self.assertTrue(form.is_valid(), form.errors)
            aware = form.cleaned_data["retracted_on"]
            self.assertEqual(aware.utcoffset(), datetime.timedelta(hours=-7))
            self.assertEqual(aware, datetime.datetime(2026, 3, 9, 19, 0, tzinfo=datetime.timezone.utc))

    def test_no_invented_midnight_or_noon(self):
        with timezone.override("America/Los_Angeles"):
            form = FundedRetractionForm({"retracted_on": "2026-03-06T12:00", "reference": "R11"})
            self.assertTrue(form.is_valid())
            self.assertEqual(form.cleaned_data["retracted_on"].hour, 12)  # the owner's own time, preserved

    def test_spring_gap_input_rejected(self):
        with timezone.override("America/Los_Angeles"):
            form = FundedRetractionForm({"retracted_on": "2026-03-08T02:30", "reference": "R11"})
            self.assertFalse(form.is_valid())

    def test_fall_fold_input_rejected(self):
        with timezone.override("America/Los_Angeles"):
            form = FundedRetractionForm({"retracted_on": "2026-11-01T01:30", "reference": "R11"})
            self.assertFalse(form.is_valid())


class LocalDateDefaultTest(TestCase):
    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10")
        self.payment = _received(self.client_obj, self.account, 100000, "req-r11")
        self.assertEqual(self.payment.status, CLIENT_PAYMENT_RECEIVED)
        User.objects.create_user("owner", "o@example.com", "test-password-12345")
        self.client.login(username="owner", password="test-password-12345")

    def test_payment_apply_default_uses_configured_localdate(self):
        response = self.client.get(reverse("payment_apply", kwargs={"pk": self.payment.pk}))
        self.assertEqual(response.status_code, 200)
        default = response.context["form"].initial["effective_date"]
        self.assertEqual(default, timezone.localdate())
