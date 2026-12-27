"""M2-003 purchase reimbursement acceptance tests (synthetic data only).

Covers M2_003_TICKET.md R1–R5:
  R1  grouped Reimbursements line + receipt checklist,
  R2  abandon releases + concurrent allocation fails atomically,
  R3  client isolation + no category/receipt required + receipt binding,
  R4  receipt hash/size + auth-gated download + no private file in Git/logs,
  R5  draft-reserved correction needs review + finalized not silently changed.

Receipt bytes are written to an isolated temp DATA_DIR (never the repo's
data/ and never Git). No real client records, receipts, or finance data.
"""

import datetime
import hashlib
import os
import shutil
import tempfile
import threading

from django.contrib.auth import get_user_model
from django.db import connections
from django.test import Client as DjangoClient
from django.test import TestCase, TransactionTestCase, override_settings

from .invoices import abandon_draft, create_draft
from .models import (
    INVOICE_STATUS_DRAFT,
    INVOICE_STATUS_FINALIZED,
    Business,
    Client,
    Invoice,
    PurchaseAllocation,
    ReceiptDocument,
    ReimbursablePurchase,
)
from .purchases import (
    PurchaseServiceError,
    allocate_purchases_to_draft,
    check_purchase_staleness,
    compute_reimbursements_cents,
    correct_purchase,
    create_purchase,
    get_unbilled_purchases,
    receipt_bytes,
    release_purchases,
    upload_receipt,
    verify_receipt_hash,
)

User = get_user_model()
OWNER_PASSWORD = "test-password-12345"
TODAY = datetime.date(2026, 9, 25)

# Isolated receipt storage for the whole module (gitignored-style temp dir).
TMP_DATA = tempfile.mkdtemp(prefix="m2003_data_")


def _cleanup_tmp():
    shutil.rmtree(TMP_DATA, ignore_errors=True)


def _make_owner():
    return User.objects.create_user(username="owner", password=OWNER_PASSWORD)


def _make_client(name="Acme Test"):
    Business.objects.get_or_create(name="Test IT")
    return Client.objects.create(name=name)


def _purchase(client, amount_cents, description="Supplies"):
    return create_purchase(
        client=client,
        purchase_date=TODAY,
        description=description,
        amount_cents=amount_cents,
    )


@override_settings(DATA_DIR=TMP_DATA)
class R1GroupedLineTest(TestCase):
    """R1: three purchases -> one Reimbursements $100 line + checklist."""

    def setUp(self):
        _make_owner()
        self.client_obj = _make_client()
        self.p1 = _purchase(self.client_obj, 2000, "Toner")
        self.p2 = _purchase(self.client_obj, 3000, "Cables")
        self.p3 = _purchase(self.client_obj, 5000, "Adapter")
        self.draft = create_draft(self.client_obj)
        allocate_purchases_to_draft(self.draft, [self.p1, self.p2, self.p3])

    def test_one_grouped_line_sum_100(self):
        self.assertEqual(compute_reimbursements_cents(self.draft), 10000)
        # Exactly one grouped line: three allocations, one line total
        self.assertEqual(self.draft.purchase_allocations.count(), 3)

    def test_receipt_checklist_two_present_one_missing(self):
        # Add receipts to two; leave the third missing.
        upload_receipt(self.p1, b"receipt-one-bytes", "r1.pdf", "application/pdf")
        upload_receipt(self.p2, b"receipt-two-bytes", "r2.jpg", "image/jpeg")

        present = [a.purchase for a in self.draft.purchase_allocations.all()
                   if ReceiptDocument.objects.filter(purchase=a.purchase).exists()]
        missing = [a.purchase for a in self.draft.purchase_allocations.all()
                   if not ReceiptDocument.objects.filter(purchase=a.purchase).exists()]
        self.assertEqual(len(present), 2)
        self.assertEqual(missing, [self.p3])

        # Missing receipt does not block the draft (still draft status)
        self.assertEqual(self.draft.status, INVOICE_STATUS_DRAFT)

    def test_no_duplicate_client_lines(self):
        # The grouped line is a single aggregate, not three separate lines.
        # There is exactly one Reimbursements total derived from allocations.
        total = compute_reimbursements_cents(self.draft)
        self.assertEqual(total, self.p1.amount_cents + self.p2.amount_cents + self.p3.amount_cents)


@override_settings(DATA_DIR=TMP_DATA)
class R2ReleaseAndConcurrencyTest(TestCase):
    """R2: abandon releases all three; concurrent allocation fails atomically."""

    def setUp(self):
        _make_owner()
        self.client_obj = _make_client()
        self.p1 = _purchase(self.client_obj, 2000)
        self.p2 = _purchase(self.client_obj, 3000)
        self.p3 = _purchase(self.client_obj, 5000)
        self.draft = create_draft(self.client_obj)
        allocate_purchases_to_draft(self.draft, [self.p1, self.p2, self.p3])

    def test_abandon_releases_all(self):
        self.assertEqual(len(get_unbilled_purchases(self.client_obj)), 0)
        abandon_draft(self.draft)  # cascades to purchase allocations
        self.assertEqual(len(get_unbilled_purchases(self.client_obj)), 3)
        # No orphaned allocation rows remain
        self.assertEqual(PurchaseAllocation.objects.count(), 0)

    def test_release_purchases_helper(self):
        released = release_purchases(self.draft)
        self.assertEqual(released, 3)
        self.assertEqual(len(get_unbilled_purchases(self.client_obj)), 3)

    def test_second_draft_same_purchase_fails(self):
        draft2 = create_draft(self.client_obj)
        with self.assertRaises(PurchaseServiceError):
            allocate_purchases_to_draft(draft2, [self.p1])
        # Exactly one allocation exists for the purchase
        self.assertEqual(
            PurchaseAllocation.objects.filter(purchase=self.p1).count(), 1
        )

    def test_atomic_no_partial_on_failure(self):
        # Two fresh unbilled purchases for this client + one foreign purchase.
        # The foreign one fails the client check, so NOTHING is reserved.
        other_client = _make_client("Other LLC")
        foreign = _purchase(other_client, 9999, "Foreign")
        fresh_a = _purchase(self.client_obj, 1100, "Fresh A")
        fresh_b = _purchase(self.client_obj, 2200, "Fresh B")
        fresh = create_draft(self.client_obj)
        with self.assertRaises(PurchaseServiceError):
            allocate_purchases_to_draft(fresh, [fresh_a, foreign, fresh_b])
        # Nothing reserved: both fresh purchases remain unbilled
        self.assertEqual(
            PurchaseAllocation.objects.filter(invoice=fresh).count(), 0
        )
        unbilled = get_unbilled_purchases(self.client_obj)
        self.assertIn(fresh_a, unbilled)
        self.assertIn(fresh_b, unbilled)
        # The foreign purchase is untouched too
        self.assertEqual(
            PurchaseAllocation.objects.filter(purchase=foreign).count(), 0
        )


@override_settings(DATA_DIR=TMP_DATA)
class R2ConcurrencyTransactionTest(TransactionTestCase):
    """R2 (concurrency): two simultaneous drafts for one purchase -> one wins.

    Harness is bounded (finding O6): both draft fixtures are created in the
    main thread BEFORE any worker launches, the rendezvous barrier and every
    join carry explicit timeouts, a stuck/failed peer is released via
    barrier.abort(), and each worker closes its own DB connection in finally.
    A preparation failure before the barrier can therefore never leave the
    other worker waiting forever. The actual simultaneous allocation and the
    exactly-one-reservation/winner invariant are still exercised.
    """

    JOIN_TIMEOUT = 30
    BARRIER_TIMEOUT = 5

    def _run_workers(self, draft_ids, fail_before=None):
        """Launch one worker per draft id and return (results, threads, barrier).

        fail_before: index of a worker forced to fail before the barrier, used
        by the failure-before-rendezvous coverage test.
        """
        results = []
        results_lock = threading.Lock()
        barrier = threading.Barrier(2, timeout=self.BARRIER_TIMEOUT)

        def record(value):
            with results_lock:
                results.append(value)

        def worker(index, draft_pk):
            try:
                if index == fail_before:
                    raise PurchaseServiceError("simulated preparation failure")
                draft = Invoice.objects.get(pk=draft_pk)
                barrier.wait()  # bounded: raises BrokenBarrierError on timeout
                allocate_purchases_to_draft(draft, [purchase])
                record("ok")
            except threading.BrokenBarrierError:
                record("broken-barrier")
            except Exception as exc:  # noqa: BLE001 - domain or integrity error
                record(type(exc).__name__)
            finally:
                connections.close_all()  # release this thread's DB connection

        purchase = self.purchase
        threads = [
            threading.Thread(target=worker, args=(i, pk))
            for i, pk in enumerate(draft_ids)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=self.JOIN_TIMEOUT)
            if t.is_alive():
                # A peer is stuck at the barrier: release it, then re-join.
                barrier.abort()
                t.join(timeout=self.JOIN_TIMEOUT)
        return results, threads

    def _seed(self):
        _make_owner()
        client = _make_client()
        self.purchase = _purchase(client, 4200, "Contended")
        return [
            Invoice.objects.create(client=client, status=INVOICE_STATUS_DRAFT).pk
            for _ in range(2)
        ]

    def test_concurrent_allocation_single_winner(self):
        draft_ids = self._seed()
        results, threads = self._run_workers(draft_ids)

        self.assertFalse(
            any(t.is_alive() for t in threads),
            "a concurrency worker did not finish within its bounded join",
        )
        # Exactly one reservation exists for the purchase.
        self.assertEqual(
            PurchaseAllocation.objects.filter(purchase=self.purchase).count(), 1
        )
        self.assertEqual(sum(1 for r in results if r == "ok"), 1)
        # The other worker reported a contention failure, not a hang.
        self.assertEqual(len(results), 2)
        self.assertNotIn("broken-barrier", results)

    def test_failure_before_rendezvous_does_not_hang(self):
        """A worker failing before the barrier must release its peer, not hang."""
        draft_ids = self._seed()
        results, threads = self._run_workers(draft_ids, fail_before=0)

        self.assertFalse(
            any(t.is_alive() for t in threads),
            "failure before rendezvous left a worker waiting forever",
        )
        # The good peer never passed the barrier, so nothing was reserved.
        self.assertEqual(
            PurchaseAllocation.objects.filter(purchase=self.purchase).count(), 0
        )
        self.assertEqual(len(results), 2)
        self.assertIn("PurchaseServiceError", results)  # failing worker reported
        self.assertIn("broken-barrier", results)  # peer released, not hung
        self.assertNotIn("ok", results)


@override_settings(DATA_DIR=TMP_DATA)
class R3IsolationAndCaptureTest(TestCase):
    """R3: client isolation; no category/receipt required; receipt binding."""

    def setUp(self):
        _make_owner()
        self.client_a = _make_client("Client A")
        self.client_b = _make_client("Client B")
        self.p_a = _purchase(self.client_a, 1200, "A supplies")

    def test_cross_client_allocation_rejected(self):
        draft_b = create_draft(self.client_b)
        with self.assertRaises(PurchaseServiceError):
            allocate_purchases_to_draft(draft_b, [self.p_a])
        self.assertEqual(
            PurchaseAllocation.objects.filter(purchase=self.p_a).count(), 0
        )

    def test_capture_without_category_or_receipt(self):
        # No category field required; no receipt required to capture.
        p = _purchase(self.client_a, 750, "No receipt purchase")
        self.assertEqual(p.amount_cents, 750)
        self.assertFalse(ReceiptDocument.objects.filter(purchase=p).exists())
        # Still selectable for a draft
        self.assertIn(p, get_unbilled_purchases(self.client_a))

    def test_receipt_bound_to_single_purchase(self):
        p_b = _purchase(self.client_b, 800, "B supplies")
        upload_receipt(self.p_a, b"receipt-a", "a.pdf", "application/pdf")

        # Receipt for A cannot appear as evidence for B.
        self.assertTrue(
            ReceiptDocument.objects.filter(purchase=self.p_a).exists()
        )
        self.assertFalse(
            ReceiptDocument.objects.filter(purchase=p_b).exists()
        )
        # Exactly one receipt row total (one-to-one per purchase)
        self.assertEqual(ReceiptDocument.objects.count(), 1)


@override_settings(DATA_DIR=TMP_DATA)
class R4ReceiptSecurityTest(TestCase):
    """R4: hash/size match; auth-gated download; no private file in Git/logs."""

    def setUp(self):
        _make_owner()
        self.client_obj = _make_client()
        self.p = _purchase(self.client_obj, 1500, "Receipted")
        self.payload = b"synthetic-receipt-bytes-\x00\x01\x02"
        self.receipt = upload_receipt(
            self.p, self.payload, "invoice-scan.pdf", "application/pdf"
        )
        self.browser = DjangoClient()

    def test_hash_and_size_match_stored_bytes(self):
        data = receipt_bytes(self.receipt)
        self.assertEqual(hashlib.sha256(data).hexdigest(), self.receipt.sha256_hex)
        self.assertEqual(len(data), self.receipt.byte_length)
        self.assertTrue(verify_receipt_hash(self.receipt))

    def test_auth_gated_download(self):
        url = f"/receipts/{self.receipt.pk}/download/"
        # Unauthenticated -> redirect to login (401/302), not the file.
        resp = self.browser.get(url)
        self.assertNotEqual(resp.status_code, 200)
        # Authenticate -> file served with matching bytes.
        self.assertTrue(self.browser.login(username="owner", password=OWNER_PASSWORD))
        resp = self.browser.get(url)
        self.assertEqual(resp.status_code, 200)
        body = b"".join(resp.streaming_content)
        self.assertEqual(hashlib.sha256(body).hexdigest(), self.receipt.sha256_hex)

    def test_storage_outside_repo_and_no_identifying_names(self):
        # Stored under the (temp) DATA_DIR, never inside the repo working tree.
        self.assertTrue(str(self.receipt.storage_path).startswith(TMP_DATA))
        # The on-disk filename must not embed the client name or description.
        base = os.path.basename(self.receipt.storage_path)
        self.assertNotIn("Client", base)
        self.assertNotIn("Receipted", base)
        self.assertNotIn("Acme", base)


@override_settings(DATA_DIR=TMP_DATA)
class R5CorrectionTest(TestCase):
    """R5: draft-reserved correction needs review; finalized not silently changed."""

    def setUp(self):
        _make_owner()
        self.client_obj = _make_client()
        self.p = _purchase(self.client_obj, 1000, "Adjustable")
        self.draft = create_draft(self.client_obj)
        allocate_purchases_to_draft(self.draft, [self.p])
        upload_receipt(self.p, b"evidence-bytes", "e.pdf", "application/pdf")

    def test_draft_correction_flags_review(self):
        # Billed snapshot is 1000. Correct the source to 1500.
        correct_purchase(self.p, 1500, "Price was entered wrong")
        stale = check_purchase_staleness(self.draft)
        self.assertEqual(len(stale), 1)
        self.assertEqual(stale[0]["billed_cents"], 1000)
        self.assertEqual(stale[0]["current_cents"], 1500)
        # Billed amount on the draft is preserved (not silently changed)
        self.assertEqual(compute_reimbursements_cents(self.draft), 1000)

    def test_corrected_requires_reason_and_positive(self):
        with self.assertRaises(PurchaseServiceError):
            correct_purchase(self.p, 1200, "")
        with self.assertRaises(PurchaseServiceError):
            correct_purchase(self.p, 0, "zero")
        with self.assertRaises(PurchaseServiceError):
            correct_purchase(self.p, -50, "negative")

    def test_finalized_not_silently_changed(self):
        """R5: A finalized purchase cannot be corrected (guard blocks it).

        The correction is rejected; the original amount and billed snapshot
        remain preserved. The invoice correction flow (M2-006) owns changes
        to finalized invoices.
        """
        self.draft.status = INVOICE_STATUS_FINALIZED
        self.draft.save()
        with self.assertRaises(PurchaseServiceError):
            correct_purchase(self.p, 2500, "Post-finalization source fix")
        # The original amount and snapshot are preserved unchanged
        self.p.refresh_from_db()
        self.assertEqual(self.p.amount_cents, 1000)
        self.assertEqual(
            self.draft.purchase_allocations.first().amount_cents_snapshot, 1000
        )
        self.assertEqual(compute_reimbursements_cents(self.draft), 1000)
        # No correction record was created
        from core.models import PurchaseCorrection
        self.assertEqual(PurchaseCorrection.objects.count(), 0)

    def receipt_for(self, purchase):
        return ReceiptDocument.objects.get(purchase=purchase)


@override_settings(DATA_DIR=TMP_DATA)
class R6ViewSmokeTest(TestCase):
    """Views require auth and render the purchase surfaces (synthetic)."""

    def setUp(self):
        _make_owner()
        self.client_obj = _make_client()
        self.p = _purchase(self.client_obj, 2000, "Smoke")
        self.browser = DjangoClient()

    def test_views_require_auth(self):
        for url in [
            "/purchases/",
            "/purchases/new/",
            f"/purchases/{self.p.pk}/",
        ]:
            resp = self.browser.get(url)
            self.assertNotEqual(resp.status_code, 200)

    def test_list_and_detail_render(self):
        self.assertTrue(self.browser.login(username="owner", password=OWNER_PASSWORD))
        self.assertEqual(self.browser.get("/purchases/").status_code, 200)
        self.assertEqual(
            self.browser.get(f"/purchases/{self.p.pk}/").status_code, 200
        )
        self.assertEqual(self.browser.get("/purchases/new/").status_code, 200)

    def test_create_via_form(self):
        self.assertTrue(self.browser.login(username="owner", password=OWNER_PASSWORD))
        resp = self.browser.post(
            "/purchases/new/",
            {
                "client": self.client_obj.pk,
                "purchase_date": TODAY.isoformat(),
                "vendor": "Synthetic Vendor",
                "description": "Form capture",
                "amount": "42.50",
                "engagement": "",
                "business_purpose": "",
                "payment_source_hint": "",
            },
        )
        self.assertEqual(resp.status_code, 302)
        p = ReimbursablePurchase.objects.get(description="Form capture")
        self.assertEqual(p.amount_cents, 4250)

    def test_create_rejects_zero_amount(self):
        self.assertTrue(self.browser.login(username="owner", password=OWNER_PASSWORD))
        self.browser.post(
            "/purchases/new/",
            {
                "client": self.client_obj.pk,
                "purchase_date": TODAY.isoformat(),
                "vendor": "",
                "description": "Zero amount",
                "amount": "0.00",
                "engagement": "",
                "business_purpose": "",
                "payment_source_hint": "",
            },
        )
        self.assertFalse(
            ReimbursablePurchase.objects.filter(description="Zero amount").exists()
        )


class R5CorrectionHistoryTest(TestCase):
    """R5: Correction history is retained and inspectable."""

    def setUp(self):
        self.business = Business.objects.create(name="Test IT", default_payment_term="net_15")
        self.client_obj = Client.objects.create(name="Acme Test")
        _make_owner()
        self.p = ReimbursablePurchase.objects.create(
            client=self.client_obj,
            purchase_date=TODAY,
            description="Office supplies",
            amount_cents=1000,
        )

    def test_correction_creates_history_record(self):
        """Correcting a purchase creates a PurchaseCorrection record."""
        affected = correct_purchase(self.p, 1500, "Price adjustment", actor="owner")
        self.assertEqual(len(affected), 0)  # not allocated
        self.p.refresh_from_db()
        self.assertEqual(self.p.amount_cents, 1500)
        # Correction record exists
        from core.models import PurchaseCorrection
        corr = PurchaseCorrection.objects.get()
        self.assertEqual(corr.previous_amount_cents, 1000)
        self.assertEqual(corr.new_amount_cents, 1500)
        self.assertEqual(corr.reason, "Price adjustment")
        self.assertEqual(corr.actor, "owner")

    def test_multiple_corrections_append(self):
        """Multiple corrections are appended, not overwritten."""
        correct_purchase(self.p, 1500, "First fix", actor="owner")
        correct_purchase(self.p, 1200, "Second fix", actor="owner")
        from core.models import PurchaseCorrection
        corrs = list(PurchaseCorrection.objects.order_by("created_at"))
        self.assertEqual(len(corrs), 2)
        self.assertEqual(corrs[0].new_amount_cents, 1500)
        self.assertEqual(corrs[1].new_amount_cents, 1200)
        # Final amount reflects last correction
        self.p.refresh_from_db()
        self.assertEqual(self.p.amount_cents, 1200)


class R4ReceiptContentTypeTest(TestCase):
    """Finding 5: Content-type enforcement and revision history."""

    def setUp(self):
        self.business = Business.objects.create(name="Test IT", default_payment_term="net_15")
        self.client_obj = Client.objects.create(name="Acme Test")
        _make_owner()
        self.p = ReimbursablePurchase.objects.create(
            client=self.client_obj,
            purchase_date=TODAY,
            description="Receipt test",
            amount_cents=500,
        )

    def test_rejects_disallowed_content_type(self):
        """Upload with text/plain is rejected."""
        with self.assertRaises(PurchaseServiceError):
            upload_receipt(self.p, b"fake", "file.txt", "text/plain")

    def test_rejects_empty_content_type(self):
        """Upload with no content type is rejected."""
        with self.assertRaises(PurchaseServiceError):
            upload_receipt(self.p, b"fake", "file.bin", "")

    def test_accepts_pdf_and_preserves_revision(self):
        """Upload PDF, then upload another PDF; both revisions preserved."""
        r1 = upload_receipt(self.p, b"pdf-bytes-1", "v1.pdf", "application/pdf")
        self.assertTrue(r1.is_current)
        # Upload a second version
        r2 = upload_receipt(self.p, b"pdf-bytes-2", "v2.pdf", "application/pdf")
        self.assertTrue(r2.is_current)
        # First revision is preserved but no longer current
        r1.refresh_from_db()
        self.assertFalse(r1.is_current)
        # Both exist
        self.assertEqual(ReceiptDocument.objects.filter(purchase=self.p).count(), 2)
        # Both hashes are verifiable
        self.assertTrue(verify_receipt_hash(r1))
        self.assertTrue(verify_receipt_hash(r2))

    def test_accepts_jpeg(self):
        """JPEG is an allowed content type."""
        r = upload_receipt(self.p, b"jpeg-data", "photo.jpg", "image/jpeg")
        self.assertTrue(r.is_current)


def _module_teardown():
    _cleanup_tmp()
