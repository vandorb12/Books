"""Invoice finalization, numbering, PDF rendering, and submission (M2-005).

Controlling documents: M2_005_TICKET.md, M0_INVOICE_CONTRACT.md (Finalized,
Terms and due dates), M0_TECHNICAL_PLAN.md (protected immutable PDF/hash,
short SQLite-safe atomic reservation/retry path), DECISIONS.md
(DEC-BILL-NUM-001, DEC-M2-NUM-FORMAT-001, DEC-M2-DUE-001, DEC-TERM-002),
M2_SECOND_ROUND_REVIEW.md findings 1 and 6.

Provides:
- reserve_number / mark_reservation_consumed / mark_reservation_failed:
  atomic, SQLite-safe YYYY-NNN reservation with a VISIBLE failed state
  (a consumed number is never reused — M2-005 F4).
- finalize_invoice: atomic finalization (number + snapshot + TRUE PDF)
- render_invoice_pdf: HTML → PDF via xhtml2pdf (pure-Python supported
  runtime). Renderer/storage failure leaves the draft unfinalized; the
  consumed number remains a visible failed reservation.
- mark_submitted: record manual Bill.com submission. Verifies the stored
  bytes actually start with the %PDF magic before allowing submission.
- get_next_number_preview: show next available number

Boundary: No ledger posting, no Bill.com API, no payment state.
"""

import datetime
import hashlib
import logging
import uuid
import time
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import F
from django.utils import timezone

from .models import (
    Business,
    INVOICE_STATUS_DRAFT,
    INVOICE_STATUS_FINALIZED,
    INVOICE_STATUS_SUBMITTED,
    INVOICE_STATUS_VOID,
    Invoice,
    InvoiceNumberReservation,
    InvoiceNumberSequence,
    InvoicePDF,
    RESERVATION_STATUS_CONSUMED,
    RESERVATION_STATUS_FAILED,
    RESERVATION_STATUS_RESERVED,
)
from .invoices import resolve_invoice_terms, InvoiceServiceError

PDF_MAGIC = b"%PDF"

logger = logging.getLogger(__name__)

TEMPLATE_VERSION = "m2-third-round-v2"


class FinalizeServiceError(ValidationError):
    """Domain-level error for finalization operations."""


# --- Controlled-clock indirection ---------------------------------------------
# These two tiny indirections let tests pin the civil issue date and the UTC
# instant used for finalization/submission without monkeypatching time or
# shipping a homegrown clock. Production calls the real Django/zoneinfo clock.
# (Owner remediation 2026-10-11: synthetic fixtures must reproduce a real
# issue -> submission -> retraction order rather than today's local date.)


def _utc_now() -> datetime.datetime:
    """The canonical UTC instant used for finalized_at / submission_date."""
    return datetime.datetime.now(datetime.timezone.utc)


def _issue_local_date() -> datetime.date:
    """The owner's configured civil date used as the invoice issue date."""
    return timezone.localdate()


# --- Numbering ----------------------------------------------------------------


def get_next_number_preview(year: int) -> str:
    """Preview the next available number for a year (no reservation)."""
    from .legacy import known_number_floor
    seq = InvoiceNumberSequence.objects.filter(year=year).first()
    last = max(seq.last_number if seq else 0, known_number_floor(year))
    return f"{year}-{last + 1:03d}"


def _reserve_number_atomic(year: int) -> int:
    """Atomically allocate the next number for a year (SQLite-safe).

    Strategy (M0_TECHNICAL_PLAN.md: "short SQLite-safe atomic
    reservation/retry path"; finding 6: SELECT ... FOR UPDATE is a no-op on
    SQLite): a single conditional UPDATE increments last_number only if the
    reader's value is still current. On concurrent modification (rowcount 0)
    the caller retries. The unique constraint on the reservation row is the
    final guard against a double-issued number.

    Returns the newly allocated number (1-based).
    """
    # Ensure the sequence row exists (cheap; idempotent).
    InvoiceNumberSequence.objects.get_or_create(year=year)
    while True:
        seq = InvoiceNumberSequence.objects.get(year=year)
        expected = seq.last_number
        from .legacy import known_number_floor
        next_num = max(expected, known_number_floor(year)) + 1
        updated = InvoiceNumberSequence.objects.filter(
            year=year, last_number=expected
        ).update(last_number=next_num)
        if updated:
            return next_num
        # Concurrent modification: re-read and retry (short loop).
        logger.info("Number reservation retry for year %s (concurrent write)", year)


def reserve_number(year: int) -> tuple[str, InvoiceNumberReservation]:
    """Reserve in a short transaction; retry SQLite contention after rollback."""
    for attempt in range(5):
        try:
            with transaction.atomic():
                next_num = _reserve_number_atomic(year)
                reservation = InvoiceNumberReservation.objects.create(
                    year=year, number=next_num, status=RESERVATION_STATUS_RESERVED)
            return f"{year}-{next_num:03d}", reservation
        except (OperationalError, IntegrityError) as error:
            if isinstance(error, OperationalError) and "locked" not in str(error).lower():
                raise
            if attempt == 4:
                raise FinalizeServiceError("Invoice numbering is busy. Retry finalization.") from error
            time.sleep(0.02 * (attempt + 1))


def mark_reservation_consumed(reservation: InvoiceNumberReservation, invoice: Invoice) -> None:
    """Mark a reservation as consumed by a finalized invoice."""
    reservation.status = RESERVATION_STATUS_CONSUMED
    reservation.invoice = invoice
    reservation.failure_detail = ""
    reservation.updated_at = datetime.datetime.now(datetime.timezone.utc)
    reservation.save(update_fields=["status", "invoice", "failure_detail", "updated_at"])


def mark_reservation_failed(
    reservation: InvoiceNumberReservation, detail: str = ""
) -> None:
    """Mark a reservation as failed (visible, never reused). M2-005 F4.

    The sequence is NOT decremented: the number remains visibly reserved/
    failed so the owner can see the gap rather than a silent reuse.
    """
    reservation.status = RESERVATION_STATUS_FAILED
    reservation.failure_detail = (detail or "")[:2000]
    reservation.updated_at = datetime.datetime.now(datetime.timezone.utc)
    reservation.save(update_fields=["status", "failure_detail", "updated_at"])


def get_failed_reservations(year: int | None = None) -> list[InvoiceNumberReservation]:
    """List visible failed number reservations (for the owner UI/tests)."""
    qs = InvoiceNumberReservation.objects.filter(
        status=RESERVATION_STATUS_FAILED
    ).select_related("invoice")
    if year is not None:
        qs = qs.filter(year=year)
    return list(qs.order_by("-year", "-number"))


# --- PDF Rendering -------------------------------------------------------------


def _pdf_dir() -> Path:
    d = Path(settings.DATA_DIR) / "invoices"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _render_invoice_html(invoice: Invoice) -> str:
    """Render the invoice HTML template for PDF conversion.

    This is the HTML/template boundary: the visual layout is defined here.
    The selected PDF renderer (xhtml2pdf) converts this HTML to PDF.
    """
    from django.template.loader import render_to_string

    from .invoice_documents import build_snapshot, render_context
    snapshot = invoice.document_snapshot or build_snapshot(invoice)
    return render_to_string("core/invoice_pdf.html", render_context(snapshot))


def render_invoice_pdf(invoice: Invoice) -> tuple[bytes, str]:
    """Render the invoice to TRUE PDF bytes (xhtml2pdf supported runtime).

    M2_SECOND_ROUND_REVIEW.md finding 1: an HTML fallback must never become
    a finalized or submitted invoice. We therefore render with xhtml2pdf
    (pure-Python, installed and pinned in requirements.txt) and raise on
    any failure or if the output is not real PDF bytes. The caller
    (finalize_invoice) leaves the draft unfinalized and records a visible
    failed reservation.

    Returns (pdf_bytes, "application/pdf").
    """
    html = _render_invoice_html(invoice)
    try:
        from xhtml2pdf import pisa
        import io as _io
        buf = _io.BytesIO()
        def reject_resource(uri, relative):
            raise FinalizeServiceError("Invoice templates cannot load external or local resources.")
        result = pisa.CreatePDF(_io.StringIO(html), dest=buf, link_callback=reject_resource)
        if getattr(result, "err", 0):
            raise FinalizeServiceError(
                f"PDF renderer reported {result.err} error(s) while rendering."
            )
        pdf_bytes = buf.getvalue()
    except ImportError as e:
        raise FinalizeServiceError(
            "PDF renderer (xhtml2pdf) is not installed. Install requirements "
            "to enable finalization. The draft remains unfinalized."
        ) from e
    except FinalizeServiceError:
        raise
    except Exception as e:
        logger.warning("xhtml2pdf rendering failed: %s", e)
        raise FinalizeServiceError(
            f"PDF rendering failed: {e}. The draft remains unfinalized."
        ) from e

    if not pdf_bytes.startswith(PDF_MAGIC):
        raise FinalizeServiceError(
            "PDF renderer did not produce valid PDF bytes. The draft remains "
            "unfinalized; the reserved number is recorded as a failed "
            "reservation (never reused)."
        )
    return pdf_bytes, "application/pdf"


# --- Finalization ---------------------------------------------------------------


# NOTE: intentionally NOT wrapped in a single transaction. The number
# reservation commits first (visible, never reused), then the snapshot + PDF
# work runs in its own atomic block so that any renderer/storage failure rolls
# back cleanly while still leaving a visible failed-reservation row.
# (M2-005 F4; second-round review finding 6.)
def finalize_invoice(invoice: Invoice, due_date: datetime.date,
                     due_date_override: bool | None = None) -> Invoice:
    """Atomically finalize a draft invoice.

    Steps:
    1. Validate: must be draft, must have at least one allocation
    2. Check for unresolved stale rates/purchases (refuse if any)
    3. Reserve the next number
    4. Freeze the snapshot (total, terms, dates)
    5. Render and store the PDF
    6. Transition status to finalized

    If PDF rendering fails, the number stays visibly failed and the invoice remains draft.

    due_date_override records the M2 PDF deadline provenance (M2_M3_CLOSEOUT.md):
    the owner confirmed a payment deadline that does not match the saved
    payment-term wording. It is persisted on the draft before the snapshot is
    built so every version's stored snapshot and the concurrent-edit recheck
    agree. When omitted, the draft's existing provenance is preserved (normal
    issuance keeps the saved Net wording).
    """
    invoice.refresh_from_db()
    if not isinstance(due_date, datetime.date):
        raise FinalizeServiceError("Confirm a valid due date before finalizing.")
    if invoice.status != INVOICE_STATUS_DRAFT or invoice.abandoned_at:
        raise FinalizeServiceError(
            f"Cannot finalize: invoice is '{invoice.status}', not 'draft'."
        )

    # A replacement draft may only be issued if its original's external retraction
    # evidence is chronologically valid (owner remediation 2026-10-11). An old
    # retraction that precedes issue/submission must not let a draft receive a
    # number or PDF; the original's stored state is left untouched.
    if invoice.replacement_for_id:
        from .corrections import _validate_retraction_chronology, CorrectionServiceError
        try:
            # Reload the authoritative original (owner remediation O1): a cached
            # FK copy could hide a concurrently repaired/changed retraction.
            original = Invoice.objects.get(pk=invoice.replacement_for_id)
            _validate_retraction_chronology(original, original.retracted_at)
        except CorrectionServiceError as exc:
            raise FinalizeServiceError(str(exc)) from exc

    # Must have at least one priced line item. Trip allocations alone carry no
    # billable amount while mileage pricing is still an open owner decision
    # (OPEN-MILE-001), so a draft needs work or purchases to finalize.
    has_work = invoice.allocations.exists()
    has_purchases = invoice.purchase_allocations.exists()
    if not (has_work or has_purchases):
        raise FinalizeServiceError(
            "Cannot finalize: no line items with a price. Add work or purchases; mileage pricing is still pending."
        )

    # Check for unresolved stale rates (F1: finalization refuses unresolved changes)
    from .invoices import check_rate_staleness
    stale = check_rate_staleness(invoice)
    if stale:
        raise FinalizeServiceError(
            "Cannot finalize: unresolved stale rates. Review and apply current rates first."
        )

    # Check for unresolved purchase staleness
    from .purchases import check_purchase_staleness, check_purchase_billing_blockers
    stale_purchases = check_purchase_staleness(invoice)
    if stale_purchases:
        raise FinalizeServiceError(
            "Cannot finalize: reserved purchases have changed. Review the mismatch first."
        )

    # Check for reserved purchases the linked expense records now block (M5 final
    # blocker): a vendor refund or a corrected split recorded after the draft was
    # assembled. Rejected before any number is reserved, so no reservation is
    # burned on a draft that cannot be issued.
    blocked_purchases = check_purchase_billing_blockers(invoice)
    if blocked_purchases:
        raise FinalizeServiceError(
            "Cannot finalize: " + " ".join(b["reason"] for b in blocked_purchases)
        )

    # Use the owner's configured civil date, including at UTC year boundaries.
    issue_date = _issue_local_date()
    year = issue_date.year

    # Reserve the number in its OWN committed transaction so that, on a
    # later failure, the visible failed-reservation row survives even if the
    # snapshot/PDF work is rolled back (M2-005 F4 + finding 6: the number is
    # never silently reused and the gap must remain visible to the owner).
    number, reservation = reserve_number(year)

    try:
        from .invoice_documents import freeze_snapshot, build_snapshot
        if due_date_override is not None:
            invoice.due_date_override = bool(due_date_override)
            invoice.save(update_fields=["due_date_override"])
        # Render without holding SQLite's write transaction. Recheck the source
        # snapshot when publishing so edits during rendering cannot be lost.
        before_render = build_snapshot(invoice)
        invoice.number = number
        invoice.issue_date = issue_date
        invoice.due_date = due_date
        invoice.finalized_at = _utc_now()
        freeze_snapshot(invoice)
        pdf_bytes, content_type = render_invoice_pdf(invoice)
        sha256_hex = hashlib.sha256(pdf_bytes).hexdigest()
        storage_path = _pdf_dir() / f"{number}_v1_{uuid.uuid4().hex}.pdf"
        with storage_path.open("xb") as stream:
            stream.write(pdf_bytes)
        with transaction.atomic():
            current = Invoice.objects.get(pk=invoice.pk)
            if (current.status != INVOICE_STATUS_DRAFT or current.abandoned_at
                    or build_snapshot(current) != before_render):
                raise FinalizeServiceError("The draft changed while rendering. Review it and retry.")
            # Fresh linked-expense facts at the moment of publishing: a vendor refund
            # or a corrected split committed while the PDF rendered blocks the issue,
            # and the rolled-back block leaves the draft untouched as a draft.
            blocked_now = check_purchase_billing_blockers(current)
            if blocked_now:
                raise FinalizeServiceError(
                    "The expense records behind a reserved purchase changed while rendering: "
                    + " ".join(b["reason"] for b in blocked_now)
                )
            InvoicePDF.objects.create(
                invoice=invoice, version=1, sha256_hex=sha256_hex,
                byte_length=len(pdf_bytes), storage_path=str(storage_path),
                template_version=TEMPLATE_VERSION, snapshot=invoice.document_snapshot,
                is_current=True)
            invoice.status = INVOICE_STATUS_FINALIZED
            invoice.save()
            mark_reservation_consumed(reservation, invoice)
        return invoice

    except Exception as e:
        # F4: no falsely Finalized invoice. The snapshot block rolled back;
        # the reservation row was already committed by reserve_number, so
        # marking it failed here persists OUTSIDE the rolled-back block.
        # The number stays visibly reserved/failed and is never reused.
        try:
            mark_reservation_failed(reservation, str(e))
        except Exception as inner:  # pragma: no cover - best-effort visibility
            logger.error("Could not persist failed reservation %s: %s", number, inner)
        logger.error("Finalization failed for invoice %s: %s", invoice.pk, e)
        raise FinalizeServiceError(
            f"Finalization failed: {e}. The reserved number remains visibly "
            f"reserved (failed reservation) and will not be reused."
        )


# --- Submission -----------------------------------------------------------------


@transaction.atomic
def mark_submitted(invoice: Invoice, reference: str = "") -> Invoice:
    """Record that the current PDF was manually submitted via Bill.com.

    - Invoice must be finalized (not draft, not void).
    - Must have a current PDF version.
    - Does NOT call Bill.com (manual handoff).
    """
    invoice.refresh_from_db()
    if invoice.status not in (INVOICE_STATUS_FINALIZED,):
        raise FinalizeServiceError(
            f"Cannot mark submitted: invoice is '{invoice.status}', not 'finalized'."
        )
    current_pdf = invoice.pdf_versions.filter(is_current=True).first()
    if not current_pdf:
        raise FinalizeServiceError(
            "Cannot mark submitted: no current PDF version exists."
        )

    # Validate immutable bytes and hash, not merely a PDF-looking prefix.
    get_pdf_bytes(invoice, current_pdf.version)

    invoice.status = INVOICE_STATUS_SUBMITTED
    invoice.submission_date = _utc_now()
    invoice.submission_reference = (reference or "").strip()
    invoice.submitted_pdf_version = current_pdf.version
    invoice.save()
    return invoice


# --- PDF Download ---------------------------------------------------------------


def get_pdf_bytes(invoice: Invoice, version: int | None = None) -> tuple[bytes, str, str]:
    """Get the current PDF bytes, content type, and filename.

    Returns (bytes, content_type, filename). Refuses to serve a document
    whose bytes are not a real PDF (finding 1 boundary).
    """
    current_pdf = (invoice.pdf_versions.filter(version=version).first() if version is not None
                   else invoice.pdf_versions.filter(is_current=True).first())
    if not current_pdf:
        raise FinalizeServiceError("No such PDF version for this invoice.")
    path = Path(current_pdf.storage_path)
    if not path.exists():
        raise FinalizeServiceError("Stored PDF file is missing.")
    data = path.read_bytes()
    if not data.startswith(PDF_MAGIC):
        raise FinalizeServiceError(
            "Stored document is not a valid PDF. It cannot be downloaded "
            "as a PDF."
        )
    if hashlib.sha256(data).hexdigest() != current_pdf.sha256_hex:
        raise FinalizeServiceError("Stored PDF hash does not match its version record.")
    filename = f"{invoice.number or invoice.pk}_v{current_pdf.version}.pdf"
    return data, "application/pdf", filename
