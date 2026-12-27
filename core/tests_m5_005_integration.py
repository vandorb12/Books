"""M5-005: integrated M5 scenarios through the application's own entry points.

Controlling documents: ``M5_005_TICKET.md`` (integrated verification: full
scenarios run through authenticated application entry points on a fresh isolated
synthetic database and protected-document root, including a synthetic migrated
copy carrying existing M2 purchases, historical receipt versions and issued
invoice references; check the domain outcome *and* the exact journal per
scenario; zero journal change from capture, receipt upload, invoice selection
and issuance; one posting per economic event; stale/duplicate refusal;
rollback; effective dates; stable links; correction lineage),
``M5_ROADMAP.md`` (integrated acceptance examples), ``M0_POSTING_RULES.md``
(one posting per economic event; source preservation; human confirmation),
``M0_ACCOUNTING_CONTRACT.md`` (issued invoices are receivables, not cash-basis
revenue), ``M0_TECHNICAL_PLAN.md`` (exact integer cents, protected documents).

Everything here is synthetic and isolated: the test database is the run's
isolated SQLite file (``DJANGO_TEST_DB``) and every receipt write lands in a
per-test temporary directory (``DATA_DIR`` override), never in the owner's
books or document storage. Nothing in this module changes status, claims owner
acceptance, or touches real documents.
"""
import importlib
import re
import tempfile
import uuid
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from core import expense_refunds as refunds
from core import posting
from core.expense_refunds import ExpenseRefundError
from core.expense_corrections import confirm_expense_correction, prepare_expense_correction
from core.expense_reimbursements import get_purchase_recovery, link_expense_to_purchase
from core.expense_review import confirm_expense_review, prepare_expense_review
from core.expenses import (
    capture_expense,
    get_needs_review_captures,
    new_capture_token,
    verify_capture_receipt_hash,
)
from core.finalize import get_pdf_bytes
from core.invoices import create_draft
from core.ledger import ensure_chart
from core.models import (
    JOURNAL_DIRECTION_CREDIT,
    JOURNAL_DIRECTION_DEBIT,
    Client,
    ExpenseCapture,
    ExpenseCorrection,
    ExpenseRefund,
    ExpenseReview,
    FinancialAccount,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    LegacyInvoice,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_PERSONAL,
    PostingRecord,
    Business,
)
from core.purchases import create_purchase, upload_receipt

SAMPLE_PDF = b"%PDF-1.4 synthetic M5-005 receipt\n%%EOF\n"
SAMPLE_PDF_V2 = b"%PDF-1.4 synthetic M5-005 receipt v2\n%%EOF\n"


def journal_snapshot():
    """Every posted fact as plain tuples: identity, event key, revision, lines."""
    return {
        "entries": sorted(
            JournalEntry.objects.values_list(
                "id", "event_key", "entry_type", "economic_date"
            )
        ),
        "lines": sorted(
            JournalLine.objects.values_list(
                "id", "entry_id", "account__code", "direction", "amount_cents", "currency"
            )
        ),
        "postings": sorted(
            PostingRecord.objects.values_list(
                "id", "event_key", "revision", "status", "entry_id"
            )
        ),
    }


def diff_snapshots(before, after):
    """Journal rows added between two snapshots (nothing is ever removed)."""
    return {
        name: sorted(set(after[name]) - set(before[name]))
        for name in ("entries", "lines", "postings")
    }


def lines_of(entry):
    return {
        (line.account.code, line.direction, line.amount_cents)
        for line in entry.lines.select_related("account")
    }


def backfill_module():
    return importlib.import_module(
        "core.migrations.0044_expensecapture_expensereceiptfile_and_more"
    )


class M5IntegrationBase(TestCase):
    """Shared synthetic world: accounts, chart, owner, isolated document root."""

    @classmethod
    def setUpTestData(cls):
        Business.objects.get_or_create(name="Synthetic IT")
        cls.owner = get_user_model().objects.create_user(
            username="m5-005-owner", password="synthetic"
        )
        cls.customer = Client.objects.create(name="Synthetic customer")
        cls.card = FinancialAccount.objects.create(
            name="Synthetic business card", account_type="credit_card",
            ownership=OWNERSHIP_BUSINESS,
        )
        cls.personal = FinancialAccount.objects.create(
            name="Synthetic personal checking", account_type="checking",
            ownership=OWNERSHIP_PERSONAL,
        )
        ensure_chart()
        cls.category = LedgerAccount.objects.get(code="5000")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = override_settings(DATA_DIR=Path(tmp.name))
        patcher.enable()
        self.addCleanup(patcher.disable)
        self.data_dir = Path(tmp.name)
        # A real authenticated client that enforces CSRF: the same guard the
        # deployed pages run under.
        self.client = self.client_class(enforce_csrf_checks=True)
        self.client.force_login(self.owner)

    # --- route-flow helpers (the same preview -> confirm shape every M5 page uses)
    def token(self, url):
        self.client.get(url)
        return self.client.cookies["csrftoken"].value

    @staticmethod
    def digest_of(response):
        match = re.search(rb'name="preview_digest" value="([0-9a-f]{64})"', response.content)
        return None if match is None else match.group(1).decode()

    @staticmethod
    def request_id_of(response):
        match = re.search(rb'name="request_id" value="([0-9a-f-]{36})"', response.content)
        return None if match is None else match.group(1).decode()

    def confirm_review(self, capture, **facts):
        plan = prepare_expense_review(capture.pk, **facts)
        return confirm_expense_review(
            capture.pk, **facts, actor="m5-005-owner", expected_digest=plan.digest
        )


class MigratedCopyIntegratedFlowTest(M5IntegrationBase):
    """A synthetic migrated copy: existing M2 purchases, historical receipt
    versions and an issued legacy invoice, then the full M5 flow on top."""

    def seed_migrated_world(self):
        """What the database looks like the moment M5 tables first exist."""
        self.p1 = create_purchase(
            self.customer, date(2026, 8, 4), "Synthetic adapter", 12500,
            vendor="Micro Center", business_purpose="Client workstation part",
        )
        upload_receipt(self.p1, SAMPLE_PDF, "adapter-v1.pdf", "application/pdf")
        self.p1_current_receipt = upload_receipt(
            self.p1, SAMPLE_PDF_V2, "adapter-v2.pdf", "application/pdf"
        )
        self.legacy = LegacyInvoice.objects.create(
            client=self.customer, original_id="legacy-0001", number="LEG-2026-01",
            issue_date=date(2026, 8, 20), due_date=date(2026, 9, 20),
            original_total_cents=12500, known_balance_cents=0,
            externally_settled=True, payment_history_unknown=False,
            evidence_source="synthetic migrated ledger", reviewed_at=timezone.now(),
            reviewer="m5-005-owner",
        )
        self.legacy.covered_purchases.add(self.p1)
        self.p2 = create_purchase(
            self.customer, date(2026, 9, 2), "Synthetic monitor stand", 9000,
            vendor="Office Depot", business_purpose="Client workstation setup",
        )
        upload_receipt(self.p2, SAMPLE_PDF, "stand.pdf", "application/pdf")
        self.p3 = create_purchase(
            self.customer, date(2026, 9, 9), "Synthetic cable set", 10000,
            vendor="Micro Center", business_purpose="Client cabling",
        )

    def test_migrated_copy_full_flow_posts_each_event_once_with_stable_links(self):
        self.seed_migrated_world()
        self.assertEqual(journal_snapshot()["entries"], [], "the migrated world posted nothing")

        # --- migration 0044 backfill: one capture per purchase, zero journal ---
        before = journal_snapshot()
        backfill_module().backfill_captures_for_purchases(apps, None)
        self.assertEqual(journal_snapshot(), before, "backfill must not touch the journal")
        c1 = ExpenseCapture.objects.get(linked_purchase=self.p1)
        c2 = ExpenseCapture.objects.get(linked_purchase=self.p2)
        c3 = ExpenseCapture.objects.get(linked_purchase=self.p3)
        for capture, purchase in ((c1, self.p1), (c2, self.p2), (c3, self.p3)):
            self.assertEqual(capture.capture_token, f"m5-001-backfill-purchase-{purchase.pk}")
            self.assertEqual(capture.review_status, "needs_review")

        # A legacy-billed purchase stays in Needs Review: its review is refused,
        # not guessed, and it remains a visible open case.
        c1_url = reverse("expense_review", args=[c1.pk])
        c1_facts = {
            "action": "preview", "classification": "business", "funding_account": self.card.pk,
            "expense_ledger": self.category.pk, "csrfmiddlewaretoken": self.token(c1_url),
        }
        blocked = self.client.post(c1_url, c1_facts)
        self.assertIsNone(self.digest_of(blocked))
        self.assertFalse(ExpenseReview.objects.filter(capture=c1).exists())
        self.assertIn(c1.pk, [capture.pk for capture in get_needs_review_captures()])

        # --- c2: guided review through the authenticated route posts exactly once
        c2_url = reverse("expense_review", args=[c2.pk])
        c2_facts = {
            "action": "preview", "classification": "business", "funding_account": self.card.pk,
            "expense_ledger": self.category.pk, "business_amount": "90.00",
            "csrfmiddlewaretoken": self.token(c2_url),
        }
        preview = self.client.post(c2_url, c2_facts)
        digest = self.digest_of(preview)
        self.assertIsNotNone(digest)
        before = journal_snapshot()
        response = self.client.post(
            c2_url, {**c2_facts, "action": "confirm", "preview_digest": digest}, follow=True
        )
        self.assertContains(response, "Review recorded once")
        after = journal_snapshot()
        added = diff_snapshots(before, after)
        self.assertEqual(len(added["entries"]), 1)
        self.assertEqual(len(added["postings"]), 1)
        review = ExpenseReview.objects.get(capture=c2)
        entry = review.posting_record.entry
        self.assertEqual(
            lines_of(entry),
            {("5000", JOURNAL_DIRECTION_DEBIT, 9000), (f"FA-{self.card.pk}", JOURNAL_DIRECTION_CREDIT, 9000)},
        )
        self.assertEqual(
            PostingRecord.objects.filter(event_key=c2.derived_event_key).count(), 1,
            "the expense economic event posted exactly once",
        )
        references = {(ref["kind"], ref["ref"]) for ref in entry.source_refs}
        self.assertIn(("reimbursable_purchase", str(self.p2.pk)), references)
        self.assertIn(("expense_capture", str(c2.pk)), references)

        # --- invoice selection and issuance: zero journal change (cash basis) ---
        posted = journal_snapshot()
        draft = create_draft(self.customer)
        add_url = reverse("invoice_draft_add_purchase", args=[draft.pk])
        self.client.post(
            add_url, {"purchase": [self.p2.pk], "csrfmiddlewaretoken": self.token(add_url)}
        )
        self.assertEqual(get_purchase_recovery(self.p2)["state"], "reserved")
        self.assertEqual(journal_snapshot(), posted, "selecting a purchase posts nothing")

        finalize_url = reverse("invoice_finalize_confirm", args=[draft.pk])
        due = timezone.localdate() + timedelta(days=30)
        response = self.client.post(
            finalize_url,
            {"due_date": due.isoformat(), "csrfmiddlewaretoken": self.token(finalize_url)},
            follow=True,
        )
        self.assertContains(response, "Invoice finalized as")
        self.assertEqual(journal_snapshot(), posted, "issuing an invoice posts nothing")
        draft.refresh_from_db()
        self.assertEqual(draft.frozen_reimbursements_cents, 9000)
        issued_pdf = get_pdf_bytes(draft)[0]
        self.assertTrue(issued_pdf.startswith(b"%PDF"))

        submitted_url = reverse("invoice_mark_submitted", args=[draft.pk])
        response = self.client.post(
            submitted_url,
            {"submission_reference": "synthetic bill", "csrfmiddlewaretoken": self.token(submitted_url)},
            follow=True,
        )
        self.assertContains(response, "marked as submitted")
        self.assertEqual(journal_snapshot(), posted, "marking submission posts nothing")
        self.assertEqual(get_purchase_recovery(self.p2)["state"], "billed")

        # --- vendor refund on the billed purchase: posts once, billing flagged ---
        refund_url = reverse("expense_refund", args=[c2.pk])
        refund_facts = {
            "action": "preview", "destination_account": self.card.pk,
            "received_on": timezone.localdate().isoformat(), "refund_amount": "30.00",
            "reason": "Vendor credited the returned stand",
            "csrfmiddlewaretoken": self.token(refund_url),
        }
        preview = self.client.post(refund_url, refund_facts)
        digest = self.digest_of(preview)
        request_id = self.request_id_of(preview)
        self.assertIsNotNone(digest and request_id)
        before = journal_snapshot()
        response = self.client.post(
            refund_url,
            {**refund_facts, "action": "confirm", "preview_digest": digest,
             "request_id": request_id},
            follow=True,
        )
        self.assertContains(response, "Vendor refund recorded once")
        self.assertContains(response, "touches client billing")
        added = diff_snapshots(before, journal_snapshot())
        self.assertEqual(len(added["entries"]), 1)
        refund = ExpenseRefund.objects.get()
        self.assertEqual(str(refund.request_id), request_id)
        self.assertTrue(refund.billing_review_required)
        refund_entry = refund.posting_record.entry
        self.assertEqual(refund_entry.economic_date, timezone.localdate())
        self.assertEqual(
            lines_of(refund_entry),
            {("5000", JOURNAL_DIRECTION_CREDIT, 3000), (f"FA-{self.card.pk}", JOURNAL_DIRECTION_DEBIT, 3000)},
        )
        self.assertEqual(
            PostingRecord.objects.filter(event_key=f"evt-expense-refund-{request_id}").count(), 1
        )
        # The issued invoice, its frozen totals and its PDF are untouched prior history.
        draft.refresh_from_db()
        self.assertEqual(draft.frozen_reimbursements_cents, 9000)
        self.assertEqual(get_pdf_bytes(draft)[0], issued_pdf)
        self.assertEqual(get_purchase_recovery(self.p2)["state"], "billed")

        # --- correction of the unbilled c3: reversal/replacement lineage ---
        correct_url = reverse("expense_correction", args=[c3.pk])
        self.confirm_review(
            c3, classification="business", funding_account_id=self.card.pk,
            expense_ledger_id=self.category.pk, business_cents=10000, personal_cents=0,
        )
        original_entry = ExpenseReview.objects.get(capture=c3).posting_record.entry
        correct_facts = {
            "action": "preview", "classification": "mixed", "funding_account": self.card.pk,
            "expense_ledger": self.category.pk, "business_amount": "60.00",
            "personal_amount": "40.00", "effective_date": timezone.localdate().isoformat(),
            "reason": "Vendor invoice shows 60/40, not 100/0",
            "csrfmiddlewaretoken": self.token(correct_url),
        }
        preview = self.client.post(correct_url, correct_facts)
        digest = self.digest_of(preview)
        request_id = self.request_id_of(preview)
        self.assertIsNotNone(digest and request_id)
        before = journal_snapshot()
        response = self.client.post(
            correct_url,
            {**correct_facts, "action": "confirm", "preview_digest": digest,
             "request_id": request_id},
            follow=True,
        )
        self.assertContains(response, "Expense corrected once")
        added = diff_snapshots(before, journal_snapshot())
        self.assertEqual(len(added["entries"]), 2, "one reversal and one replacement")
        correction = ExpenseCorrection.objects.get()
        self.assertEqual(str(correction.request_id), request_id)
        self.assertEqual(correction.target_posting.entry_id, original_entry.pk)
        reversal = JournalEntry.objects.get(reverses_id=original_entry.pk)
        replacement = correction.posting_record.entry
        self.assertEqual(replacement.replaces_id, original_entry.pk)
        self.assertEqual(replacement.entry_type, "correction")
        self.assertEqual(replacement.economic_date, timezone.localdate())
        self.assertEqual(
            lines_of(replacement),
            {("5000", JOURNAL_DIRECTION_DEBIT, 6000), ("3200", JOURNAL_DIRECTION_DEBIT, 4000),
             (f"FA-{self.card.pk}", JOURNAL_DIRECTION_CREDIT, 10000)},
        )
        self.assertEqual(
            lines_of(reversal),
            {("5000", JOURNAL_DIRECTION_CREDIT, 10000), (f"FA-{self.card.pk}", JOURNAL_DIRECTION_DEBIT, 10000)},
        )
        # The original posting row itself is untouched prior history.
        original_entry.refresh_from_db()
        self.assertEqual(original_entry.entry_type, "normal")
        self.assertEqual(
            sorted(
                PostingRecord.objects.filter(event_key=c3.derived_event_key).values_list(
                    "revision", flat=True
                )
            ),
            [1, 2, 3],
            "the event stands at exactly revision 1 (original), revision 2 (reversal) "
            "and revision 3 (replacement) — one posting row per journal movement, none reused",
        )

        # --- stable identities across the whole flow ---
        self.p2.refresh_from_db()
        self.p1.refresh_from_db()
        self.assertEqual(self.p1.receipts.count(), 2)
        current = self.p1.receipts.get(is_current=True)
        self.assertEqual(current.pk, self.p1_current_receipt.pk)
        self.assertTrue(Path(current.storage_path).is_file())
        self.assertEqual(
            [capture.pk for capture in ExpenseCapture.objects.filter(review_status="needs_review")],
            [c1.pk],
            "only the legacy-billed capture is still open for review",
        )
        self.assertEqual(ExpenseRefund.objects.count(), 1)
        self.assertEqual(ExpenseCorrection.objects.count(), 1)


class ZeroJournalChangeEntryPointsTest(M5IntegrationBase):
    """Capture, receipt upload and evidence reads are operational-only steps."""

    def capture_via_route(self, amount="42.00"):
        url = reverse("expense_capture_create")
        page = self.client.get(url)
        match = re.search(rb'name="capture_token" value="([^"]+)"', page.content)
        self.assertIsNotNone(match)
        response = self.client.post(
            url,
            {
                "capture_token": match.group(1).decode(),
                "capture_date": date(2026, 11, 20).isoformat(),
                "vendor": "Synthetic print shop",
                "description": "Client toner",
                "amount": amount,
                "business_purpose": "Client workstation toner",
                "csrfmiddlewaretoken": self.client.cookies["csrftoken"].value,
            },
            follow=True,
        )
        self.assertContains(response, "Expense captured")
        capture = ExpenseCapture.objects.get()
        self.assertEqual(capture.amount_cents, 4200)
        self.assertEqual(capture.review_status, "needs_review")
        return capture

    def test_capture_receipt_upload_and_evidence_reads_never_touch_the_journal(self):
        before = journal_snapshot()
        capture = self.capture_via_route()
        self.assertEqual(journal_snapshot(), before, "capturing an expense posts nothing")

        upload_url = reverse("expense_capture_upload_receipt", args=[capture.pk])
        response = self.client.post(
            upload_url,
            {
                "csrfmiddlewaretoken": self.token(upload_url),
                "receipt_file": SimpleUploadedFile("toner.pdf", SAMPLE_PDF, "application/pdf"),
            },
            follow=True,
        )
        self.assertContains(response, "Receipt attached")
        self.assertEqual(journal_snapshot(), before, "attaching a receipt posts nothing")

        receipt = capture.current_evidence
        self.assertTrue(verify_capture_receipt_hash(receipt))
        download = self.client.get(reverse("expense_receipt_download", args=[receipt.pk]))
        self.assertEqual(download.status_code, 200)
        self.assertEqual(b"".join(download), SAMPLE_PDF)
        self.assertEqual(journal_snapshot(), before, "reading evidence posts nothing")
        detail = self.client.get(reverse("expense_capture_detail", args=[capture.pk]))
        self.assertContains(detail, "Needs Review")
        self.assertEqual(journal_snapshot(), before)

        # A second upload keeps the old version's bytes and still posts nothing.
        self.client.post(
            upload_url,
            {
                "csrfmiddlewaretoken": self.token(upload_url),
                "receipt_file": SimpleUploadedFile("toner-v2.pdf", SAMPLE_PDF_V2, "application/pdf"),
            },
            follow=True,
        )
        self.assertEqual(capture.receipts.count(), 2)
        self.assertTrue(capture.receipts.filter(is_current=False).exists())
        self.assertTrue(verify_capture_receipt_hash(capture.current_evidence))
        self.assertEqual(journal_snapshot(), before)


class ConfirmFailureRollbackTest(M5IntegrationBase):
    """A failed write inside a confirm unwinds the whole command: no partial posting."""

    def confirmed_capture(self):
        capture, _created = capture_expense(
            new_capture_token(), date(2026, 10, 12), 10000,
            vendor="Synthetic supplier", business_purpose="Equipment",
        )
        self.confirm_review(
            capture, classification="business", funding_account_id=self.card.pk,
            expense_ledger_id=self.category.pk, business_cents=10000, personal_cents=0,
        )
        return capture

    def test_refund_confirm_rolls_back_completely_when_the_model_write_fails(self):
        capture = self.confirmed_capture()
        before = journal_snapshot()
        request_id = uuid.uuid4()
        facts = dict(
            request_id=request_id, destination_account_id=self.card.pk,
            received_on=timezone.localdate(), amount_cents=4000, business_cents=4000,
            personal_cents=0, reason="Vendor credited part",
        )
        plan = refunds.prepare_expense_refund(capture.pk, **facts)
        with patch.object(
            ExpenseRefund, "save", side_effect=RuntimeError("injected refund write failure")
        ):
            with self.assertRaisesRegex(RuntimeError, "injected refund write failure"):
                refunds.confirm_expense_refund(
                    capture.pk, actor="m5-005-owner", expected_digest=plan.digest, **facts
                )
        self.assertEqual(ExpenseRefund.objects.count(), 0)
        self.assertEqual(journal_snapshot(), before, "the failed refund left no journal or posting rows")
        self.assertEqual(
            PostingRecord.objects.filter(event_key=f"evt-expense-refund-{request_id}").count(), 0
        )

    def test_correction_confirm_rolls_back_completely_when_the_record_write_fails(self):
        capture = self.confirmed_capture()
        before = journal_snapshot()
        request_id = uuid.uuid4()
        facts = dict(
            request_id=request_id, classification="mixed",
            funding_account_id=self.card.pk, expense_ledger_id=self.category.pk,
            business_cents=6000, personal_cents=4000,
            effective_date=timezone.localdate(), reason="Split was wrong",
        )
        plan = prepare_expense_correction(capture.pk, **facts)
        with patch.object(
            ExpenseCorrection, "save", side_effect=RuntimeError("injected correction write failure")
        ):
            with self.assertRaisesRegex(RuntimeError, "injected correction write failure"):
                confirm_expense_correction(
                    capture.pk, actor="m5-005-owner", expected_digest=plan.digest, **facts
                )
        self.assertEqual(ExpenseCorrection.objects.count(), 0)
        self.assertEqual(journal_snapshot(), before, "the failed correction left no reversal or replacement")
        self.assertFalse(JournalEntry.objects.filter(entry_type="reversal").exists())

    def test_a_journal_constraint_failure_also_leaves_no_partial_refund(self):
        capture = self.confirmed_capture()
        before = journal_snapshot()
        request_id = uuid.uuid4()
        facts = dict(
            request_id=request_id, destination_account_id=self.card.pk,
            received_on=timezone.localdate(), amount_cents=4000, business_cents=4000,
            personal_cents=0, reason="Vendor credited part",
        )
        plan = refunds.prepare_expense_refund(capture.pk, **facts)
        with patch.object(
            posting, "post_event", side_effect=IntegrityError("simulated journal constraint")
        ):
            with self.assertRaises(IntegrityError):
                refunds.confirm_expense_refund(
                    capture.pk, actor="m5-005-owner", expected_digest=plan.digest, **facts
                )
        self.assertEqual(ExpenseRefund.objects.count(), 0)
        self.assertEqual(journal_snapshot(), before)


class StaleDuplicateIntegratedTest(M5IntegrationBase):
    """Integrated staleness and replay: prior history outranks an old preview."""

    def confirmed_capture(self):
        capture, _created = capture_expense(
            new_capture_token(), date(2026, 10, 12), 10000,
            vendor="Synthetic supplier", business_purpose="Equipment",
        )
        self.confirm_review(
            capture, classification="business", funding_account_id=self.card.pk,
            expense_ledger_id=self.category.pk, business_cents=10000, personal_cents=0,
        )
        return capture

    def test_refund_previewed_before_a_correction_is_refused_and_records_nothing(self):
        capture = self.confirmed_capture()
        before = journal_snapshot()
        refund_request = uuid.uuid4()
        refund_facts = dict(
            request_id=refund_request, destination_account_id=self.card.pk,
            received_on=timezone.localdate(), amount_cents=4000, business_cents=4000,
            personal_cents=0, reason="Vendor credited part",
        )
        stale_plan = refunds.prepare_expense_refund(capture.pk, **refund_facts)

        correction_request = uuid.uuid4()
        correction_facts = dict(
            request_id=correction_request, classification="mixed",
            funding_account_id=self.card.pk, expense_ledger_id=self.category.pk,
            business_cents=6000, personal_cents=4000,
            effective_date=timezone.localdate(), reason="Split was wrong",
        )
        correction_plan = prepare_expense_correction(capture.pk, **correction_facts)
        confirm_expense_correction(
            capture.pk, actor="m5-005-owner", expected_digest=correction_plan.digest,
            **correction_facts,
        )

        with self.assertRaises(ExpenseRefundError) as refused:
            refunds.confirm_expense_refund(
                capture.pk, actor="m5-005-owner", expected_digest=stale_plan.digest,
                **refund_facts,
            )
        self.assertIn("preview changed", str(refused.exception).lower())
        self.assertEqual(ExpenseRefund.objects.count(), 0)
        # The refusal added nothing: the correction's rows are exactly what stands.
        # The correction boundary posts its reversal and replacement as consecutive
        # revisions of the same event, each with its own posting record.
        added = diff_snapshots(before, journal_snapshot())
        self.assertEqual(len(added["entries"]), 2)
        self.assertEqual(len(added["postings"]), 2)

    def test_replaying_a_confirmed_correction_returns_the_recorded_row_once(self):
        capture = self.confirmed_capture()
        before = journal_snapshot()
        request_id = uuid.uuid4()
        facts = dict(
            request_id=request_id, classification="mixed",
            funding_account_id=self.card.pk, expense_ledger_id=self.category.pk,
            business_cents=6000, personal_cents=4000,
            effective_date=timezone.localdate(), reason="Split was wrong",
        )
        plan = prepare_expense_correction(capture.pk, **facts)
        first = confirm_expense_correction(
            capture.pk, actor="m5-005-owner", expected_digest=plan.digest, **facts
        )
        replay = confirm_expense_correction(
            capture.pk, actor="m5-005-owner", expected_digest=plan.digest, **facts
        )
        self.assertEqual(first.pk, replay.pk)
        self.assertEqual(ExpenseCorrection.objects.count(), 1)
        self.assertEqual(
            JournalEntry.objects.filter(reverses__isnull=False).count(), 1,
            "the same target was reversed exactly once",
        )
        self.assertEqual(len(diff_snapshots(before, journal_snapshot())["entries"]), 2)

    def test_replaying_a_confirmed_refund_returns_the_recorded_row_once(self):
        capture = self.confirmed_capture()
        before = journal_snapshot()
        request_id = uuid.uuid4()
        facts = dict(
            request_id=request_id, destination_account_id=self.card.pk,
            received_on=timezone.localdate(), amount_cents=4000, business_cents=4000,
            personal_cents=0, reason="Vendor credited part",
        )
        plan = refunds.prepare_expense_refund(capture.pk, **facts)
        first = refunds.confirm_expense_refund(
            capture.pk, actor="m5-005-owner", expected_digest=plan.digest, **facts
        )
        replay = refunds.confirm_expense_refund(
            capture.pk, actor="m5-005-owner", expected_digest=plan.digest, **facts
        )
        self.assertEqual(first.pk, replay.pk)
        self.assertEqual(ExpenseRefund.objects.count(), 1)
        self.assertEqual(diff_snapshots(before, journal_snapshot())["entries"][0][1],
                         f"evt-expense-refund-{request_id}")
        self.assertEqual(len(diff_snapshots(before, journal_snapshot())["entries"]), 1)

    def test_the_same_request_id_with_changed_facts_is_refused_not_overwritten(self):
        capture = self.confirmed_capture()
        before = journal_snapshot()
        request_id = uuid.uuid4()
        facts = dict(
            request_id=request_id, destination_account_id=self.card.pk,
            received_on=timezone.localdate(), amount_cents=4000, business_cents=4000,
            personal_cents=0, reason="Vendor credited part",
        )
        plan = refunds.prepare_expense_refund(capture.pk, **facts)
        recorded = refunds.confirm_expense_refund(
            capture.pk, actor="m5-005-owner", expected_digest=plan.digest, **facts
        )
        with self.assertRaises(ExpenseRefundError) as refused:
            refunds.confirm_expense_refund(
                capture.pk, actor="m5-005-owner", expected_digest=plan.digest,
                **{**facts, "amount_cents": 5000, "business_cents": 5000},
            )
        self.assertIn("already recorded", str(refused.exception))
        recorded.refresh_from_db()
        self.assertEqual(recorded.amount_cents, 4000)
        self.assertEqual(ExpenseRefund.objects.count(), 1)
        self.assertEqual(len(diff_snapshots(before, journal_snapshot())["entries"]), 1)

    def test_link_then_invoice_then_refund_capacity_uses_the_recorded_refund(self):
        capture = self.confirmed_capture()
        purchase = link_expense_to_purchase(capture.pk, client_id=self.customer.pk)
        self.assertEqual(get_purchase_recovery(purchase)["state"], "unbilled")
        request_id = uuid.uuid4()
        facts = dict(
            request_id=request_id, destination_account_id=self.card.pk,
            received_on=timezone.localdate(), amount_cents=10000, business_cents=10000,
            personal_cents=0, reason="Vendor refunded everything",
        )
        plan = refunds.prepare_expense_refund(capture.pk, **facts)
        refunds.confirm_expense_refund(
            capture.pk, actor="m5-005-owner", expected_digest=plan.digest, **facts
        )
        capacity = refunds.refund_capacity(capture.pk)
        self.assertEqual(capacity["remaining"], (0, 0, 0))
        with self.assertRaises(ExpenseRefundError):
            refunds.prepare_expense_refund(
                capture.pk, **{**facts, "request_id": uuid.uuid4(), "amount_cents": 1}
            )
