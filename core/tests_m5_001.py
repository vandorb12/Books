"""M5-001 expense capture and evidence acceptance tests (synthetic data only).

Covers the M5_ROADMAP.md "First dispatch draft" acceptance list:
  A1  Save with the required fields (date, vendor or description, positive
      amount, business purpose per M0_SCOPE.md); reload from the Needs Review
      queue; then add a receipt.
  A2  Retrying the same capture request does not duplicate; a separate
      intentional purchase of the same amount is kept.
  A3  Invalid amounts are rejected (service and form level).
  A4  Receipt upload/read access is owner-authenticated only; a failed upload
      leaves the capture retryable with no broken receipt link — including a
      write that put partial bytes on disk before failing, and a receipt
      directory that cannot be created.
  A5  Existing M2 purchase/receipt flows keep working (linked capture sees
      the purchase's receipt); capture and attachment create zero journal
      entries.
  A6  Migration 0044 backfill: every existing ReimbursablePurchase gets one
      linked capture, the rerun never duplicates, and reverse removes only
      the backfilled captures. Older purchases that never recorded a business
      purpose backfill without one and stay in Needs Review.
  A7  Same capture token with changed facts is refused and the saved capture
      is preserved; an identical replay still returns the existing ID.

All records are synthetic. Receipt bytes are written to an isolated temp
DATA_DIR (never the repo's data/ and never Git).
"""

import datetime
import importlib
import tempfile
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError
from django.test import TestCase, override_settings
from django.urls import reverse

from .expenses import (
    CaptureConflictError,
    ExpenseServiceError,
    capture_expense,
    ensure_capture_for_purchase,
    get_expense_captures,
    get_needs_review_captures,
    new_capture_token,
    upload_capture_receipt,
    verify_capture_receipt_hash,
)
from .models import (
    OWNERSHIP_BUSINESS,
    Client,
    ExpenseCapture,
    ExpenseCategory,
    ExpenseReceiptFile,
    FinancialAccount,
    JournalEntry,
    PaymentSource,
    PostingRecord,
    ReimbursablePurchase,
)
from .purchases import create_purchase, upload_receipt

SAMPLE_PDF = b"%PDF-1.4 synthetic M5-001 receipt\n%%EOF\n"
SAMPLE_PDF_V2 = b"%PDF-1.4 synthetic M5-001 receipt v2\n%%EOF\n"


def _partial_write_then_fail(self, data):
    """Stand-in for Path.write_bytes that lands partial bytes, then fails.

    Simulates a storage failure in the middle of a write: some bytes reach
    the file before the OSError, which is the case a cleanup must handle.
    """
    with open(str(self), "wb") as fh:
        fh.write(data[: max(1, len(data) // 2)])
    raise OSError("simulated interrupted write")


def _mkdir_then_fail(self, *args, **kwargs):
    """Stand-in for Path.mkdir: the receipt directory cannot be created."""
    raise OSError("simulated permission denied on the receipt directory")


class ReceiptDirMixin:
    """Point DATA_DIR at an isolated temp directory for receipt storage."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data_dir = Path(tmp.name)
        patcher = override_settings(DATA_DIR=self.data_dir)
        patcher.enable()
        self.addCleanup(patcher.disable)

    def receipt_files(self):
        """Names of every file the protected receipt directory holds."""
        return sorted(p.name for p in (self.data_dir / "receipts").glob("*"))


# --- A1/A2/A3/A7: capture service --------------------------------------------

CAPTURE_FACTS = {
    "capture_date": datetime.date(2026, 11, 21),
    "amount_cents": 4200,
    "vendor": "Print shop",
    "description": "",
    "business_purpose": "Client workstation toner",
}


class ExpenseCaptureServiceTest(ReceiptDirMixin, TestCase):
    def test_capture_with_required_fields_only(self):
        """Date + vendor + positive cents + purpose is enough; Needs Review."""
        capture, created = capture_expense(
            capture_token=new_capture_token(),
            capture_date=datetime.date(2026, 11, 20),
            amount_cents=2599,
            vendor="Office Depot",
            business_purpose="Client lab replacement mouse",
        )
        self.assertTrue(created)
        self.assertEqual(capture.amount_cents, 2599)
        self.assertIsInstance(capture.amount_cents, int)
        self.assertEqual(capture.business_purpose, "Client lab replacement mouse")
        self.assertEqual(capture.review_status, "needs_review")
        self.assertEqual(capture.category_id, None)
        self.assertEqual(capture.payment_source_id, None)
        self.assertFalse(capture.has_current_evidence)
        # Queue reload (A1): the capture is visible without remembering it.
        queue = get_needs_review_captures()
        self.assertEqual([c.pk for c in queue], [capture.pk])
        self.assertEqual(len(get_expense_captures()), 1)

    def test_business_purpose_is_required_at_capture(self):
        """M0_SCOPE.md names business purpose as part of a quick capture."""
        for bad in ("", "   ", "\n\t ", None):
            with self.subTest(purpose=bad):
                with self.assertRaises(ExpenseServiceError):
                    capture_expense(
                        capture_token=new_capture_token(),
                        capture_date=datetime.date(2026, 11, 20),
                        amount_cents=1500,
                        vendor="Electronics shop",
                        business_purpose=bad,
                    )
        self.assertEqual(ExpenseCapture.objects.count(), 0)

    def test_capture_creates_zero_journal_entries(self):
        """Capture is evidence only: no JournalEntry, no PostingRecord."""
        capture, _ = capture_expense(
            capture_token=new_capture_token(),
            capture_date=datetime.date(2026, 11, 20),
            amount_cents=1200,
            vendor="Hardware store",
            description="Cat5e cable",
            business_purpose="Office re-cabling job",
        )
        upload_capture_receipt(capture, SAMPLE_PDF, "cable.pdf", "application/pdf")
        self.assertEqual(JournalEntry.objects.count(), 0)
        self.assertEqual(PostingRecord.objects.count(), 0)

    def test_retry_same_token_returns_existing_capture(self):
        """A replayed capture request never duplicates the capture."""
        token = new_capture_token()
        first, created1 = capture_expense(capture_token=token, **CAPTURE_FACTS)
        second, created2 = capture_expense(capture_token=token, **CAPTURE_FACTS)
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(ExpenseCapture.objects.count(), 1)

    def test_same_amount_new_token_is_a_separate_intentional_purchase(self):
        """Two distinct tokens with identical facts are two real captures."""
        a, _ = capture_expense(capture_token=new_capture_token(), **CAPTURE_FACTS)
        b, _ = capture_expense(capture_token=new_capture_token(), **CAPTURE_FACTS)
        self.assertNotEqual(a.pk, b.pk)
        self.assertEqual(ExpenseCapture.objects.count(), 2)
        self.assertEqual(len(get_needs_review_captures()), 2)

    def test_invalid_amounts_rejected(self):
        """Zero, negative, non-numeric, and missing amounts never persist."""
        for bad in (0, -500, "abc", None, 12.5):
            with self.subTest(amount=bad):
                with self.assertRaises(ExpenseServiceError):
                    capture_expense(
                        capture_token=new_capture_token(),
                        capture_date=datetime.date(2026, 11, 22),
                        amount_cents=bad,
                        vendor="Shop",
                        business_purpose="Client site supplies",
                    )
        self.assertEqual(ExpenseCapture.objects.count(), 0)

    def test_vendor_or_description_required(self):
        with self.assertRaises(ExpenseServiceError):
            capture_expense(
                capture_token=new_capture_token(),
                capture_date=datetime.date(2026, 11, 22),
                amount_cents=900,
                business_purpose="Client site supplies",
            )
        self.assertEqual(ExpenseCapture.objects.count(), 0)

    def test_receipt_can_be_added_after_capture(self):
        """A1: capture first, attach the receipt later; hash verifiable."""
        capture, _ = capture_expense(
            capture_token=new_capture_token(),
            capture_date=datetime.date(2026, 11, 19),
            amount_cents=1750,
            vendor="Coffee supply",
            business_purpose="Client site visit coffee",
        )
        self.assertFalse(capture.has_current_evidence)
        receipt = upload_capture_receipt(
            capture, SAMPLE_PDF, "coffee.pdf", "application/pdf"
        )
        capture.refresh_from_db()
        self.assertTrue(capture.has_current_evidence)
        self.assertEqual(receipt.byte_length, len(SAMPLE_PDF))
        self.assertTrue(verify_capture_receipt_hash(receipt))
        # Stored under DATA_DIR/receipts (protected app data, not Git).
        stored = Path(receipt.storage_path)
        self.assertTrue(stored.exists())
        self.assertEqual(stored.read_bytes(), SAMPLE_PDF)
        self.assertIn("receipts", stored.parts)
        # Purpose came in at capture; the rest of the review list is unchanged.
        self.assertNotIn("receipt", capture.missing_review_items)
        self.assertNotIn("purpose", capture.missing_review_items)
        self.assertIn("category", capture.missing_review_items)
        self.assertIn("payment source", capture.missing_review_items)


# --- A7: same token, changed facts -------------------------------------------


class CaptureReplayConflictTest(ReceiptDirMixin, TestCase):
    """A replayed token is a retry only when the facts still match."""

    def test_changed_facts_are_refused_and_the_saved_capture_is_kept(self):
        category = ExpenseCategory.objects.create(name="Synthetic M5 category")
        source = PaymentSource.objects.create(
            name="Synthetic business card", ownership=OWNERSHIP_BUSINESS
        )
        account = FinancialAccount.objects.create(
            name="Synthetic business checking",
            account_type="checking",
            ownership=OWNERSHIP_BUSINESS,
        )
        token = new_capture_token()
        saved, created = capture_expense(capture_token=token, **CAPTURE_FACTS)
        self.assertTrue(created)

        variants = {
            "amount": {"amount_cents": 4300},
            "date": {"capture_date": datetime.date(2026, 11, 22)},
            "vendor": {"vendor": "Print shoppe"},
            "description": {"description": "Toner cartridge"},
            "purpose": {"business_purpose": "Office party supplies"},
            "category": {"category": category},
            "payment source": {"payment_source": source},
            "funding account": {"funding_account": account},
        }
        for label, override in variants.items():
            with self.subTest(changed=label):
                facts = dict(CAPTURE_FACTS)
                facts.update(override)
                with self.assertRaises(CaptureConflictError) as cm:
                    capture_expense(capture_token=token, **facts)
                # The refusal names the capture that already exists.
                self.assertEqual(cm.exception.capture.pk, saved.pk)
                self.assertIn(f"capture {saved.pk}", str(cm.exception))
                # The saved capture is untouched: same row, same facts.
                saved.refresh_from_db()
                self.assertEqual(ExpenseCapture.objects.count(), 1)
                self.assertEqual(saved.amount_cents, 4200)
                self.assertEqual(saved.capture_date, datetime.date(2026, 11, 21))
                self.assertEqual(saved.vendor, "Print shop")
                self.assertEqual(saved.description, "")
                self.assertEqual(saved.business_purpose, "Client workstation toner")
                self.assertIsNone(saved.category_id)
                self.assertIsNone(saved.payment_source_id)
                self.assertIsNone(saved.funding_account_id)
                self.assertEqual(saved.review_status, "needs_review")
        self.assertEqual(JournalEntry.objects.count(), 0)
        self.assertEqual(PostingRecord.objects.count(), 0)

    def test_identical_replay_still_returns_the_existing_id_after_a_refusal(self):
        token = new_capture_token()
        saved, _ = capture_expense(capture_token=token, **CAPTURE_FACTS)
        changed = dict(CAPTURE_FACTS, amount_cents=9999)
        with self.assertRaises(CaptureConflictError):
            capture_expense(capture_token=token, **changed)
        again, created = capture_expense(capture_token=token, **CAPTURE_FACTS)
        self.assertFalse(created)
        self.assertEqual(again.pk, saved.pk)
        self.assertEqual(ExpenseCapture.objects.count(), 1)

    def test_replay_with_invalid_facts_is_refused_as_invalid(self):
        """Invalid facts never reach the saved capture, token or not."""
        token = new_capture_token()
        saved, _ = capture_expense(capture_token=token, **CAPTURE_FACTS)
        for label, override in {
            "blank purpose": {"business_purpose": "   "},
            "zero amount": {"amount_cents": 0},
            "no vendor or description": {"vendor": ""},
        }.items():
            with self.subTest(case=label):
                facts = dict(CAPTURE_FACTS, **override)
                with self.assertRaises(ExpenseServiceError):
                    capture_expense(capture_token=token, **facts)
        saved.refresh_from_db()
        self.assertEqual(ExpenseCapture.objects.count(), 1)
        self.assertEqual(saved.amount_cents, 4200)

    def test_conflict_cannot_overwrite_a_backfilled_purchase_capture(self):
        """A copied historical capture is not editable through a capture form."""
        from django.apps import apps

        client = Client.objects.create(name="Synth Client")
        purchase = create_purchase(
            client, datetime.date(2026, 9, 1), "Network switch", 8900,
            vendor="Network shop",
        )
        migration = importlib.import_module(
            "core.migrations.0044_expensecapture_expensereceiptfile_and_more"
        )
        migration.backfill_captures_for_purchases(apps, None)
        backfilled = ExpenseCapture.objects.get(linked_purchase=purchase)

        with self.assertRaises(CaptureConflictError):
            capture_expense(
                capture_token=backfilled.capture_token,
                capture_date=datetime.date(2026, 9, 1),
                amount_cents=100,
                vendor="Someone else",
                business_purpose="Trying to overwrite a saved capture",
            )
        backfilled.refresh_from_db()
        purchase.refresh_from_db()
        self.assertEqual(backfilled.amount_cents, 8900)
        self.assertEqual(backfilled.linked_purchase_id, purchase.pk)
        self.assertEqual(purchase.amount_cents, 8900)
        self.assertEqual(ExpenseCapture.objects.count(), 1)

    def test_concurrent_replay_with_changed_facts_is_refused_too(self):
        """The IntegrityError race path applies the same refusal rule."""
        token = new_capture_token()
        saved, _ = capture_expense(capture_token=token, **CAPTURE_FACTS)

        real_filter = ExpenseCapture.objects.filter
        seen = []

        def racing_filter(*args, **kwargs):
            seen.append(1)
            if len(seen) == 1:
                # The pre-check does not see the row another request just
                # committed, so the insert hits the unique token constraint.
                return ExpenseCapture.objects.none()
            return real_filter(*args, **kwargs)

        racing_facts = dict(CAPTURE_FACTS, amount_cents=4300)
        with mock.patch.object(ExpenseCapture.objects, "filter", side_effect=racing_filter), \
                mock.patch.object(ExpenseCapture, "save", side_effect=IntegrityError("token used")):
            with self.assertRaises(CaptureConflictError) as cm:
                capture_expense(capture_token=token, **racing_facts)
        self.assertEqual(cm.exception.capture.pk, saved.pk)
        self.assertEqual(ExpenseCapture.objects.count(), 1)
        saved.refresh_from_db()
        self.assertEqual(saved.amount_cents, 4200)


# --- A4: evidence failure behavior -------------------------------------------


class ExpenseReceiptFailureTest(ReceiptDirMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.capture, _ = capture_expense(
            capture_token=new_capture_token(),
            capture_date=datetime.date(2026, 11, 23),
            amount_cents=3100,
            vendor="Cable supplier",
            business_purpose="Client wiring run",
        )

    def test_disallowed_content_type_leaves_no_link_and_stays_retryable(self):
        with self.assertRaises(ExpenseServiceError):
            upload_capture_receipt(
                self.capture, b"MZ executable", "tool.exe", "application/x-msdownload"
            )
        self.assertEqual(ExpenseReceiptFile.objects.count(), 0)
        self.assertFalse(self.capture.has_current_evidence)
        # Retry with a valid receipt succeeds.
        receipt = upload_capture_receipt(
            self.capture, SAMPLE_PDF, "real.pdf", "application/pdf"
        )
        self.assertTrue(receipt.is_current)
        self.capture.refresh_from_db()
        self.assertTrue(self.capture.has_current_evidence)

    def test_oversized_receipt_rejected(self):
        big = b"x" * (10 * 1024 * 1024 + 1)
        with self.assertRaises(ExpenseServiceError):
            upload_capture_receipt(self.capture, big, "big.pdf", "application/pdf")
        self.assertEqual(ExpenseReceiptFile.objects.count(), 0)

    def test_storage_write_failure_leaves_no_broken_link(self):
        """Disk failure: no row, no orphan file, capture unchanged, retry OK."""
        with mock.patch(
            "pathlib.Path.write_bytes", side_effect=OSError("disk full")
        ):
            with self.assertRaises(ExpenseServiceError) as cm:
                upload_capture_receipt(
                    self.capture, SAMPLE_PDF, "gone.pdf", "application/pdf"
                )
        self.assertIn("Receipt storage failed", str(cm.exception))
        self.assertEqual(ExpenseReceiptFile.objects.count(), 0)
        self.assertEqual(self.receipt_files(), [])
        self.assertFalse(self.capture.has_current_evidence)
        # The upload form remains meaningful: a retry now succeeds.
        receipt = upload_capture_receipt(
            self.capture, SAMPLE_PDF, "retry.pdf", "application/pdf"
        )
        self.assertTrue(verify_capture_receipt_hash(receipt))

    def test_partial_write_is_cleaned_and_prior_evidence_retained(self):
        """A write that lands partial bytes before failing cleans up after it."""
        prior = upload_capture_receipt(
            self.capture, SAMPLE_PDF, "v1.pdf", "application/pdf"
        )
        prior_path = Path(prior.storage_path)
        self.assertEqual(self.receipt_files(), [prior_path.name])

        with mock.patch("pathlib.Path.write_bytes", _partial_write_then_fail):
            with self.assertRaises(ExpenseServiceError) as cm:
                upload_capture_receipt(
                    self.capture, SAMPLE_PDF_V2, "v2.pdf", "application/pdf"
                )
        self.assertIn("Receipt storage failed", str(cm.exception))
        self.assertIn("partial", str(cm.exception).lower())
        # Only the earlier receipt exists, still current and intact.
        self.assertEqual(ExpenseReceiptFile.objects.count(), 1)
        prior.refresh_from_db()
        self.assertTrue(prior.is_current)
        self.assertEqual(prior_path.read_bytes(), SAMPLE_PDF)
        self.assertTrue(verify_capture_receipt_hash(prior))
        self.capture.refresh_from_db()
        self.assertTrue(self.capture.has_current_evidence)
        # Nothing the failed attempt wrote is left behind.
        self.assertEqual(self.receipt_files(), [prior_path.name])
        self.assertFalse(any(name.endswith(".uploading") for name in self.receipt_files()))

        # And the capture is still retryable: the new upload supersedes cleanly.
        second = upload_capture_receipt(
            self.capture, SAMPLE_PDF_V2, "v2.pdf", "application/pdf"
        )
        prior.refresh_from_db()
        self.assertTrue(second.is_current)
        self.assertFalse(prior.is_current)
        self.assertEqual(self.capture.receipts.count(), 2)
        self.assertTrue(verify_capture_receipt_hash(second))

    def test_receipt_directory_failure_is_visible_and_retryable(self):
        """A receipt folder that cannot be opened is a visible, retryable failure."""
        with mock.patch("pathlib.Path.mkdir", _mkdir_then_fail):
            with self.assertRaises(ExpenseServiceError) as cm:
                upload_capture_receipt(
                    self.capture, SAMPLE_PDF, "note.pdf", "application/pdf"
                )
        self.assertIn("Receipt storage is unavailable", str(cm.exception))
        self.assertIn("upload again", str(cm.exception))
        self.assertEqual(ExpenseReceiptFile.objects.count(), 0)
        self.assertFalse(self.capture.has_current_evidence)
        # Once storage works again, the same upload succeeds.
        receipt = upload_capture_receipt(
            self.capture, SAMPLE_PDF, "note.pdf", "application/pdf"
        )
        self.assertTrue(receipt.is_current)
        self.assertTrue(verify_capture_receipt_hash(receipt))

    def test_record_failure_removes_orphan_file(self):
        """If the DB row cannot be written, the just-written file is removed."""
        with mock.patch.object(
            ExpenseReceiptFile.objects, "create", side_effect=RuntimeError("db down")
        ):
            with self.assertRaises(RuntimeError):
                upload_capture_receipt(
                    self.capture, SAMPLE_PDF, "orphan.pdf", "application/pdf"
                )
        self.assertEqual(ExpenseReceiptFile.objects.count(), 0)
        self.assertEqual(self.receipt_files(), [])
        # Still retryable.
        receipt = upload_capture_receipt(
            self.capture, SAMPLE_PDF, "retry.pdf", "application/pdf"
        )
        self.capture.refresh_from_db()
        self.assertTrue(self.capture.has_current_evidence)
        self.assertTrue(receipt.is_current)

    def test_replacement_preserves_previous_revision(self):
        first = upload_capture_receipt(
            self.capture, SAMPLE_PDF, "v1.pdf", "application/pdf"
        )
        second = upload_capture_receipt(
            self.capture, SAMPLE_PDF_V2, "v2.pdf", "application/pdf"
        )
        first.refresh_from_db()
        self.assertFalse(first.is_current)
        self.assertTrue(second.is_current)
        self.assertEqual(self.capture.receipts.count(), 2)
        self.assertEqual(self.capture.current_evidence.pk, second.pk)


# --- A4: access control -------------------------------------------------------


class ExpenseAccessTest(ReceiptDirMixin, TestCase):
    """Every capture/evidence page requires the signed-in owner."""

    def test_anonymous_access_redirected_to_login(self):
        capture, _ = capture_expense(
            capture_token=new_capture_token(),
            capture_date=datetime.date(2026, 11, 24),
            amount_cents=100,
            vendor="Test",
            business_purpose="Synthetic test purchase",
        )
        receipt = upload_capture_receipt(
            capture, SAMPLE_PDF, "a.pdf", "application/pdf"
        )
        urls = [
            reverse("expense_capture_list"),
            reverse("expense_capture_create"),
            reverse("expense_capture_detail", args=[capture.pk]),
            reverse("expense_capture_upload_receipt", args=[capture.pk]),
            reverse("expense_receipt_download", args=[receipt.pk]),
        ]
        for url in urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertIn("/accounts/login/", response["Location"])

    def test_owner_can_read_queue_detail_and_download(self):
        get_user_model().objects.create_user("owner", password="synthetic-pw-1")
        self.client.force_login(get_user_model().objects.get(username="owner"))
        capture, _ = capture_expense(
            capture_token=new_capture_token(),
            capture_date=datetime.date(2026, 11, 24),
            amount_cents=100,
            vendor="Test vendor",
            business_purpose="Synthetic test purchase",
        )
        receipt = upload_capture_receipt(
            capture, SAMPLE_PDF, "a.pdf", "application/pdf"
        )
        for url, needle in [
            (reverse("expense_capture_list"), "Test vendor"),
            (reverse("expense_capture_detail", args=[capture.pk]), "Needs Review"),
            (reverse("expense_capture_create"), "Capture an expense"),
        ]:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, needle)
        response = self.client.get(reverse("expense_receipt_download", args=[receipt.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), SAMPLE_PDF)


# --- A1/A2/A3/A4/A7: view flow ------------------------------------------------


class ExpenseCaptureViewFlowTest(ReceiptDirMixin, TestCase):
    def setUp(self):
        super().setUp()
        get_user_model().objects.create_user("owner", password="synthetic-pw-1")
        self.client.force_login(get_user_model().objects.get(username="owner"))

    def _post_capture(self, token, amount="19.99", vendor="Office Depot",
                      purpose="Client workstation supplies"):
        return self.client.post(
            reverse("expense_capture_create"),
            {
                "capture_token": token,
                "capture_date": "2026-11-25",
                "vendor": vendor,
                "description": "",
                "amount": amount,
                "business_purpose": purpose,
                "category": "",
                "payment_source": "",
                "funding_account": "",
            },
        )

    def test_form_capture_stores_exact_cents_and_queues_for_review(self):
        response = self._post_capture(new_capture_token())
        self.assertEqual(response.status_code, 302)
        capture = ExpenseCapture.objects.get()
        self.assertEqual(capture.amount_cents, 1999)  # exact cents, not float
        self.assertEqual(capture.business_purpose, "Client workstation supplies")
        self.assertEqual(capture.review_status, "needs_review")
        self.assertRedirects(response, reverse("expense_capture_detail", args=[capture.pk]))
        # Reload from the queue.
        listing = self.client.get(reverse("expense_capture_list"))
        self.assertContains(listing, "Office Depot")
        self.assertContains(listing, "Needs Review")

    def test_form_requires_a_business_purpose(self):
        for bad in ("", "   "):
            with self.subTest(purpose=bad):
                response = self._post_capture(new_capture_token(), purpose=bad)
                self.assertEqual(response.status_code, 200)  # form re-rendered
                self.assertContains(response, "This field is required")
                self.assertEqual(ExpenseCapture.objects.count(), 0)

    def test_form_resubmit_with_same_token_does_not_duplicate(self):
        token = new_capture_token()
        self._post_capture(token)
        first_pk = ExpenseCapture.objects.get().pk
        response = self._post_capture(token)  # e.g. browser resubmit
        self.assertEqual(ExpenseCapture.objects.count(), 1)
        self.assertRedirects(
            response, reverse("expense_capture_detail", args=[first_pk])
        )

    def test_form_resubmit_with_changed_facts_is_refused(self):
        """Same form token, edited amount: refused, original kept, retry path shown."""
        token = new_capture_token()
        self._post_capture(token)
        saved_pk = ExpenseCapture.objects.get().pk

        response = self._post_capture(token, amount="24.50", vendor="Changed vendor")
        self.assertEqual(response.status_code, 200)  # re-rendered, not a silent success
        self.assertEqual(ExpenseCapture.objects.count(), 1)
        saved = ExpenseCapture.objects.get()
        self.assertEqual(saved.pk, saved_pk)
        self.assertEqual(saved.amount_cents, 1999)
        self.assertEqual(saved.vendor, "Office Depot")
        self.assertContains(response, "already saved")
        # The page points at the capture that exists instead of losing it.
        detail_url = reverse("expense_capture_detail", args=[saved_pk])
        self.assertContains(response, detail_url)
        # A corrected resubmit of the same form still replays cleanly.
        retry = self._post_capture(token)
        self.assertRedirects(retry, detail_url)
        self.assertEqual(ExpenseCapture.objects.count(), 1)

    def test_new_form_after_capture_allows_same_amount_again(self):
        self._post_capture(new_capture_token())
        page = self.client.get(reverse("expense_capture_create"))
        # The fresh form carries a different token, so the same intentional
        # purchase of the same amount is accepted as a separate capture.
        fresh_token = page.context["form"].initial["capture_token"]
        self._post_capture(fresh_token)
        self.assertEqual(ExpenseCapture.objects.count(), 2)

    def test_invalid_amount_re_rendered_without_capture(self):
        for bad in ("0.00", "-3.00", "abc"):
            with self.subTest(amount=bad):
                response = self._post_capture(new_capture_token(), amount=bad)
                self.assertEqual(response.status_code, 200)  # form re-rendered
                self.assertEqual(ExpenseCapture.objects.count(), 0)

    def test_receipt_upload_via_view_then_download(self):
        capture, _ = capture_expense(
            capture_token=new_capture_token(),
            capture_date=datetime.date(2026, 11, 25),
            amount_cents=800,
            vendor="Stationery",
            business_purpose="Client deliverable printing",
        )
        response = self.client.post(
            reverse("expense_capture_upload_receipt", args=[capture.pk]),
            {"receipt_file": SimpleUploadedFile("note.pdf", SAMPLE_PDF, "application/pdf")},
        )
        receipt = ExpenseReceiptFile.objects.get()
        self.assertRedirects(response, reverse("expense_capture_detail", args=[capture.pk]))
        self.assertTrue(receipt.is_current)
        detail = self.client.get(reverse("expense_capture_detail", args=[capture.pk]))
        self.assertContains(detail, "verified")
        download = self.client.get(reverse("expense_receipt_download", args=[receipt.pk]))
        self.assertEqual(b"".join(download.streaming_content), SAMPLE_PDF)

    def test_bad_upload_via_view_leaves_capture_retryable(self):
        capture, _ = capture_expense(
            capture_token=new_capture_token(),
            capture_date=datetime.date(2026, 11, 25),
            amount_cents=800,
            vendor="Stationery",
            business_purpose="Client deliverable printing",
        )
        self.client.post(
            reverse("expense_capture_upload_receipt", args=[capture.pk]),
            {
                "receipt_file": SimpleUploadedFile(
                    "bad.exe", b"MZ", content_type="application/x-msdownload"
                )
            },
        )
        self.assertEqual(ExpenseReceiptFile.objects.count(), 0)
        capture.refresh_from_db()
        self.assertFalse(capture.has_current_evidence)
        # Detail page still offers the upload form for a visible retry.
        detail = self.client.get(reverse("expense_capture_detail", args=[capture.pk]))
        self.assertContains(detail, "Attach receipt")
        # Retry with a valid file now works.
        self.client.post(
            reverse("expense_capture_upload_receipt", args=[capture.pk]),
            {"receipt_file": SimpleUploadedFile("ok.pdf", SAMPLE_PDF, "application/pdf")},
        )
        self.assertEqual(ExpenseReceiptFile.objects.count(), 1)

    def test_partial_storage_failure_via_view_is_visible_and_retryable(self):
        """Route level: a half-written upload shows a recovery path, keeps the old receipt."""
        capture, _ = capture_expense(
            capture_token=new_capture_token(),
            capture_date=datetime.date(2026, 11, 25),
            amount_cents=900,
            vendor="Parts counter",
            business_purpose="Client bench repair part",
        )
        prior = upload_capture_receipt(
            capture, SAMPLE_PDF, "v1.pdf", "application/pdf"
        )
        prior_path = Path(prior.storage_path)

        with mock.patch("pathlib.Path.write_bytes", _partial_write_then_fail):
            response = self.client.post(
                reverse("expense_capture_upload_receipt", args=[capture.pk]),
                {"receipt_file": SimpleUploadedFile("v2.pdf", SAMPLE_PDF_V2, "application/pdf")},
                follow=True,
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Receipt storage failed")
        self.assertContains(response, "Replace receipt")  # retry path still on the page
        self.assertEqual(ExpenseReceiptFile.objects.count(), 1)
        prior.refresh_from_db()
        self.assertTrue(prior.is_current)
        self.assertEqual(prior_path.read_bytes(), SAMPLE_PDF)
        self.assertEqual(self.receipt_files(), [prior_path.name])

        # Retry through the same route succeeds and preserves the earlier version.
        retry = self.client.post(
            reverse("expense_capture_upload_receipt", args=[capture.pk]),
            {"receipt_file": SimpleUploadedFile("v2.pdf", SAMPLE_PDF_V2, "application/pdf")},
        )
        self.assertRedirects(retry, reverse("expense_capture_detail", args=[capture.pk]))
        self.assertEqual(ExpenseReceiptFile.objects.count(), 2)
        self.assertEqual(len(self.receipt_files()), 2)
        prior.refresh_from_db()
        self.assertFalse(prior.is_current)
        capture.refresh_from_db()
        self.assertTrue(capture.has_current_evidence)

    def test_receipt_directory_failure_via_view_is_visible_and_retryable(self):
        """Route level: an unusable receipt folder never becomes a server error."""
        capture, _ = capture_expense(
            capture_token=new_capture_token(),
            capture_date=datetime.date(2026, 11, 25),
            amount_cents=900,
            vendor="Parts counter",
            business_purpose="Client bench repair part",
        )
        with mock.patch("pathlib.Path.mkdir", _mkdir_then_fail):
            response = self.client.post(
                reverse("expense_capture_upload_receipt", args=[capture.pk]),
                {"receipt_file": SimpleUploadedFile("note.pdf", SAMPLE_PDF, "application/pdf")},
                follow=True,
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Receipt storage is unavailable")
        self.assertContains(response, "Attach receipt")
        self.assertEqual(ExpenseReceiptFile.objects.count(), 0)
        capture.refresh_from_db()
        self.assertFalse(capture.has_current_evidence)
        # The retry path works once storage is available again.
        self.client.post(
            reverse("expense_capture_upload_receipt", args=[capture.pk]),
            {"receipt_file": SimpleUploadedFile("note.pdf", SAMPLE_PDF, "application/pdf")},
        )
        self.assertEqual(ExpenseReceiptFile.objects.count(), 1)

    def test_home_page_shows_needs_review_count(self):
        capture_expense(
            capture_token=new_capture_token(),
            capture_date=datetime.date(2026, 11, 25),
            amount_cents=1500,
            vendor="Visible from home",
            business_purpose="Client site supplies",
        )
        response = self.client.get(reverse("home"))
        self.assertContains(response, "1 in Needs Review")


# --- A6: migration 0044 backfill + shared identity -----------------------------


class ExpenseCaptureBackfillTest(ReceiptDirMixin, TestCase):
    def _migration(self):
        return importlib.import_module(
            "core.migrations.0044_expensecapture_expensereceiptfile_and_more"
        )

    def _make_purchases(self):
        client = Client.objects.create(name="Synth Client")
        return [
            create_purchase(client, datetime.date(2026, 9, 1), "Adapter", 12500, vendor="Micro Center"),
            create_purchase(client, datetime.date(2026, 9, 2), "Cable", 2500),
        ]

    def test_backfill_links_one_capture_per_existing_purchase(self):
        from django.apps import apps

        purchases = self._make_purchases()
        self.assertEqual(ExpenseCapture.objects.count(), 0)
        self._migration().backfill_captures_for_purchases(apps, None)
        self.assertEqual(ExpenseCapture.objects.count(), len(purchases))
        for purchase in purchases:
            capture = ExpenseCapture.objects.get(linked_purchase=purchase)
            self.assertEqual(capture.capture_date, purchase.purchase_date)
            self.assertEqual(capture.amount_cents, purchase.amount_cents)
            self.assertEqual(capture.description, purchase.description)
            self.assertEqual(capture.vendor, purchase.vendor)
            self.assertEqual(capture.review_status, "needs_review")
            self.assertEqual(
                capture.capture_token, f"m5-001-backfill-purchase-{purchase.pk}"
            )
        # The purchase keeps all of its own rows untouched.
        self.assertEqual(ReimbursablePurchase.objects.count(), len(purchases))

    def test_backfill_tolerates_purchases_missing_facts(self):
        """Legacy purchases with no recorded purpose still backfill and stay reviewable."""
        from django.apps import apps

        client = Client.objects.create(name="Synth Client")
        # No vendor and no business purpose recorded in 2023.
        legacy = create_purchase(client, datetime.date(2023, 4, 5), "Unknown purchase", 4321)
        self.assertEqual(legacy.business_purpose, "")
        self._migration().backfill_captures_for_purchases(apps, None)
        capture = ExpenseCapture.objects.get(linked_purchase=legacy)
        self.assertEqual(capture.business_purpose, "")
        self.assertEqual(capture.vendor, "")
        self.assertEqual(capture.amount_cents, 4321)
        self.assertEqual(capture.review_status, "needs_review")
        # The missing facts are visible rather than invented.
        self.assertIn("purpose", capture.missing_review_items)
        self.assertIn("category", capture.missing_review_items)
        self.assertIn("payment source", capture.missing_review_items)
        self.assertIn(capture.pk, [c.pk for c in get_needs_review_captures()])

    def test_backfill_copies_a_recorded_purpose(self):
        from django.apps import apps

        client = Client.objects.create(name="Synth Client")
        purchase = create_purchase(
            client, datetime.date(2026, 9, 3), "Server RAM", 30000,
            vendor="Memory vendor", business_purpose="Client server memory upgrade",
        )
        self._migration().backfill_captures_for_purchases(apps, None)
        capture = ExpenseCapture.objects.get(linked_purchase=purchase)
        self.assertEqual(capture.business_purpose, "Client server memory upgrade")
        self.assertNotIn("purpose", capture.missing_review_items)

    def test_backfill_rerun_never_duplicates(self):
        from django.apps import apps

        self._make_purchases()
        self._migration().backfill_captures_for_purchases(apps, None)
        count_after_first = ExpenseCapture.objects.count()
        self._migration().backfill_captures_for_purchases(apps, None)
        self.assertEqual(ExpenseCapture.objects.count(), count_after_first)

    def test_backfill_reverse_removes_only_backfilled_captures(self):
        from django.apps import apps

        self._make_purchases()
        self._migration().backfill_captures_for_purchases(apps, None)
        manual, _ = capture_expense(
            capture_token=new_capture_token(),
            capture_date=datetime.date(2026, 10, 1),
            amount_cents=700,
            vendor="Manual capture",
            business_purpose="Client bench supplies",
        )
        self._migration().reverse_backfill(apps, None)
        self.assertEqual(ExpenseCapture.objects.count(), 1)
        self.assertEqual(ExpenseCapture.objects.get().pk, manual.pk)
        # Purchases survive the reverse (their facts were copied, not moved).
        self.assertEqual(ReimbursablePurchase.objects.count(), 2)

    def test_ensure_capture_for_purchase_is_idempotent(self):
        purchase = self._make_purchases()[0]
        capture, created = ensure_capture_for_purchase(purchase)
        self.assertTrue(created)
        again, created2 = ensure_capture_for_purchase(purchase)
        self.assertFalse(created2)
        self.assertEqual(capture.pk, again.pk)
        self.assertEqual(ExpenseCapture.objects.count(), 1)

    def test_ensure_capture_for_purchase_tolerates_missing_purpose(self):
        """The M5-003 seam must not fail on a legacy purchase lacking a purpose."""
        client = Client.objects.create(name="Synth Client")
        purchase = create_purchase(client, datetime.date(2024, 1, 8), "Old part", 1234)
        capture, created = ensure_capture_for_purchase(purchase)
        self.assertTrue(created)
        self.assertEqual(capture.business_purpose, "")
        self.assertIn("purpose", capture.missing_review_items)

    def test_linked_capture_sees_purchase_receipt_evidence(self):
        """A5 compatibility: existing purchase receipt flows still work."""
        purchase = self._make_purchases()[0]
        receipt = upload_receipt(purchase, SAMPLE_PDF, "adapter.pdf", "application/pdf")
        capture, _ = ensure_capture_for_purchase(purchase)
        self.assertTrue(capture.has_current_evidence)
        # The purchase detail page (legacy flow) still renders with its receipt.
        get_user_model().objects.create_user("owner", password="synthetic-pw-1")
        self.client.force_login(get_user_model().objects.get(username="owner"))
        response = self.client.get(reverse("purchase_detail", args=[purchase.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "adapter.pdf")
        # Legacy download still serves the bytes.
        download = self.client.get(reverse("receipt_download", args=[receipt.pk]))
        self.assertEqual(b"".join(download.streaming_content), SAMPLE_PDF)

    def test_capture_and_backfill_never_touch_journal(self):
        from django.apps import apps

        self._make_purchases()
        self._migration().backfill_captures_for_purchases(apps, None)
        capture_expense(
            capture_token=new_capture_token(),
            capture_date=datetime.date(2026, 11, 26),
            amount_cents=999,
            vendor="No posting",
            business_purpose="Client test supplies",
        )
        self.assertEqual(JournalEntry.objects.count(), 0)
        self.assertEqual(PostingRecord.objects.count(), 0)

    def test_makemigrations_detects_no_model_changes(self):
        import io

        from django.core.management import call_command

        out, err = io.StringIO(), io.StringIO()
        call_command("makemigrations", "core", "--check", "--dry-run", stdout=out, stderr=err)
        self.assertIn("No changes detected", out.getvalue() + err.getvalue())
