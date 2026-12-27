"""Expense capture and evidence domain service (M5-001).

Controlling documents: M5_ROADMAP.md (First dispatch draft — M5-001),
M0_SCOPE.md (Expenses, mileage, and banking: "Capture an expense quickly with
date, vendor/description, amount, and business purpose. Receipt and category
may be added later; payment source is optional and configurable. A Needs
Review queue supports weekly batch cleanup."), M0_POSTING_RULES.md,
M0_ACCOUNTING_CONTRACT.md (Two scopes, one source event), M0_RETENTION.md (no
automatic deletion; original receipt versions preserved), DECISIONS.md
(DEC-EXP-001–003).

Provides:
- capture_expense: durable capture with idempotent retry via capture_token.
  An identical replay returns the existing capture; a replay with changed
  facts is refused and the saved capture is never edited.
- ensure_capture_for_purchase: shared identity link for reimbursable
  purchases (the seam migration 0044 and M5-003 use). Older purchases that
  never recorded a business purpose backfill without one and stay in Needs
  Review.
- get_expense_captures / get_needs_review_captures: durable Needs Review queue.
  The queue holds every capture whose consequential review is not confirmed yet,
  plus every confirmed capture whose recorded facts no longer stand on their own:
  a vendor refund marked for billing review, or a linked client purchase the
  read-only billing guard (core.purchases.purchase_billing_blocker) currently
  refuses. Reading that guard writes nothing.
- upload_capture_receipt / capture_receipt_bytes / verify_capture_receipt_hash:
  protected storage reusing the M2-003 receipt rules (M0_RETENTION.md: original
  versions preserved; a failed upload removes its own partial bytes, keeps any
  earlier current receipt intact, and stays retryable)

Boundary: capture and evidence only. No review confirmation, no ledger
posting, no reimbursement integration, no vendor refunds (M5-002+). A
capture or attachment creates zero journal entries: this module never
imports core.ledger* and touches no JournalEntry/PostingRecord.
"""

import hashlib
import os
import uuid
from datetime import date, datetime
from pathlib import Path

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from .models import (
    CURRENCY_USD,
    EXPENSE_REVIEW_NEEDS_REVIEW,
    ExpenseCapture,
    ExpenseReceiptFile,
    ExpenseRefund,
    ReimbursablePurchase,
)
from .purchases import (
    RECEIPT_ALLOWED_CONTENT_TYPES,
    RECEIPT_MAX_BYTES,
    _normalize_receipt_name,
    _receipt_dir,
    attach_capture_receipt_to_purchase,
    purchase_billing_blocker,
)


class ExpenseServiceError(ValidationError):
    """Domain-level error for expense capture/evidence operations."""


class CaptureConflictError(ExpenseServiceError):
    """A capture token was replayed with facts that differ from the saved one.

    The saved capture is never modified by a capture request. The exception
    carries it so the view can point the owner at the record that already
    exists instead of silently reporting success.
    """

    def __init__(self, capture):
        self.capture = capture
        label = (capture.vendor or capture.description or "capture")[:40]
        super().__init__(
            f"This capture was already saved (capture {capture.pk}: "
            f"{capture.capture_date} {_format_cents(capture.amount_cents)} {label}). "
            "The details you just submitted are different, so nothing was changed. "
            "Open the saved capture to review it, or start a new capture for a "
            "different purchase."
        )


def new_capture_token() -> str:
    """Fresh idempotency token for one capture form (uuid4 hex)."""
    return uuid.uuid4().hex


def _format_cents(cents: int) -> str:
    """Display-only money formatting from integer cents (never a float)."""
    return f"${cents // 100}.{cents % 100:02d}"


def _normalize_capture_date(value):
    """Accept a date, a datetime, or an ISO date string; reject anything else."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        raise ExpenseServiceError("Capture date must be a real date.")


# --- Capture ----------------------------------------------------------------

# The facts that identify what a capture says. A replayed capture_token is a
# retry only when every one of these matches the saved capture; a change to
# any of them is a conflicting request, refused rather than silently accepted
# (M5_ROADMAP.md acceptance: "Retry the same capture request without
# duplication"; integrated acceptance: "Changed facts require a new review or
# an auditable correction, depending on posting state").
CAPTURE_FACT_FIELDS = (
    "capture_date",
    "vendor",
    "description",
    "amount_cents",
    "currency",
    "business_purpose",
    "category_id",
    "payment_source_id",
    "funding_account_id",
)


def _requested_facts(
    capture_date,
    vendor,
    description,
    amount_cents,
    currency,
    business_purpose,
    category,
    payment_source,
    funding_account,
):
    """Normalized tuple of the facts a capture request asserts."""
    return (
        _normalize_capture_date(capture_date),
        (vendor or "").strip(),
        (description or "").strip(),
        int(amount_cents),
        currency or CURRENCY_USD,
        (business_purpose or "").strip(),
        getattr(category, "pk", None),
        getattr(payment_source, "pk", None),
        getattr(funding_account, "pk", None),
    )


def _saved_facts(capture) -> tuple:
    """The same fact tuple read from a persisted capture."""
    return (
        capture.capture_date,
        capture.vendor,
        capture.description,
        capture.amount_cents,
        capture.currency,
        capture.business_purpose,
        capture.category_id,
        capture.payment_source_id,
        capture.funding_account_id,
    )


def _resolve_replay(existing, facts):
    """Decide what a replayed token means.

    Identical facts -> the existing capture (a real retry, no duplicate).
    Different facts -> CaptureConflictError; the saved capture is untouched.
    """
    if _saved_facts(existing) == facts:
        return existing
    raise CaptureConflictError(existing)


def capture_expense(
    capture_token,
    capture_date,
    amount_cents,
    vendor="",
    description="",
    business_purpose="",
    category=None,
    payment_source=None,
    funding_account=None,
    currency=CURRENCY_USD,
):
    """Persist one durable expense capture (integer cents, zero postings).

    - Required at capture (M0_SCOPE.md): date, a vendor or a description, a
      positive whole-cent amount, and a nonblank business purpose. Category,
      payment source, and funding account may all arrive later.
    - Retry behavior: the same ``capture_token`` with the same facts returns
      the existing capture (created=False) instead of duplicating it. The same
      token with different facts is refused (CaptureConflictError) and the
      saved capture is left exactly as it was. A different token with
      identical facts is a separate intentional capture.
    - Creates no JournalEntry and no PostingRecord.
    """
    if not capture_token or not str(capture_token).strip():
        raise ExpenseServiceError("A capture token is required.")
    if isinstance(amount_cents, bool) or not isinstance(amount_cents, (int, str)):
        raise ExpenseServiceError("Capture amount must be a whole-cent integer.")
    try:
        cents = int(str(amount_cents).strip())
    except (TypeError, ValueError):
        raise ExpenseServiceError("Capture amount must be a whole-cent integer.")
    if cents <= 0:
        raise ExpenseServiceError("Capture amount must be positive (no zero or negative).")
    if not (vendor or "").strip() and not (description or "").strip():
        raise ExpenseServiceError("Enter a vendor or a description.")
    if not (business_purpose or "").strip():
        raise ExpenseServiceError(
            "Enter a business purpose: what this purchase was for the business."
        )

    facts = _requested_facts(
        capture_date,
        vendor,
        description,
        cents,
        currency,
        business_purpose,
        category,
        payment_source,
        funding_account,
    )
    token = str(capture_token).strip()

    existing = ExpenseCapture.objects.filter(capture_token=token).first()
    if existing is not None:
        # Same token: identical facts are a retry, changed facts are refused.
        return _resolve_replay(existing, facts), False

    capture = ExpenseCapture(
        capture_token=token,
        capture_date=facts[0],
        vendor=facts[1],
        description=facts[2],
        amount_cents=facts[3],
        currency=facts[4],
        business_purpose=facts[5],
        category=category,
        payment_source=payment_source,
        funding_account=funding_account,
        review_status=EXPENSE_REVIEW_NEEDS_REVIEW,
    )
    capture.full_clean(exclude=["capture_token"])
    try:
        # Savepoint: a token-replay IntegrityError rolls back only this
        # insert, keeping any outer transaction (tests, callers) usable.
        with transaction.atomic():
            capture.save()
    except IntegrityError:
        # Same token replayed concurrently: re-read and apply the same rule.
        existing = ExpenseCapture.objects.filter(capture_token=token).first()
        if existing is None:
            raise
        return _resolve_replay(existing, facts), False
    return capture, True


def ensure_capture_for_purchase(purchase):
    """Idempotently create the shared ExpenseCapture identity for a purchase.

    Migration 0044 backfills existing ReimbursablePurchase rows with this
    shape; M5-003 uses the same helper when integrating new purchase
    captures. Returns (capture, created).

    Legacy compatibility: an older purchase that never recorded a business
    purpose (or a vendor) backfills with those facts missing rather than
    failing. The capture stays in Needs Review and ``missing_review_items``
    names the missing facts. The nonblank-purpose rule applies to new manual
    captures (``capture_expense``), not to copied historical facts.
    """
    existing = ExpenseCapture.objects.filter(linked_purchase=purchase).first()
    if existing is not None:
        return existing, False
    capture = ExpenseCapture(
        capture_token=new_capture_token(),
        capture_date=purchase.purchase_date,
        vendor=purchase.vendor,
        description=purchase.description,
        amount_cents=purchase.amount_cents,
        currency=CURRENCY_USD,
        business_purpose=purchase.business_purpose,
        linked_purchase=purchase,
        review_status=EXPENSE_REVIEW_NEEDS_REVIEW,
    )
    try:
        with transaction.atomic():
            capture.save()
    except IntegrityError:
        existing = ExpenseCapture.objects.filter(linked_purchase=purchase).first()
        if existing is None:
            raise
        return existing, False
    return capture, True


# --- Listing (durable Needs Review queue) ------------------------------------


def get_expense_captures() -> list[ExpenseCapture]:
    """Every capture, newest economic date first (queue source)."""
    return list(
        ExpenseCapture.objects
        .select_related("category", "payment_source", "funding_account", "linked_purchase")
        .prefetch_related("receipts")
        .order_by("-capture_date", "-created_at")
    )


def get_needs_review_captures() -> list[ExpenseCapture]:
    """Captures the owner still has an open review decision about.

    Two kinds of open case are in the queue, in the queue's normal order and
    listed once each:

    * a capture whose consequential review has not been confirmed yet. M5-001
      never sets ``reviewed``: every capture stays Needs Review
      (M0_SCOPE.md: the queue supports weekly batch cleanup; M0_POSTING_RULES.md:
      only the owner's confirmation makes a posting decision).
    * a capture whose review was confirmed, but whose recorded facts no longer
      stand on their own: a recorded vendor refund marked
      ``billing_review_required`` because it touches already-issued client
      billing, or the client purchase linked to it currently refused by the
      read-only billing guard (``core.purchases.purchase_billing_blocker``).
      A confirmed review is never undone by later money or a later correction
      (M0_POSTING_RULES.md: correct through an auditable action), so the open
      decision stays visible here instead of hiding behind a "reviewed" badge.

    Read-only: this consults recorded rows and the billing guard, and writes,
    posts, corrects or releases nothing.
    """
    captures = get_expense_captures()
    if not captures:
        return []
    billing_review_ids = set(
        ExpenseRefund.objects
        .filter(billing_review_required=True, review__capture_id__in=[c.pk for c in captures])
        .values_list("review__capture_id", flat=True)
    )
    open_cases = []
    for capture in captures:
        if capture.review_status == EXPENSE_REVIEW_NEEDS_REVIEW:
            open_cases.append(capture)
        elif capture.pk in billing_review_ids:
            open_cases.append(capture)
        elif (capture.linked_purchase_id is not None
              and purchase_billing_blocker(capture.linked_purchase) is not None):
            open_cases.append(capture)
    return open_cases


# --- Receipt evidence (protected storage, shared M2-003 rules) ---------------


def _write_receipt_bytes(storage_path: Path, file_bytes: bytes) -> None:
    """Write receipt bytes so a failed attempt leaves no partial artifact.

    Bytes land in a staging name first and only then move into place, so a
    partially written file can never sit at the path a record would point at.
    Any failure (including a write that put some bytes on disk before raising)
    removes this attempt's staging and final paths before re-raising, leaving
    nothing behind that the database never recorded.
    """
    staging = storage_path.with_name(f"{storage_path.name}.uploading")
    try:
        staging.write_bytes(file_bytes)
        os.replace(staging, storage_path)
    except OSError:
        for partial in (staging, storage_path):
            try:
                partial.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def upload_capture_receipt(capture, file_bytes, filename, content_type) -> ExpenseReceiptFile:
    """Store receipt bytes for a capture outside Git; record SHA-256 + length.

    Reuses the accepted M2-003 receipt rules (size cap, allowed content
    types, protected directory, hashing). Previous revisions are preserved
    (is_current=False) with their original document identities and storage
    paths intact (M0_RETENTION.md).

    Failure behavior (M5_ROADMAP.md acceptance: "An upload failure leaves the
    purchase available for retry without an active broken receipt link"):
    - Rejected bytes, a receipt-directory failure, or a storage write failure
      raise ExpenseServiceError with a plain-language retry message, so the
      owner sees the failure and the retry path instead of a server error.
    - No ExpenseReceiptFile row is created and no earlier receipt is demoted:
      any current evidence the capture already had stays current and intact.
    - Bytes this attempt wrote (including a partial write) are removed.
    """
    if hasattr(file_bytes, "read"):
        file_bytes = file_bytes.read()
    if file_bytes is None or len(file_bytes) == 0:
        raise ExpenseServiceError("Receipt file is empty.")
    if len(file_bytes) > RECEIPT_MAX_BYTES:
        raise ExpenseServiceError(
            f"Receipt exceeds {RECEIPT_MAX_BYTES // (1024 * 1024)} MB limit."
        )

    normalized_ct = (content_type or "").strip().lower()
    if normalized_ct not in RECEIPT_ALLOWED_CONTENT_TYPES:
        allowed = ", ".join(sorted(RECEIPT_ALLOWED_CONTENT_TYPES.keys()))
        raise ExpenseServiceError(
            f"Content type '{normalized_ct or 'unknown'}' is not allowed. "
            f"Accepted: {allowed}."
        )

    safe_name = _normalize_receipt_name(filename)
    sha256_hex = hashlib.sha256(file_bytes).hexdigest()

    try:
        storage_dir = _receipt_dir()
    except OSError as exc:
        # The protected receipt directory could not be created or opened.
        # Reported as an ordinary, retryable upload failure: nothing was
        # linked and the capture is unchanged.
        raise ExpenseServiceError(
            f"Receipt storage is unavailable: the receipt folder could not be "
            f"opened ({exc}). Nothing was attached and your capture is unchanged; "
            "once the storage location works, upload again."
        )

    storage_path = storage_dir / f"{uuid.uuid4().hex}_{safe_name}"
    try:
        _write_receipt_bytes(storage_path, file_bytes)
    except OSError as exc:
        raise ExpenseServiceError(
            "Receipt storage failed. Any partial file from this attempt was "
            f"removed ({exc}). Your capture and any receipt it already had are "
            "unchanged; try the upload again."
        )

    try:
        with transaction.atomic():
            ExpenseReceiptFile.objects.filter(capture=capture, is_current=True).update(
                is_current=False
            )
            receipt = ExpenseReceiptFile.objects.create(
                capture=capture,
                filename=safe_name,
                content_type=normalized_ct,
                byte_length=len(file_bytes),
                sha256_hex=sha256_hex,
                storage_path=str(storage_path),
                is_current=True,
            )
            # M5-003 common identity: when this capture is already linked to
            # a reimbursable purchase, the same stored bytes join it as one
            # current ReceiptDocument metadata row (no storage writes). The
            # link is read fresh from the database — the passed capture
            # instance may be stale — and both metadata writes roll back
            # together with this transaction on any failure.
            linked_purchase_id = (
                ExpenseCapture.objects.filter(pk=capture.pk)
                .values_list("linked_purchase_id", flat=True)
                .first()
            )
            if linked_purchase_id is not None:
                attach_capture_receipt_to_purchase(
                    ReimbursablePurchase.objects.get(pk=linked_purchase_id), receipt
                )
    except Exception:
        # No row was persisted: remove the stored file so no link can point
        # at bytes the database never recorded.
        storage_path.unlink(missing_ok=True)
        raise
    return receipt


def capture_receipt_bytes(receipt) -> bytes:
    """Read stored capture receipt bytes (for serving and hash verification)."""
    p = Path(receipt.storage_path)
    if not p.exists():
        raise ExpenseServiceError("Stored receipt file is missing.")
    return p.read_bytes()


def verify_capture_receipt_hash(receipt) -> bool:
    """Return True if stored bytes match the recorded SHA-256 and length."""
    data = capture_receipt_bytes(receipt)
    return (
        hashlib.sha256(data).hexdigest() == receipt.sha256_hex
        and len(data) == receipt.byte_length
    )
