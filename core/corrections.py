"""Invoice correction and replacement service (M2-006).

Controlling documents: M2_006_TICKET.md, M0_INVOICE_CONTRACT.md (all
lifecycle/correction steps), M0_CUTOVER_CONTRACT.md (reviewed legacy
coverage), M0_ACCEPTANCE.md A-13–A-17, DECISIONS.md (DEC-BILL-NUM-001,
DEC-BILL-UX-001, DEC-CUT-004–006).

Provides:
- correct_finalized_invoice: re-finalize under same number (new PDF version)
- create_replacement: linked replacement after external retraction
- void_invoice: void an unsubmitted finalized invoice
- record_retraction: record external Bill.com retraction
- LegacyInvoice: reviewed legacy coverage (excludes weeks from selection)

Boundary: No ledger posting, no Bill.com API, no payment state.
Payment-bearing correction is an M3 gate (C7).
"""

import datetime
import hashlib
import logging
import uuid
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q

from .models import (
    INVOICE_STATUS_DRAFT,
    INVOICE_STATUS_FINALIZED,
    INVOICE_STATUS_SUBMITTED,
    INVOICE_STATUS_VOID,
    Invoice,
    InvoiceNumberSequence,
    InvoicePDF,
    WorkWeek,
    WORK_WEEK_CONFIRMED,
)
from .finalize import render_invoice_pdf, _pdf_dir, TEMPLATE_VERSION, FinalizeServiceError
from .invoices import InvoiceServiceError

logger = logging.getLogger(__name__)


class CorrectionServiceError(ValidationError):
    """Domain-level error for correction operations."""


def _validate_retraction_chronology(invoice: Invoice, retraction_dt: datetime.datetime) -> None:
    """Shared chronology guard (owner remediation 2026-10-11).

    An external retraction is evidence that the invoice was already issued and
    submitted, so it can never precede those facts:

    * the input must be a valid timezone-aware datetime (Django/zoneinfo, no
      naive values and no arbitrary grace period);
    * its Pacific local date cannot be earlier than the invoice's issue date;
    * its instant cannot be earlier than the recorded submission instant.

    Same-day evidence is allowed only when it is at or after the recorded
    submission instant. This is used by the ordinary and funded services and by
    the replacement-build / finalize / confirm seams that revalidate stored
    evidence. It never mutates anything.
    """
    from django.conf import settings
    from zoneinfo import ZoneInfo

    if retraction_dt is None:
        raise CorrectionServiceError("An external retraction date and time is required.")
    # Reject malformed input domains cleanly (owner remediation O5) before touching
    # datetime attributes: a bare date, a string, or any non-datetime must raise a
    # domain error, never an AttributeError. `datetime.datetime` is a subclass of
    # `datetime.date`, so this also rejects a plain date.
    if not isinstance(retraction_dt, datetime.datetime):
        raise CorrectionServiceError(
            "The retraction must be a full date and time value, not a "
            f"{type(retraction_dt).__name__}."
        )
    # A timezone-naive value (or one whose offset cannot be resolved) is refused;
    # legitimate aware instants and normal Django DST form parsing are unaffected.
    if retraction_dt.tzinfo is None or retraction_dt.utcoffset() is None:
        raise CorrectionServiceError(
            "The retraction must include an unambiguous local date and time "
            "(a timezone-aware value), not a date alone."
        )

    local_tz = ZoneInfo(settings.TIME_ZONE)
    retraction_local = retraction_dt.astimezone(local_tz)

    if invoice.issue_date is not None and retraction_local.date() < invoice.issue_date:
        raise CorrectionServiceError(
            "The retraction cannot precede the invoice issue date. "
            f"Issued {invoice.issue_date.isoformat()}; retraction recorded "
            f"{retraction_local.date().isoformat()} (Pacific)."
        )

    if invoice.submission_date is not None:
        submission = invoice.submission_date
        if submission.tzinfo is None:  # pragma: no cover - stored values are aware
            from django.utils import timezone as _tz
            submission = _tz.make_aware(submission, local_tz)
        if retraction_dt < submission:
            raise CorrectionServiceError(
                "The retraction cannot precede the recorded submission. "
                f"Submitted {submission.astimezone(local_tz).strftime('%Y-%m-%d %H:%M')} "
                f"(Pacific); retraction recorded "
                f"{retraction_local.strftime('%Y-%m-%d %H:%M')} (Pacific)."
            )


# --- C1: Finalized, unsubmitted revision --------------------------------------


@transaction.atomic
def correct_finalized_invoice(invoice: Invoice, due_date: datetime.date | None = None, enforce_unpaid: bool = True) -> Invoice:
    """Correct a finalized (unsubmitted) invoice under the same number.

    - Creates a new PDF version (v2, v3, ...) under the same number.
    - Marks the prior version as superseded.
    - Source allocations and totals update with the current version.
    - Old snapshots remain inspectable.
    - No second invoice/revenue event is created.

    `enforce_unpaid` stays True for the ordinary flow; the funded correction seam
    passes False for its one reviewed, authorized path only (M3_004_TICKET
    integration design 1) - the guard is never globally disabled.
    """
    if enforce_unpaid:
        require_unpaid(invoice)

    if invoice.status != INVOICE_STATUS_FINALIZED:
        raise CorrectionServiceError(
            f"Cannot correct: invoice is '{invoice.status}', not 'finalized'."
        )
    if invoice.submission_date is not None:
        raise CorrectionServiceError(
            "Invoice has been submitted. Use the replacement flow after "
            "recording external retraction."
        )

    # Determine next PDF version
    last_version = invoice.pdf_versions.order_by("-version").first()
    next_version = (last_version.version + 1) if last_version else 1

    # Re-render the PDF with current data (true PDF only — finding 1)
    if due_date:
        invoice.due_date = due_date
    from .invoice_documents import freeze_snapshot
    freeze_snapshot(invoice)
    pdf_bytes, content_type = render_invoice_pdf(invoice)
    sha256_hex = hashlib.sha256(pdf_bytes).hexdigest()
    try:
        # E1: resolve/create the storage directory AND write the file inside the
        # same recovery boundary — a directory permission/create failure (an
        # OSError from _pdf_dir) must also become a recoverable service error,
        # not just a file open/write failure. The prior PDF version is still
        # current (nothing is superseded yet), so the guided flow can retry.
        storage_path = _pdf_dir() / f"{invoice.number}_v{next_version}_{uuid.uuid4().hex}.pdf"
        with storage_path.open("xb") as stream:
            stream.write(pdf_bytes)
    except OSError as exc:
        # D4/E1: a real storage failure (unavailable/unwritable PDF directory,
        # directory-creation permission error, disk error) is a recoverable
        # service error, not a 500. Arbitrary programming errors are not caught.
        raise FinalizeServiceError(
            "The corrected invoice could not be stored. The original PDF is "
            "unchanged and the correction was not applied; retry once storage is available."
        ) from exc

    # Mark prior version as superseded
    InvoicePDF.objects.filter(invoice=invoice, is_current=True).update(is_current=False)

    # Record new version
    InvoicePDF.objects.create(
        invoice=invoice,
        version=next_version,
        sha256_hex=sha256_hex,
        byte_length=len(pdf_bytes),
        storage_path=str(storage_path),
        template_version=TEMPLATE_VERSION,
        snapshot=invoice.document_snapshot,
        is_current=True,
    )

    # Update frozen totals if they changed
    if due_date:
        invoice.due_date = due_date
    invoice.frozen_service_cents = invoice.service_cents
    invoice.frozen_reimbursements_cents = invoice.reimbursements_cents
    invoice.frozen_total_cents = invoice.total_cents
    invoice.save()

    return invoice


# --- C3: Guided billed-week correction (second-round finding 4) -------------
# Controlling document: M2_006_TICKET.md C3 + M2_SECOND_ROUND_REVIEW.md F4.
# The owner corrects an ALREADY-BILLED week through the guided path:
#   open -> propose new hours + reason -> reconfirm the linked week ->
#   recompute segments under the same number -> new PDF version with diff.
# Direct .save() edits of an issued invoice's segments are rejected by the
# InvoiceRateSegment.save guard (finding 4). The prior confirmed week, rate
# segment and PDF v1 are all preserved.


@transaction.atomic
def apply_work_correction(invoice, new_hours, reason, actor="owner", allocation_id=None, owner_hours_split=None, user=None):
    """Low-level confirmed work correction; browser callers use staged review.

    A multiweek invoice must identify the target allocation. Multiple rates
    always require exact owner-supplied hours; no equal split is invented.

    M10-003 B: `actor` is the text this seam records on the correction it
    stages, and it stays on the affected week's audit receipt as
    `staged_by`. `user` is an optional signed-in account applying it, recorded
    separately; this seam has none by default, so the week's attribution keeps
    the real recorded actor rather than a guessed account.
    """
    from .invoice_revisions import allowed, exact_hours, recalculate, stage_revision, confirm_revision
    from .invoices import segment_key, check_weekend_evidence
    from .invoice_documents import build_snapshot
    allowed(invoice)
    new_hours = exact_hours(new_hours)
    proposed = build_snapshot(invoice)
    lines = proposed["service_lines"]
    targets = [line for line in lines if line["allocation_id"] == allocation_id] if allocation_id else lines
    if len(targets) != 1:
        raise CorrectionServiceError("Choose the work week to correct.")
    line = targets[0]
    before_hours = Decimal(line["hours"])
    before_cents = proposed["service_cents"]
    segments = line["segments"]
    if len(segments) > 1 and owner_hours_split is None:
        raise CorrectionServiceError("Enter the corrected hours at each rate; the app cannot infer the split.")
    original_hours = [Decimal(segment["hours"]) for segment in segments]
    if owner_hours_split is None:
        if not segments:
            raise CorrectionServiceError("This line has no rate. Review its rates first.")
        segments[0]["hours"] = str(new_hours)
    else:
        # One rate version can supply both prices (DEC-WORK-RATE-005), so the
        # split is keyed by rate version AND day category. Keying it by rate id
        # alone would collapse a regular + weekend pair and write the same hours
        # into both.
        split = {segment_key(key): exact_hours(value) for key, value in owner_hours_split.items()}
        wanted = {segment_key(segment) for segment in segments}
        if set(split) != wanted or sum(split.values(), Decimal(0)) != new_hours:
            raise CorrectionServiceError(
                "The rate split must match every rate and price category on this line "
                "and sum exactly to the corrected hours.")
        for segment in segments:
            segment["hours"] = str(split[segment_key(segment)])
    changed = [segment_key(segment) for segment, was in zip(segments, original_hours)
               if Decimal(segment["hours"]) != was]
    if len(changed) == 1:
        # This seam names no service day, so it names the price instead: the week's
        # own record then explains the invoice amount (DEC-WORK-CORRECTION-006).
        line["undated_rate"] = changed[0]
    # DEC-WORK-RATE-007: this seam names no service day, so weekend-priced hours
    # may only reach hours the week already records on a Saturday or Sunday.
    # A weekend hour that is not recorded yet arrives through the dated editor.
    try:
        check_weekend_evidence(WorkWeek.objects.get(pk=line["week_id"]), segments)
    except InvoiceServiceError as error:
        raise CorrectionServiceError(error.messages[0]) from None
    recalculate(proposed)
    revision = stage_revision(invoice, proposed, reason, actor, True)
    result = confirm_revision(revision, user=user)
    invoice.refresh_from_db()
    return {"invoice": result, "before_hours": before_hours, "after_hours": new_hours,
            "before_service_cents": before_cents, "after_service_cents": proposed["service_cents"],
            "new_pdf_version": result.pdf_versions.filter(is_current=True).get().version if result.status == "finalized" else None}


# --- C2: Submitted replacement -------------------------------------------------


@transaction.atomic
def record_retraction(invoice: Invoice, date: datetime.datetime, reference: str = "") -> Invoice:
    """Record that an external Bill.com retraction occurred.

    This does NOT call Bill.com. The owner performs the retraction externally
    and records the evidence here.

    Owner remediation O1: the guard reads the AUTHORITATIVE current row (not the
    caller's in-memory copy) and the write is a durable conditional transition
    (CAS) that only sets the retraction while the row is still un-retracted. A
    stale caller object can therefore never overwrite already-recorded evidence,
    and the first valid evidence always wins.
    """
    from django.utils import timezone
    fresh = Invoice.objects.get(pk=invoice.pk)  # authoritative row
    if fresh.status != INVOICE_STATUS_SUBMITTED:
        raise CorrectionServiceError(
            f"Cannot record retraction: invoice is '{fresh.status}', not 'submitted'."
        )
    if fresh.retracted_at is not None:
        raise CorrectionServiceError(
            "A retraction is already recorded for this invoice and cannot be "
            "changed. Recorded " + fresh.retracted_at.strftime("%Y-%m-%d %H:%M") + "."
        )
    if date is None:
        raise CorrectionServiceError("An external retraction date is required.")
    _validate_retraction_chronology(fresh, date)
    retraction_note = f"External retraction recorded {date.isoformat()} (Ref: {reference})"
    new_reason = (fresh.correction_reason + "\n" + retraction_note).strip()
    updated = Invoice.objects.filter(
        pk=fresh.pk, status=INVOICE_STATUS_SUBMITTED, retracted_at__isnull=True,
    ).update(
        retracted_at=date,
        retraction_reference=(reference or "").strip(),
        correction_reason=new_reason,
        updated_at=timezone.now(),
    )
    if updated == 0:
        # Lost the race to a concurrent record: authoritative evidence is intact.
        raise CorrectionServiceError(
            "A retraction is already recorded for this invoice and cannot be changed."
        )
    invoice.refresh_from_db()
    return invoice


@transaction.atomic
def repair_retraction(invoice: Invoice, corrected_date: datetime.datetime,
                      reference: str = "", reason: str = "", actor: str = "") -> Invoice:
    """Audited repair of an ALREADY-INVALID saved retraction (owner remediation 2026-10-11).

    This is an explicit owner action, never an automatic migration. It is allowed
    only when every one of these holds:

    * the invoice is submitted and already has a retraction to repair;
    * that existing evidence is actually chronologically invalid (valid evidence
      is immutable and cannot be "repaired");
    * the corrected evidence is a valid aware datetime that satisfies the shared
      chronology guard;
    * a reason and actor are supplied;
    * the linked replacement (if any) is still an unissued draft, and no funded
      correction has been confirmed.

    Owner remediation O1: every guard reads the AUTHORITATIVE current row (not the
    caller's copy or an FK cache), the successor and funded state are reloaded, and
    the write is a durable conditional transition (CAS) that only applies while the
    retraction still equals the exact invalid value being audited. A stale second
    repair therefore sees the already-valid evidence and is rejected, so the first
    valid evidence and the first repair history are preserved and no duplicate audit
    row is written. The original evidence is preserved in a `RetractionRepairAudit`
    row; the same draft and reservations are kept; no second successor is created.
    Original PDFs, numbers and source state are untouched.
    """
    from django.utils import timezone
    from .models import (
        FUNDED_CORRECTION_CONFIRMED,
        FundedCorrectionProposal,
        RetractionRepairAudit,
    )

    fresh = Invoice.objects.get(pk=invoice.pk)  # authoritative row
    if fresh.status != INVOICE_STATUS_SUBMITTED:
        raise CorrectionServiceError(
            "Only a submitted invoice with a recorded retraction can be repaired."
        )
    if fresh.retracted_at is None:
        raise CorrectionServiceError(
            "There is no recorded retraction to repair. Use 'record retraction' instead."
        )
    if not reason or not reason.strip():
        raise CorrectionServiceError("A repair reason is required.")
    if not actor or not actor.strip():
        raise CorrectionServiceError("A repair actor is required.")

    # Valid existing evidence is immutable: this repair is only for evidence that
    # is currently chronologically invalid, judged against the authoritative value.
    try:
        _validate_retraction_chronology(fresh, fresh.retracted_at)
    except CorrectionServiceError:
        pass
    else:
        raise CorrectionServiceError(
            "The recorded retraction is already valid and cannot be changed. "
            "Valid evidence is immutable."
        )

    # The corrected evidence must itself satisfy the shared guard.
    _validate_retraction_chronology(fresh, corrected_date)

    # Only an unissued replacement may remain; reload the successor from the
    # database (O1) so a finalized/numbered replacement cannot be masked by a
    # cached draft object, and reload the funded-correction state.
    successor_id = fresh.superseded_by_id
    if successor_id:
        successor = Invoice.objects.get(pk=successor_id)
        if successor.number or successor.status != INVOICE_STATUS_DRAFT:
            raise CorrectionServiceError(
                "This retraction cannot be repaired: its replacement has already been "
                "issued. Correct the replacement through the normal flow instead."
            )
    if FundedCorrectionProposal.objects.filter(
        original=fresh, status=FUNDED_CORRECTION_CONFIRMED
    ).exists():
        raise CorrectionServiceError(
            "This retraction cannot be repaired: a funded correction has already "
            "been confirmed against this invoice."
        )

    original_retracted_at = fresh.retracted_at
    original_reference = fresh.retraction_reference
    note = (
        f"Retraction repaired {original_retracted_at.isoformat()} -> "
        f"{corrected_date.isoformat()} (Ref: {(reference or '').strip()}): {reason.strip()}"
    )
    new_reason = (fresh.correction_reason + "\n" + note).strip()

    # CAS: apply only while the authoritative retraction still equals the exact
    # invalid value we audited. A changed value means a stale/concurrent retry; the
    # current evidence is preserved and no audit row is created.
    updated = Invoice.objects.filter(
        pk=fresh.pk, status=INVOICE_STATUS_SUBMITTED, retracted_at=original_retracted_at,
    ).update(
        retracted_at=corrected_date,
        retraction_reference=(reference or "").strip(),
        correction_reason=new_reason,
        updated_at=timezone.now(),
    )
    if updated == 0:
        raise CorrectionServiceError(
            "This retraction changed concurrently; the repair was not applied. "
            "Reload the invoice and try again."
        )

    RetractionRepairAudit.objects.create(
        invoice=fresh,
        original_retracted_at=original_retracted_at,
        original_reference=original_reference,
        corrected_retracted_at=corrected_date,
        corrected_reference=(reference or "").strip(),
        reason=reason.strip(),
        actor=actor.strip(),
    )

    invoice.refresh_from_db()
    return invoice


@transaction.atomic
def create_replacement(original: Invoice, due_date: datetime.date) -> Invoice:
    """Preserve historical source links and transfer only active reservations.

    Retraction is a durable structured fact. A replacement can be abandoned
    without releasing billed sources, and an original has only one successor.

    This is the ordinary (unpaid) replacement entry point: it keeps the
    payment-bearing guard. The funded path (M3-004) calls `_build_replacement`
    directly after its own funded review, so the guard is never disabled
    globally (M3_004_TICKET integration design 1).
    """
    require_unpaid(original)
    return _build_replacement(original, due_date)


def _build_replacement(original: Invoice, due_date: datetime.date) -> Invoice:
    """Build/transfer a linked replacement draft without the unpaid guard.

    Shared by the ordinary guard-checked `create_replacement` and the funded
    correction service. Callers that reach this directly must already have
    validated the funded-review preconditions.
    """
    if original.status != INVOICE_STATUS_SUBMITTED:
        raise CorrectionServiceError(
            f"Cannot create replacement: original is '{original.status}', not 'submitted'."
        )

    original.refresh_from_db()
    if original.superseded_by_id:
        raise CorrectionServiceError("This invoice already has a linked replacement. Open that replacement.")
    if not original.retracted_at:
        raise CorrectionServiceError("Record the external retraction before creating a replacement.")
    # Revalidate stored evidence at the replacement seam: an old retraction that
    # precedes issue/submission must not let a replacement draft be built or
    # issued (owner remediation 2026-10-11). Original state is left untouched.
    _validate_retraction_chronology(original, original.retracted_at)
    from copy import deepcopy
    from .models import InvoiceWorkAllocation, PurchaseAllocation, MileageTripAllocation, InvoiceRateSegment

    replacement = Invoice.objects.create(
        client=original.client, status=INVOICE_STATUS_DRAFT, replacement_for=original,
        due_date=original.due_date or due_date,
        payment_term_override=original.frozen_terms or original.payment_term_override,
        late_wording_override=original.late_wording_override,
        omit_late_wording=original.omit_late_wording,
        due_date_override=original.due_date_override,
        document_snapshot=deepcopy(original.document_snapshot),
        correction_reason=f"Replacement for {original.number}",
    )
    # Each source has exactly one ACTIVE reservation. Historical invoice links
    # and every segment retain their IDs and contents across the whole chain.
    for alloc in original.allocations.all():
        alloc.is_active = False
        alloc.save(update_fields=["is_active"])
        copied = InvoiceWorkAllocation.objects.create(
            invoice=replacement, work_week=alloc.work_week,
            description_snapshot=alloc.description_snapshot,
            reviewed_prices=alloc.reviewed_prices,
        )
        for seg in alloc.segments.filter(is_current=True):
            InvoiceRateSegment.objects.create(allocation=copied, rate_id=seg.rate_id, day_kind=seg.day_kind,
                hourly_cents=seg.hourly_cents, allocated_hours=seg.allocated_hours,
                line_cents=seg.line_cents)
    for relation, model, source, value in (
        ("purchase_allocations", PurchaseAllocation, "purchase_id", "amount_cents_snapshot"),
        ("mileage_allocations", MileageTripAllocation, "trip_id", "entered_miles_snapshot"),
    ):
        for alloc in getattr(original, relation).all():
            alloc.is_active = False
            alloc.save(update_fields=["is_active"])
            model.objects.create(invoice=replacement, **{
                source: getattr(alloc, source), value: getattr(alloc, value),
                **({"pricing": alloc.pricing} if model is MileageTripAllocation else {})})
    original.superseded_by = replacement
    original.save(update_fields=["superseded_by", "updated_at"])

    return replacement


def resume_abandoned_replacement(invoice: Invoice) -> Invoice:
    """Explicitly resume an abandoned replacement draft (third-round follow-up).

    Abandonment is sticky: while a replacement is abandoned, no work week,
    purchase, trip or finalization may touch it — the owner must explicitly
    resume first. Resuming changes only the abandoned flag; reservations were
    never released and sources/numbers/evidence are untouched.
    """
    if invoice.status != INVOICE_STATUS_DRAFT:
        raise CorrectionServiceError(
            f"Only a draft can be resumed; this invoice is '{invoice.status}'."
        )
    if not invoice.replacement_for_id:
        raise CorrectionServiceError("This invoice is not a replacement draft.")
    if invoice.abandoned_at is None:
        raise CorrectionServiceError("This draft has not been abandoned.")
    # An abandoned replacement draft may only be resumed while its original's
    # retraction evidence remains chronologically valid (owner remediation
    # 2026-10-11); otherwise the draft could be resumed and later issued on
    # invalid evidence. Reload the authoritative original (O1), not the FK cache,
    # so a concurrently changed/invalid retraction cannot slip past. Original
    # state is untouched.
    original = Invoice.objects.get(pk=invoice.replacement_for_id)
    _validate_retraction_chronology(original, original.retracted_at)
    invoice.abandoned_at = None
    invoice.save(update_fields=["abandoned_at", "updated_at"])
    return invoice


# --- C6: Void -----------------------------------------------------------------


@transaction.atomic
def void_invoice(invoice: Invoice, reason: str) -> Invoice:
    """Void an unsubmitted finalized invoice.

    - Number and PDF are retained; number is never reused.
    - A submitted invoice requires external cancellation evidence first.
    """
    require_unpaid(invoice)

    if not reason or not reason.strip():
        raise CorrectionServiceError("A void reason is required.")

    if invoice.status == INVOICE_STATUS_SUBMITTED:
        raise CorrectionServiceError(
            "Cannot void a submitted invoice without recorded external "
            "cancellation. Record the retraction first."
        )
    if invoice.status not in (INVOICE_STATUS_FINALIZED, INVOICE_STATUS_DRAFT):
        raise CorrectionServiceError(
            f"Cannot void: invoice is '{invoice.status}'."
        )

    invoice.status = INVOICE_STATUS_VOID
    invoice.correction_reason = (invoice.correction_reason + f"\nVoided: {reason.strip()}").strip()
    invoice.save()
    return invoice


# --- C7: Payment-bearing guard -------------------------------------------------


def check_payment_guard(invoice: Invoice) -> list[str]:
    """M3-002 funded-invoice guard (M3_IMPLEMENTATION_HANDOFF C7).

    Active exposure is money that is currently `applied` on this invoice AND
    funded by a `received`/confirmed payment. A pending payment notice and a
    reversed application are not active exposure, so they never block a
    correction; but a genuinely funded invoice cannot use the ordinary unpaid
    void/replacement/revision route (M3_002_TICKET P7). Applications are never
    erased to make a guard pass (behavior 7).
    """
    from .models import APPLICATION_APPLIED, CLIENT_PAYMENT_RECEIVED, PaymentApplication

    exposure = PaymentApplication.objects.filter(
        invoice=invoice,
        status=APPLICATION_APPLIED,
        payment__status=CLIENT_PAYMENT_RECEIVED,
    ).exists()
    if exposure:
        return [
            "This invoice has confirmed applied payments. Use the guided "
            "receivables workflow (reverse or reallocate the payment) before "
            "voiding, replacing or revising it."
        ]
    return []


# --- C4: Legacy coverage -------------------------------------------------------


def get_covered_week_ids() -> set[int]:
    """Return set of WorkWeek IDs covered by legacy invoices.

    Reviewed covered weeks are excluded from expected-week generation
    and draft selection (M2-006 C4).
    """
    from .models import LegacyCoverage
    return set(
        LegacyCoverage.objects.filter(is_reviewed=True)
        .values_list("week_id", flat=True)
    )


def is_week_covered(week_id: int) -> bool:
    """Check if a specific week is covered by a reviewed legacy invoice."""
    from .models import LegacyCoverage
    return LegacyCoverage.objects.filter(week_id=week_id, is_reviewed=True).exists()


def require_unpaid(invoice):
    warnings = check_payment_guard(invoice)
    if warnings:
        raise CorrectionServiceError(" ".join(warnings))
