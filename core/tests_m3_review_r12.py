"""M3 code-review remediation R12: confirmation must not silently clear a duplicate
review, and unknown dates must not be treated as a match.

Controlling document: M3_CODE_REVIEW.md R12 (P2). Duplicate detection compares only
actual known dates; two genuine equal receipts with different dates are not
duplicates; a same-date candidate stays flagged (uncertainty visible) until the
owner explicitly acknowledges distinct receipts, which records an audit resolution.
A duplicate browser replay (same request id) stays a single payment. Rule: M3-002
behavior6/P3; AGENTS.md uncertain suggestions require confirmation.
"""

import datetime

from django.test import TestCase

from . import payments
from .models import CLIENT_PAYMENT_RECEIVED, PaymentCorrection
from .tests_m3_004 import _make_base, _owner  # noqa: F401  (owner helper available)


class DuplicateDetectionTest(TestCase):
    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()

    def test_equal_amounts_with_different_known_dates_are_not_duplicates(self):
        a = payments.record_payment(self.client_obj, 50000, notice_date=datetime.date(2026, 3, 2), request_id="a")
        b = payments.record_payment(self.client_obj, 50000, notice_date=datetime.date(2026, 3, 9), request_id="b")
        a.refresh_from_db(); b.refresh_from_db()
        self.assertFalse(a.needs_review)
        self.assertFalse(b.needs_review)
        self.assertIsNone(b.duplicate_of_id)

    def test_unknown_dates_are_not_a_false_match(self):
        a = payments.record_payment(self.client_obj, 50000, request_id="u1")
        b = payments.record_payment(self.client_obj, 50000, request_id="u2")
        a.refresh_from_db(); b.refresh_from_db()
        self.assertFalse(a.needs_review)
        self.assertFalse(b.needs_review)  # both dates None must not match

    def test_same_amount_same_date_is_flagged_for_review(self):
        payments.record_payment(self.client_obj, 50000, notice_date=datetime.date(2026, 3, 2), request_id="d1")
        dup = payments.record_payment(self.client_obj, 50000, notice_date=datetime.date(2026, 3, 2), request_id="d2")
        dup.refresh_from_db()
        self.assertTrue(dup.needs_review)
        self.assertIsNotNone(dup.duplicate_of_id)

    def test_duplicate_browser_replay_is_idempotent(self):
        first = payments.record_payment(self.client_obj, 50000, notice_date=datetime.date(2026, 3, 2), request_id="replay")
        again = payments.record_payment(self.client_obj, 50000, notice_date=datetime.date(2026, 3, 2), request_id="replay")
        self.assertEqual(first.pk, again.pk)


class ConfirmDuplicateReviewTest(TestCase):
    def setUp(self):
        self.client_obj, self.engagement, self.account, self.personal = _make_base()
        payments.record_payment(self.client_obj, 50000, notice_date=datetime.date(2026, 3, 2), request_id="c1")
        self.dup = payments.record_payment(self.client_obj, 50000, notice_date=datetime.date(2026, 3, 2), request_id="c2")
        self.dup.refresh_from_db()
        self.assertTrue(self.dup.needs_review)

    def test_confirmation_keeps_uncertainty_visible(self):
        payments.confirm_payment(self.dup, datetime.date(2026, 3, 3), self.account, actor="owner")
        self.dup.refresh_from_db()
        self.assertEqual(self.dup.status, CLIENT_PAYMENT_RECEIVED)
        self.assertTrue(self.dup.needs_review)  # not silently cleared
        self.assertEqual(PaymentCorrection.objects.filter(payment=self.dup, field="review.duplicate").count(), 0)

    def test_explicit_acknowledgement_clears_and_audits(self):
        payments.confirm_payment(
            self.dup, datetime.date(2026, 3, 3), self.account, acknowledge_duplicate=True, actor="owner"
        )
        self.dup.refresh_from_db()
        self.assertFalse(self.dup.needs_review)
        audit = PaymentCorrection.objects.get(payment=self.dup, field="review.duplicate")
        self.assertEqual(audit.previous_value, "flagged")
        self.assertEqual(audit.new_value, "acknowledged-distinct")
