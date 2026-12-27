"""Purchase reimbursement domain service (M2-003).

Controlling documents: M2_003_TICKET.md, M0_SCOPE.md (Expenses),
M0_INVOICE_CONTRACT.md (Draft), M0_TECHNICAL_PLAN.md (protected document
storage, source hashes), M0_ACCEPTANCE.md A-10, DECISIONS.md
(DEC-BILL-REIMB-001, economic event once).

Provides:
- create_purchase: capture a dated client purchase (integer cents, no ledger)
- get_unbilled_purchases: purchases not reserved by any invoice
- get_draft_purchases / compute_reimbursements_cents: grouped-line inputs
- allocate_purchases_to_draft: atomically reserve purchases for a draft
- release_purchases: release purchases from a draft (abandon path)
- correct_purchase: auditable source amount correction (snapshot preserved)
- check_purchase_staleness: detect draft-reserved amount changes
- purchase_billing_blocker: why a linked purchase must not be billed yet
  (M5 final blocker: vendor refunds, a corrected split, an ambiguous posting chain)
- review_billing_blocker / review_billing_blocker_reason: the one current-basis
  criteria, and its plain wording, behind the reimbursement link, the expense
  capture page and the billing guard
- partition_unbilled_purchases / check_purchase_billing_blockers: the same answer
  for the invoice selection list and for a draft that already reserves purchases
- upload_receipt / receipt_bytes / verify_receipt_hash: protected storage
- attach_capture_receipt_to_purchase: share one stored receipt between an
  ExpenseCapture and a purchase as metadata rows (M5-003 common identity)

Boundary: no ledger posting, no bank CSV matching, no Bill.com, no tax, no
M5 expense classification. A purchase is a source economic event, not an
income event. The same purchase may not appear on two active drafts/finals.
The billing blocker reads the linked expense's recorded review, refund and
correction facts and never writes, posts or alters anything: it only stops new
billing, and it never touches an already-issued invoice, its allocation or its PDF.
"""

import hashlib
import uuid
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Max, Sum

from .models import (
    INVOICE_STATUS_DRAFT,
    INVOICE_STATUS_FINALIZED,
    INVOICE_STATUS_SUBMITTED,
    ExpenseCapture,
    ExpenseRefund,
    ExpenseReview,
    PostingRecord,
    PurchaseAllocation,
    PurchaseCorrection,
    ReceiptDocument,
    ReimbursablePurchase,
)
from .db_conflicts import is_serialization_conflict

RECEIPT_MAX_BYTES = 10 * 1024 * 1024  # 10 MB
RECEIPT_ALLOWED_CONTENT_TYPES = {
    "application/pdf": ".pdf",
    "image/jpeg": ".jpg",
    "image/png": ".png",
}


class PurchaseServiceError(ValidationError):
    """Domain-level error for purchase operations."""


def _receipt_dir() -> Path:
    d = Path(settings.DATA_DIR) / "receipts"
    d.mkdir(parents=True, exist_ok=True)
    return d


# --- Capture ----------------------------------------------------------------


def create_purchase(
    client,
    purchase_date,
    description,
    amount_cents,
    engagement=None,
    vendor="",
    business_purpose="",
    payment_source_hint="",
) -> ReimbursablePurchase:
    """Capture a dated client purchase for reimbursement.

    - amount_cents must be a positive integer (zero/negative rejected).
    - Manual capture does not post a ledger event.
    - No receipt or category is required before capture.
    """
    try:
        cents = int(amount_cents)
    except (TypeError, ValueError):
        raise PurchaseServiceError("Purchase amount must be a whole-cent integer.")
    if cents <= 0:
        raise PurchaseServiceError("Purchase amount must be positive (no zero or negative).")
    if not description or not str(description).strip():
        raise PurchaseServiceError("A purchase description is required.")

    purchase = ReimbursablePurchase(
        client=client,
        engagement=engagement,
        purchase_date=purchase_date,
        vendor=(vendor or "").strip(),
        description=str(description).strip(),
        amount_cents=cents,
        business_purpose=(business_purpose or "").strip(),
        payment_source_hint=(payment_source_hint or "").strip(),
    )
    purchase.full_clean()
    purchase.save()
    return purchase


# --- Listing ----------------------------------------------------------------


def get_unbilled_purchases(client) -> list[ReimbursablePurchase]:
    """Purchases for a client not reserved by any invoice (draft or final)."""
    return list(
        ReimbursablePurchase.objects.filter(client=client, allocations=None)
        .select_related("client", "engagement")
        .order_by("-purchase_date", "-created_at")
    )


def get_draft_purchases(invoice) -> list[PurchaseAllocation]:
    """Purchase allocations on this invoice (any status), ordered by date."""
    return list(
        PurchaseAllocation.objects.filter(invoice=invoice)
        .select_related("purchase", "purchase__client", "purchase__engagement")
        .order_by("purchase__purchase_date", "created_at")
    )


def compute_reimbursements_cents(invoice) -> int:
    """Sum of purchase allocation snapshots for this invoice (one line)."""
    total = PurchaseAllocation.objects.filter(invoice=invoice).aggregate(s=Sum("amount_cents_snapshot"))
    return total["s"] or 0


# --- Allocation -------------------------------------------------------------


def allocate_purchases_to_draft(invoice, purchases) -> list[PurchaseAllocation]:
    """Atomically reserve purchases for a draft invoice.

    - Invoice must be in draft status.
    - Each purchase must belong to the invoice's client (no cross-client billing).
    - Each purchase must not already be reserved by any invoice.
    - Each purchase must be billable from its own current records
      (``purchase_billing_blocker``). The submitted instances are only a hint:
      the blocker and the reserved amount come from the database row re-read
      inside this transaction immediately before the allocation is written, so a
      vendor refund or a corrected split recorded after the owner opened the
      selection page cannot slip into an invoice.
    - On any failure, nothing is reserved (atomic).
    """
    if invoice.status != INVOICE_STATUS_DRAFT:
        raise PurchaseServiceError(
            f"Cannot allocate: invoice is '{invoice.status}', not 'draft'."
        )
    if invoice.abandoned_at is not None:
        raise PurchaseServiceError(
            "This replacement was abandoned. Resume it before adding or changing lines."
        )
    if not purchases:
        raise PurchaseServiceError("Select at least one purchase.")

    # Pre-validate: client ownership, existing reservations and the current
    # billing blocker (clear errors before anything is written).
    for p in purchases:
        if p.client_id != invoice.client_id:
            raise PurchaseServiceError(
                f"Cannot allocate: purchase belongs to {p.client.name}, "
                f"not {invoice.client.name}."
            )
        if p.legacy_invoices.filter(reviewed_at__isnull=False).exclude(evidence_label="pdf_only").exists() or PurchaseAllocation.objects.filter(purchase=p).exists():
            raise PurchaseServiceError(
                "Cannot allocate: a selected purchase is already reserved by "
                "another invoice."
            )
        blocked = purchase_billing_blocker(p)
        if blocked is not None:
            raise PurchaseServiceError(blocked)

    # Source of truth: the unique constraint on PurchaseAllocation.purchase.
    created = []
    try:
        with transaction.atomic():
            for p in purchases:
                # Fresh row, fresh review/refund/correction facts: what the owner
                # saw on the selection page is not authority for what is reserved.
                fresh = ReimbursablePurchase.objects.select_related("client").get(pk=p.pk)
                blocked = purchase_billing_blocker(fresh)
                if blocked is not None:
                    raise PurchaseServiceError(blocked)
                if PurchaseAllocation.objects.filter(purchase=fresh).exists():
                    raise PurchaseServiceError(
                        "A selected purchase is already reserved by another invoice."
                    )
                alloc = PurchaseAllocation.objects.create(
                    invoice=invoice,
                    purchase=fresh,
                    amount_cents_snapshot=fresh.amount_cents,
                )
                created.append(alloc)
    except IntegrityError:
        raise PurchaseServiceError(
            "A selected purchase is already reserved by another invoice."
        )
    except OperationalError as exc:
        # SQLite refused this write because another committed write made this
        # transaction's read snapshot stale (core/db_conflicts.py). Nothing was
        # reserved; the owner re-reads the current records and decides again.
        if not is_serialization_conflict(exc):
            raise
        raise PurchaseServiceError(
            "The expense records behind a selected purchase changed while this "
            "reservation was being made, so nothing was added. Reload the "
            "available expenses and choose again."
        ) from exc
    return created


def release_purchases(invoice) -> int:
    """Release a draft's purchase reservations. Returns count released.

    Abandoning a draft deletes the invoice, which cascades to its
    PurchaseAllocation rows and releases the purchases. This helper is the
    explicit per-draft release used when only purchases are removed.
    """
    if invoice.status != INVOICE_STATUS_DRAFT:
        raise PurchaseServiceError(
            f"Cannot release: invoice is '{invoice.status}', not a draft."
        )
    deleted, _ = PurchaseAllocation.objects.filter(invoice=invoice).delete()
    return deleted


# --- Correction (linked, not silent) ----------------------------------------


@transaction.atomic
def correct_purchase(purchase, new_amount_cents, reason, actor="system") -> list[int]:
    """Auditable source amount correction (R5).

    - new_amount_cents must be positive; a reason is required.
    - A finalized-source guard blocks corrections after the purchase is
      allocated to a finalized/submitted invoice.
    - Creates a PurchaseCorrection record preserving previous amount, new
      amount, reason, actor, and timestamp.
    - The billed amount (allocation snapshot) is preserved; only the source
      changes. A draft-reserved correction surfaces as a needs-review
      mismatch.
    - Returns the list of affected invoice IDs.
    - F3 fix: entire operation is atomic; a failure rolls back both the
      correction record and the source update.
    """
    try:
        cents = int(new_amount_cents)
    except (TypeError, ValueError):
        raise PurchaseServiceError("Corrected amount must be a whole-cent integer.")
    if cents <= 0:
        raise PurchaseServiceError("Corrected amount must be positive.")
    if not reason or not str(reason).strip():
        raise PurchaseServiceError("A correction reason is required.")

    # Finalized-source guard (R5): block correction after finalization
    has_finalized = (
        PurchaseAllocation.objects.filter(purchase=purchase)
        .exclude(invoice__status=INVOICE_STATUS_DRAFT)
        .exists()
    )
    if has_finalized:
        raise PurchaseServiceError(
            "Cannot correct: this purchase is allocated to a finalized or "
            "submitted invoice. Use the invoice correction flow (M2-006)."
        )

    # Re-read from DB to reject stale competing edits (F3 fix)
    fresh = ReimbursablePurchase.objects.get(pk=purchase.pk)
    if fresh.amount_cents != purchase.amount_cents:
        raise PurchaseServiceError(
            "Stale edit detected: the purchase amount changed since this "
            "instance was loaded. Refresh and retry."
        )

    affected = list(
        PurchaseAllocation.objects.filter(purchase=purchase).values_list(
            "invoice_id", flat=True
        )
    )

    # R5: persist the correction record and update the source atomically
    PurchaseCorrection.objects.create(
        purchase=purchase,
        previous_amount_cents=fresh.amount_cents,
        new_amount_cents=cents,
        reason=str(reason).strip(),
        actor=actor,
    )

    purchase.amount_cents = cents
    purchase.full_clean()
    purchase.save(update_fields=["amount_cents", "updated_at"])
    return affected


def check_purchase_staleness(invoice) -> list[dict]:
    """Detect reserved purchases whose source amount changed after reservation.

    Returns a list of dicts {allocation, purchase, billed_cents, current_cents}.
    Empty list = every reserved purchase amount matches its snapshot.
    """
    stale = []
    for alloc in invoice.purchase_allocations.select_related("purchase"):
        if alloc.amount_cents_snapshot != alloc.purchase.amount_cents:
            stale.append(
                {
                    "allocation": alloc,
                    "purchase": alloc.purchase,
                    "billed_cents": alloc.amount_cents_snapshot,
                    "current_cents": alloc.purchase.amount_cents,
                }
            )
    return stale


# --- Billing review blocker (M5 final blocker) ------------------------------


def _linked_review(purchase):
    """(capture, review) for one purchase, or (None, None) when nothing is linked.

    Migration 0044 backfilled one capture for every existing client purchase, so
    a purchase normally has a capture; only a capture whose review was never
    confirmed has no reviewed facts to block on. Read-only.
    """
    capture = ExpenseCapture.objects.filter(linked_purchase_id=purchase.pk).first()
    if capture is None:
        return None, None
    review = ExpenseReview.objects.filter(capture_id=capture.pk).first()
    return capture, review


def review_billing_blocker(capture, review, amount_cents) -> dict | None:
    """Why a reviewed expense no longer supports billing ``amount_cents`` as a
    wholly business client recharge, or ``None`` when it does.

    This is the shared criteria behind both owner-facing answers:
    ``purchase_billing_blocker`` (billing an existing purchase) and the
    reimbursement link guard in ``core.expense_reimbursements`` (turning a
    reviewed expense into a purchase). Only a capture with an accepted M5 review
    is examined; an unreviewed historical M2 purchase keeps its accepted M2
    billing behaviour, because nothing here infers a split it never recorded.

    A reviewed linked expense stops supporting billing when it no longer stands
    as one wholly business charge for the full gross amount being billed:

    * any recorded vendor refund against the reviewed expense — the vendor money
      changed what the business actually paid, and no accepted rule decides what
      part of it should still be recharged to the client;
    * the current recorded basis (the reviewed decision, or its latest auditable
      correction) carrying personal cents, or business cents that are not the
      whole gross amount being billed;
    * an ambiguous posting chain — the current basis has no journal entry, a
      later posting revision stands under the reviewed event key that no recorded
      correction explains, or the basis entry was reversed or replaced.

    Read-only: nothing here writes, posts, corrects or releases anything, and an
    already-issued invoice, its allocation history or its rendered PDF is never
    changed by a blocker.
    """
    refunds = list(ExpenseRefund.objects.filter(review=review).order_by("received_on", "pk"))
    if refunds:
        return {
            "kind": "vendor_refunds",
            "capture": capture,
            "review": review,
            "refund_count": len(refunds),
            "refunded_cents": sum(r.amount_cents for r in refunds),
            "refunded_business_cents": sum(r.business_cents for r in refunds),
            "refunded_personal_cents": sum(r.personal_cents for r in refunds),
            "latest_refund_date": refunds[-1].received_on,
        }

    # The current basis is exactly the one the refund and correction services use:
    # the latest auditable correction, or the reviewed decision when there is none.
    from .expense_refunds import _current_basis

    basis_row, basis_posting, basis_total, basis_business, basis_personal, *_ = _current_basis(review)
    corrected = basis_row is not review

    if basis_personal > 0 or basis_business != amount_cents:
        return {
            "kind": "not_wholly_business",
            "capture": capture,
            "review": review,
            "basis_row": basis_row,
            "corrected": corrected,
            "basis_total_cents": basis_total,
            "basis_business_cents": basis_business,
            "basis_personal_cents": basis_personal,
        }

    ambiguous = None
    if basis_posting is None or basis_posting.entry_id is None:
        ambiguous = (
            "the current posting for this expense carries no journal entry"
        )
    else:
        latest_revision = (
            PostingRecord.objects.filter(event_key=review.event_key)
            .aggregate(current=Max("revision"))["current"]
        )
        if latest_revision is None or latest_revision != basis_posting.revision:
            ambiguous = (
                f"posting revision {latest_revision} is the newest posting under event "
                f"{review.event_key}, while the recorded basis is revision "
                f"{basis_posting.revision}: a posting moved on without a recorded correction"
            )
        elif basis_posting.entry.reversed_by.exists() or basis_posting.entry.replaced_by.exists():
            ambiguous = (
                "the journal entry behind the current basis has been reversed or replaced by a "
                "later entry no recorded correction explains"
            )
    if ambiguous is not None:
        return {
            "kind": "posting_chain_ambiguous",
            "capture": capture,
            "review": review,
            "chain_detail": ambiguous,
        }
    return None


def review_billing_blocker_reason(blocked) -> str:
    """Plain language for a ``review_billing_blocker`` result, naming the recorded facts.

    Both owner-facing answers that decide whether a billing action is offered — the
    reimbursement page and the expense capture page — word the refusal with this, so
    they cannot describe one decision differently, and the owner reads the reason
    before submitting rather than after. The names and figures match the kinds
    ``core.expense_reimbursements`` raises with, which add the action the owner cannot
    yet take. Read-only.
    """
    if blocked["kind"] == "vendor_refunds":
        return (
            f"This expense carries {blocked['refund_count']} recorded vendor refund(s) "
            f"totalling {blocked['refunded_cents']} cents "
            f"({blocked['refunded_business_cents']} business / "
            f"{blocked['refunded_personal_cents']} personal), most recently received on "
            f"{blocked['latest_refund_date']}. The vendor money changed what the business "
            "actually paid, so the amount to recharge is undecided until that refund is "
            "reviewed."
        )
    if blocked["kind"] == "not_wholly_business":
        basis_row = blocked["basis_row"]
        source = (
            f"correction {basis_row.request_id} (effective {basis_row.effective_date})"
            if blocked["corrected"]
            else "the confirmed review"
        )
        return (
            f"This expense now records {blocked['basis_total_cents']} cents through {source} as "
            f"{blocked['basis_business_cents']} cents business and "
            f"{blocked['basis_personal_cents']} cents personal. Only a wholly business amount "
            "can be added to client billing."
        )
    return (
        f"{blocked['chain_detail']}. Until that is reviewed, the books cannot show what part "
        "of this expense is a wholly business cost."
    )


def purchase_billing_blocker(purchase) -> str | None:
    """Plain-language reason this purchase must not be billed yet, or ``None``.

    Each blocked case is a Needs Review item with the specific recorded facts
    named, and it is re-read from the database every call. Read-only: the
    purchase, its linked capture, its review, its refunds, its corrections and
    any issued invoice are all left exactly as they are.
    """
    capture, review = _linked_review(purchase)
    if review is None:
        return None
    blocked = review_billing_blocker(capture, review, purchase.amount_cents)
    if blocked is None:
        return None

    subject = (
        f"{purchase.description} ({purchase.purchase_date}, {purchase.client.name}) "
        f"is linked to expense capture #{capture.pk}"
    )
    if blocked["kind"] == "vendor_refunds":
        return (
            f"{subject}, which carries {blocked['refund_count']} recorded vendor refund(s) "
            f"totalling {blocked['refunded_cents']} cents "
            f"({blocked['refunded_business_cents']} business / "
            f"{blocked['refunded_personal_cents']} personal), most recently received on "
            f"{blocked['latest_refund_date']}. The vendor money changed what the business "
            f"actually paid, and no accepted rule decides what part of the "
            f"{purchase.amount_cents} cents this purchase bills should still be recharged to "
            "the client. It stays in Needs Review until that recoverable amount is reviewed, "
            "and it cannot be added to an invoice."
        )
    if blocked["kind"] == "not_wholly_business":
        basis_row = blocked["basis_row"]
        source = (
            f"its correction {basis_row.request_id} (effective {basis_row.effective_date})"
            if blocked["corrected"]
            else "the confirmed review"
        )
        return (
            f"{subject}, and it bills {purchase.amount_cents} cents to the client, but that "
            f"expense now records {blocked['basis_total_cents']} cents through {source} as "
            f"{blocked['basis_business_cents']} cents business and "
            f"{blocked['basis_personal_cents']} cents personal. Only a wholly business amount "
            "may be recharged to a client, so this purchase stays in Needs Review until the "
            "split is reviewed; it cannot be added to an invoice."
        )
    return (
        f"{subject}, but {blocked['chain_detail']}. The books cannot show which "
        f"{purchase.amount_cents} cents this purchase bills is still a wholly business cost, "
        "so it stays in Needs Review and cannot be added to an invoice until the posting "
        "chain is reviewed."
    )


def partition_unbilled_purchases(client) -> tuple[list[ReimbursablePurchase], list[dict]]:
    """Split a client's unbilled purchases into (billable now, blocked with reason).

    ``blocked`` is a list of {purchase, reason} in the same order
    ``get_unbilled_purchases`` returns them, so the invoice expense step can show
    why a purchase is missing from the selectable list instead of silently hiding
    it. Fresh facts are read from the database for every purchase. Read-only.
    """
    billable, blocked = [], []
    for purchase in get_unbilled_purchases(client):
        reason = purchase_billing_blocker(purchase)
        if reason is None:
            billable.append(purchase)
        else:
            blocked.append({"purchase": purchase, "reason": reason})
    return billable, blocked


def check_purchase_billing_blockers(invoice) -> list[dict]:
    """Reserved purchases on this invoice that its own records now block.

    Returns [{allocation, purchase, reason}] for every allocation whose purchase
    is blocked by ``purchase_billing_blocker`` right now — a draft that was
    assembled before a vendor refund or a corrected split is the ordinary case.
    Fresh facts are read from the database. Read-only.
    """
    blocked = []
    for alloc in invoice.purchase_allocations.select_related("purchase", "purchase__client"):
        reason = purchase_billing_blocker(alloc.purchase)
        if reason is not None:
            blocked.append(
                {"allocation": alloc, "purchase": alloc.purchase, "reason": reason}
            )
    return blocked


# --- Receipts (protected storage) -------------------------------------------


def _normalize_receipt_name(filename: str) -> str:
    name = (filename or "receipt").replace("\\", "_").replace("/", "_")
    name = name.lstrip(".") or "receipt"
    if len(name) > 200:
        name = name[-200:]
    return name


def upload_receipt(purchase, file_bytes, filename, content_type) -> ReceiptDocument:
    """Store receipt bytes outside Git and record SHA-256 + byte length.

    - Rejects empty files, files over RECEIPT_MAX_BYTES, and disallowed
      content types (enforced via RECEIPT_ALLOWED_CONTENT_TYPES).
    - Binds the receipt to this purchase. Previous revisions are preserved
      (marked is_current=False) with their original document identities and
      storage paths intact.
    - Served only after owner authentication; never a public URL.
    """
    if hasattr(file_bytes, "read"):
        file_bytes = file_bytes.read()
    if file_bytes is None or len(file_bytes) == 0:
        raise PurchaseServiceError("Receipt file is empty.")
    if len(file_bytes) > RECEIPT_MAX_BYTES:
        raise PurchaseServiceError(
            f"Receipt exceeds {RECEIPT_MAX_BYTES // (1024 * 1024)} MB limit."
        )

    # Enforce allowed content types (R3/R4 validation)
    normalized_ct = (content_type or "").strip().lower()
    if normalized_ct not in RECEIPT_ALLOWED_CONTENT_TYPES:
        allowed = ", ".join(sorted(RECEIPT_ALLOWED_CONTENT_TYPES.keys()))
        raise PurchaseServiceError(
            f"Content type '{normalized_ct or 'unknown'}' is not allowed. "
            f"Accepted: {allowed}."
        )

    safe_name = _normalize_receipt_name(filename)
    sha256_hex = hashlib.sha256(file_bytes).hexdigest()
    storage_path = _receipt_dir() / f"{uuid.uuid4().hex}_{safe_name}"
    storage_path.write_bytes(file_bytes)

    # Mark all existing receipts for this purchase as not current (preserved)
    ReceiptDocument.objects.filter(purchase=purchase, is_current=True).update(
        is_current=False
    )

    receipt = ReceiptDocument.objects.create(
        purchase=purchase,
        filename=safe_name,
        content_type=normalized_ct,
        byte_length=len(file_bytes),
        sha256_hex=sha256_hex,
        storage_path=str(storage_path),
        is_current=True,
    )
    return receipt


def attach_capture_receipt_to_purchase(purchase, receipt) -> ReceiptDocument:
    """Link an ExpenseCapture's stored receipt to a purchase (M5-003).

    Called inside the caller's transaction. Copies only the metadata of the
    given ExpenseReceiptFile — the exact storage_path, sha256_hex,
    byte_length, filename, and content_type — into one current
    ReceiptDocument row for this purchase: no storage writes, no duplicated
    bytes; both rows point at the same protected file. Previous current
    purchase receipts are demoted (is_current=False) with their document
    identities and storage paths intact (M0_RETENTION.md). If the purchase's
    current receipt already points at the same content path, the existing
    row is returned unchanged (no repeat).
    """
    existing = ReceiptDocument.objects.filter(
        purchase=purchase, is_current=True, storage_path=receipt.storage_path
    ).first()
    if existing is not None:
        return existing

    ReceiptDocument.objects.filter(purchase=purchase, is_current=True).update(
        is_current=False
    )
    return ReceiptDocument.objects.create(
        purchase=purchase,
        filename=receipt.filename,
        content_type=receipt.content_type,
        byte_length=receipt.byte_length,
        sha256_hex=receipt.sha256_hex,
        storage_path=receipt.storage_path,
        is_current=True,
    )


def receipt_bytes(receipt) -> bytes:
    """Read stored receipt bytes (for serving and hash verification)."""
    p = Path(receipt.storage_path)
    if not p.exists():
        raise PurchaseServiceError("Stored receipt file is missing.")
    return p.read_bytes()


def verify_receipt_hash(receipt) -> bool:
    """Return True if stored bytes match the recorded SHA-256 and length."""
    data = receipt_bytes(receipt)
    return (
        hashlib.sha256(data).hexdigest() == receipt.sha256_hex
        and len(data) == receipt.byte_length
    )
