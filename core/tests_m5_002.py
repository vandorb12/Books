"""Acceptance checks for the guided expense review and posting boundary."""

import re
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from .expense_review import ExpenseReviewError, confirm_expense_review, prepare_expense_review
from .expenses import capture_expense, new_capture_token, upload_capture_receipt
from .ledger import ensure_chart
from .models import (
    ExpenseReview,
    FinancialAccount,
    JournalEntry,
    LedgerAccount,
    PeriodImpact,
    PostingRecord,
    StatementReconciliation,
)


class ExpenseReviewTest(TestCase):
    when = date(2026, 10, 12)

    @classmethod
    def setUpTestData(cls):
        cls.business = FinancialAccount.objects.create(
            name="Business checking", ownership="business", account_type="checking"
        )
        cls.personal = FinancialAccount.objects.create(
            name="Personal card", ownership="personal", account_type="credit_card"
        )
        ensure_chart()
        cls.category = LedgerAccount.objects.get(code="5000")
        cls.owner = get_user_model().objects.create_user("synthetic-owner")

    def capture(self):
        capture, _created = capture_expense(
            new_capture_token(), self.when, 10000,
            vendor="Synthetic supplier", business_purpose="Synthetic setup",
        )
        return capture

    def facts(self, account, *, business_cents=6000, personal_cents=4000, classification="mixed"):
        return {
            "classification": classification,
            "funding_account_id": account.pk,
            "expense_ledger_id": self.category.pk if business_cents else None,
            "business_cents": business_cents,
            "personal_cents": personal_cents,
        }

    def confirm(self, capture, facts, digest):
        return confirm_expense_review(capture.pk, **facts, actor=self.owner.username, expected_digest=digest)

    def journal_lines(self, review):
        return set(review.posting_record.entry.lines.values_list("account__code", "direction", "amount_cents"))

    def assert_unposted(self, capture):
        capture.refresh_from_db()
        self.assertEqual(capture.review_status, "needs_review")
        self.assertFalse(PostingRecord.objects.filter(event_key=capture.derived_event_key).exists())
        self.assertFalse(ExpenseReview.objects.filter(capture=capture).exists())

    def test_mixed_business_purchase_rechecks_period_and_replays_only_same_facts(self):
        capture = self.capture()
        facts = self.facts(self.business)
        period = StatementReconciliation.objects.create(
            account=self.business, period_start=self.when, period_end=self.when, reviewed_by="prior owner"
        )
        plan = prepare_expense_review(capture.pk, **facts)
        self.assert_unposted(capture)
        review = self.confirm(capture, facts, plan.digest)
        self.assertEqual(
            self.journal_lines(review),
            {("5000", "debit", 6000), ("3200", "debit", 4000), (f"FA-{self.business.pk}", "credit", 10000)},
        )
        self.assertEqual(self.confirm(capture, facts, plan.digest).pk, review.pk)
        altered = {**facts, "business_cents": 6001, "personal_cents": 3999}
        with self.assertRaises(ExpenseReviewError):
            self.confirm(capture, altered, plan.digest)
        capture.refresh_from_db()
        period.refresh_from_db()
        self.assertEqual((capture.amount_cents, capture.review_status), (10000, "reviewed"))
        self.assertEqual(period.status, "needs_recheck")
        self.assertEqual(period.prior_review["reviewed_by"], "prior owner")
        self.assertEqual(PeriodImpact.objects.filter(event_key=capture.derived_event_key).count(), 1)
        self.assertEqual(JournalEntry.objects.filter(event_key=capture.derived_event_key).count(), 1)

    def test_personal_funding_keeps_only_business_use_in_the_journal(self):
        capture = self.capture()
        mixed = self.facts(self.personal)
        plan = prepare_expense_review(capture.pk, **mixed)
        self.assertEqual(
            self.journal_lines(self.confirm(capture, mixed, plan.digest)),
            {("5000", "debit", 6000), ("3100", "credit", 6000)},
        )
        personal_capture = self.capture()
        personal = self.facts(self.personal, business_cents=0, personal_cents=10000, classification="personal")
        personal_plan = prepare_expense_review(personal_capture.pk, **personal)
        decision = self.confirm(personal_capture, personal, personal_plan.digest)
        self.assertTrue(decision.no_business_posting)
        self.assertIsNone(decision.posting_record.entry_id)

    def test_receipt_added_after_preview_requires_a_new_preview(self):
        capture = self.capture()
        facts = self.facts(self.business)
        plan = prepare_expense_review(capture.pk, **facts)
        with TemporaryDirectory() as receipts:
            with patch("core.expenses._receipt_dir", return_value=Path(receipts)):
                upload_capture_receipt(capture, b"%PDF-1.5 synthetic receipt", "evidence.pdf", "application/pdf")
                with self.assertRaises(ExpenseReviewError):
                    self.confirm(capture, facts, plan.digest)
                self.assert_unposted(capture)

    def test_late_lock_blocks_even_a_personal_no_post_review(self):
        capture = self.capture()
        facts = self.facts(self.personal, business_cents=0, personal_cents=10000, classification="personal")
        plan = prepare_expense_review(capture.pk, **facts)
        StatementReconciliation.objects.create(
            account=self.personal, period_start=self.when, period_end=self.when, status="locked"
        )
        with self.assertRaises(ExpenseReviewError):
            self.confirm(capture, facts, plan.digest)
        self.assert_unposted(capture)

    def test_failed_review_write_rolls_back_journal_and_queue_state(self):
        capture = self.capture()
        facts = self.facts(self.business)
        plan = prepare_expense_review(capture.pk, **facts)
        with patch.object(ExpenseReview, "save", side_effect=RuntimeError("injected review write failure")):
            with self.assertRaisesRegex(RuntimeError, "injected review write failure"):
                self.confirm(capture, facts, plan.digest)
        self.assert_unposted(capture)

    def test_authenticated_confirmation_posts_the_preview_and_links_the_journal(self):
        capture = self.capture()
        url = reverse("expense_review", args=[capture.pk])
        detail_url = reverse("expense_capture_detail", args=[capture.pk])
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(client.get(url).status_code, 302)
        client.force_login(self.owner)
        self.assertContains(client.get(detail_url), url)
        self.assertEqual(client.get(url).status_code, 200)
        facts = {
            "action": "preview", "classification": "mixed", "funding_account": self.business.pk,
            "expense_ledger": self.category.pk, "business_amount": "60.00", "personal_amount": "40.00",
        }
        self.assertEqual(client.post(url, facts).status_code, 403)
        facts["csrfmiddlewaretoken"] = client.cookies["csrftoken"].value
        off_by_cent = client.post(url, {**facts, "personal_amount": "39.99"})
        self.assertContains(off_by_cent, "must add up")
        self.assertNotContains(off_by_cent, 'name="preview_digest"')
        preview = client.post(url, facts)
        self.assertContains(preview, "$60.00 USD")
        self.assertContains(preview, "$40.00 USD")
        match = re.search(rb'name="preview_digest" value="([0-9a-f]{64})"', preview.content)
        self.assertIsNotNone(match)
        self.assert_unposted(capture)
        response = client.post(
            url, {**facts, "action": "confirm", "preview_digest": match.group(1).decode()}, follow=True
        )
        review = ExpenseReview.objects.get(capture=capture)
        journal_url = reverse("journal_entry", args=[review.posting_record.entry_id])
        self.assertContains(response, journal_url)
        self.assertContains(client.get(journal_url), detail_url)
