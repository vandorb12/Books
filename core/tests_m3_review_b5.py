"""M3 round-2 B5: guided funded-correction input/error contract.

Covers the Codex probe finding that invalid same-number hours produced HTTP 500
and zero proposal rows, and that a duplicate retraction raised an uncaught
CorrectionServiceError. The guided screens must validate bounds/precision, retain
typed input, translate expected domain failures, and never commit partial writes.
"""

import datetime

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from . import funded_corrections
from .invoice_documents import build_snapshot
from .models import FUNDED_CORRECTION_MODE_SAME_NUMBER, FundedCorrectionProposal
from .tests_m3_004 import _apply, _finalize, _make_base, _received


class B5FundedHourInputTest(TestCase):
    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10", submit=False)
        self.payment = _received(self.client_obj, self.account, 40000, "req-b5-pay")
        _apply(self.payment, self.invoice, 40000)
        self.seg_ids = [s["id"] for line in build_snapshot(self.invoice)["service_lines"] for s in line["segments"]]
        User.objects.create_user(username="owner", password="pw-12345")
        self.client.login(username="owner", password="pw-12345")

    def _post(self, hours):
        data = {
            "mode": FUNDED_CORRECTION_MODE_SAME_NUMBER,
            "reason": "Overbilled.",
            "request_id": "req-b5-prop",
        }
        for seg_id in self.seg_ids:
            data[f"hours_{seg_id}"] = hours
        return self.client.post(reverse("funded_correction_propose", kwargs={"pk": self.invoice.pk}), data)

    def test_negative_hours_rejected_without_500(self):
        resp = self._post("-1")
        self.assertEqual(resp.status_code, 200)  # re-rendered with a field error, not HTTP 500
        self.assertContains(resp, "greater than or equal to 0")
        self.assertEqual(FundedCorrectionProposal.objects.count(), 0)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, "finalized")  # no partial write

    def test_out_of_range_hours_rejected(self):
        resp = self._post("99999.99")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "less than or equal to 9999.99")
        self.assertEqual(FundedCorrectionProposal.objects.count(), 0)

    def test_extra_precision_rejected(self):
        resp = self._post("1.234")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "no more than 2 decimal places")
        self.assertEqual(FundedCorrectionProposal.objects.count(), 0)

    def test_typed_input_retained_on_error(self):
        resp = self._post("-1")
        self.assertContains(resp, 'value="-1"')

    def test_valid_hours_propose(self):
        resp = self._post("9")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(FundedCorrectionProposal.objects.count(), 1)


class B5DuplicateRetractionTest(TestCase):
    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        self.invoice = _finalize(self.client_obj, self.engagement, datetime.date(2026, 3, 2), datetime.date(2026, 3, 17), "10")
        self.payment = _received(self.client_obj, self.account, 40000, "req-b5r-pay")
        _apply(self.payment, self.invoice, 40000)
        User.objects.create_user(username="owner", password="pw-12345")
        self.client.login(username="owner", password="pw-12345")

    def test_duplicate_retraction_reports_helpfully(self):
        url = reverse("funded_correction_retract", kwargs={"pk": self.invoice.pk})
        first = self.client.post(url, {"retracted_on": "2026-03-25T12:00", "reference": "BILL-1"})
        self.assertEqual(first.status_code, 302)
        self.invoice.refresh_from_db()
        recorded = self.invoice.retracted_at
        self.assertIsNotNone(recorded)
        second = self.client.post(url, {"retracted_on": "2026-03-26T12:00", "reference": "BILL-2"})
        # A duplicate retraction is an idempotent outcome: the (hidden) retraction
        # form has nothing to preserve, so it reports a plain message and redirects.
        self.assertEqual(second.status_code, 302)  # no HTTP 500
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.retracted_at, recorded)  # original retraction unchanged
        resp = self.client.get(reverse("funded_correction_review", kwargs={"pk": self.invoice.pk}))
        self.assertContains(resp, "already recorded")
