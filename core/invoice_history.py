"""UX-I1 read-only invoice detail/history projection for the invoice list.

Controlling document: M2_M3_UX_INVOICE_HISTORY.md. This module turns one
already-loaded Invoice (with its related rows prefetched by the list view)
into a compact, bounded, read-only fact bundle for the inline "Details &
history" disclosure. It performs no writes and no financial/accounting logic.

Data-access rule (ticket acceptance): every related collection is read from
the list view's prepared `select_related`/`prefetch_related` caches, so a
disclosure never triggers a per-field query, and audit lists are capped so a
row never fetches unbounded history. Full history stays on the detail page.

Withdrawal-reason rule (ticket requirement 4): there is no structured
withdrawal-reason field on Invoice. `retraction_reference`/`submission_reference`
are references, not reasons; a `RetractionRepairAudit.reason` is an
evidence-date repair explanation, not the reason the invoice was withdrawn; and
`Invoice.correction_reason` is auto-generated operational text, not a recorded
withdrawal reason. We therefore never infer a withdrawal reason from free text.
`withdrawal_reason` is None whenever no trustworthy withdrawal-reason source
exists, and the template renders "No reason recorded."

Correction-reason rule (review follow-up): the staged-correction reason comes
only from a real `applied` `InvoiceRevision`; a pending/cancelled revision is
labeled by its state rather than presented as applied. A funded replacement also
carries a structured `FundedCorrectionProposal.reason` on its original/replacement
link, shown with its confirmed state and mode, kept distinct from the withdrawal
reason. Snapshot presence is `bool(invoice.document_snapshot)` (an issued
purchase-only invoice has a snapshot and reports no service weeks, not "draft");
service weeks/links are read from the issued snapshot only, so an unissued draft
that inherited the original's snapshot never presents that copied work as its own.
"""

from .invoice_work_links import resolve_work_links
from .models import FUNDED_CORRECTION_CONFIRMED

# Cap the audit rows shown inline; the detail page shows the full history.
# The list view prefetches MAX+1 rows so truncation is known without an
# unbounded fetch; these caps keep the inline disclosure bounded.
MAX_INLINE_RETRACTION_REPAIRS = 3
MAX_INLINE_PDF_VERSIONS = 12


def _lifecycle_label(invoice) -> str:
    """Concise lifecycle state label (separate from payment status)."""
    if invoice.status == "void":
        return "Void"
    if invoice.status == "draft":
        if invoice.abandoned_at:
            return "Abandoned replacement draft"
        if invoice.replacement_for_id:
            return "Replacement draft (unissued)"
        return "Draft"
    if invoice.status == "finalized":
        return "Awaiting submission"
    # submitted
    if invoice.superseded_by_id is not None:
        return "Replaced (historical)"
    if invoice.retracted_at is not None:
        return "Retracted (awaiting replacement)"
    return "Submitted"


def _relationship(invoice) -> dict:
    """Bidirectional original/replacement links using already-selected FKs.

    A successor that is still an unissued draft is labeled draft and never
    given an invented number. A recorded withdrawal with no successor is
    flagged separately from an issued replacement chain.
    """
    replaces = None
    if invoice.replacement_for_id is not None:
        original = invoice.replacement_for
        replaces = {
            "pk": original.pk,
            "number": original.number,
            "label": original.number or "draft (unissued)",
            "is_draft": not original.number,
        }
    replaced_by = None
    if invoice.superseded_by_id is not None:
        successor = invoice.superseded_by
        replaced_by = {
            "pk": successor.pk,
            "number": successor.number,
            "label": successor.number or "draft (unissued)",
            "is_draft": not successor.number,
        }
    awaiting_replacement = invoice.retracted_at is not None and invoice.superseded_by_id is None
    return {
        "replaces": replaces,
        "replaced_by": replaced_by,
        "awaiting_replacement": awaiting_replacement,
    }


def _amounts(invoice) -> dict:
    """Frozen issued totals, or draft/current estimates for an unissued draft."""
    issued = invoice.frozen_total_cents is not None
    if issued:
        service = invoice.frozen_service_cents or 0
        reimbursements = invoice.frozen_reimbursements_cents or 0
        total = invoice.frozen_total_cents
        label = "Frozen (issued)"
    else:
        # Draft: sum only the current rate segments from the list view's
        # prefetched caches (no per-row aggregate, no superseded rate history).
        service = 0
        for alloc in invoice.allocations.all():
            current = getattr(alloc, "prefetched_current_segments", None)
            if current is None:
                current = [segment for segment in alloc.segments.all() if segment.is_current]
            service += sum(segment.line_cents for segment in current)
        reimbursements = sum(
            alloc.amount_cents_snapshot for alloc in invoice.purchase_allocations.all()
        )
        total = service + reimbursements + invoice.mileage_summary["mileage_cents"]
        label = "Draft / current estimates"
    return {
        "issued": issued,
        "label": label,
        "service_cents": service,
        "reimbursements_cents": reimbursements,
        "mileage_cents": total - service - reimbursements,
        "total_cents": total,
    }


def _pdf_versions(invoice) -> dict:
    """Version numbers only (no PDF bytes/preview), bounded to the newest rows.

    The list view prefetches the newest MAX+1 versions ordered by -version, so
    the current (highest) version is always present; `submitted_version` comes
    from the invoice row itself and is never lost to the cap.
    """
    pdf_rows = getattr(invoice, "prefetched_pdf_versions", None)
    if pdf_rows is None:
        pdf_rows = invoice.pdf_versions.all()
    raw = sorted(
        ({"version": pdf.version, "is_current": pdf.is_current} for pdf in pdf_rows),
        key=lambda item: item["version"], reverse=True,
    )
    truncated = len(raw) > MAX_INLINE_PDF_VERSIONS
    shown = raw[:MAX_INLINE_PDF_VERSIONS]
    shown.sort(key=lambda item: item["version"])
    current_version = next((v["version"] for v in raw if v["is_current"]), None)
    return {
        "versions": shown,
        "truncated": truncated,
        "current_version": current_version,
        "submitted_version": invoice.submitted_pdf_version,
    }


def _correction_reason(invoice):
    """Latest applied InvoiceRevision reason, else the newest revision's state.

    This is the staged-correction reason, deliberately separate from the
    withdrawal reason. Only a revision whose status is the real `applied` status
    supplies a reason; a pending or cancelled proposal is labeled by its state
    instead of being shown as applied. The whole `Invoice.correction_reason`
    operational blob is never exposed here. The list view prefetches the newest
    applied revision and the newest revision of any status, so this reads from
    bounded caches.
    """
    applied = getattr(invoice, "prefetched_applied_revisions", None)
    if applied is None:
        applied = invoice.revisions.filter(status="applied").order_by("-created_at")[:1]
    for revision in applied:
        reason = (revision.reason or "").strip()
        if reason:
            return {"reason": reason, "state": "applied"}
    latest = getattr(invoice, "prefetched_latest_revision", None)
    if latest is None:
        latest = invoice.revisions.all().order_by("-created_at")[:1]
    for revision in latest:
        state = {"pending": "proposed", "cancelled": "cancelled"}.get(revision.status, revision.status)
        return {"reason": None, "state": state}
    return None


def _funded_correction_reason(invoice):
    """Applicable confirmed FundedCorrectionProposal reason (original or replacement link).

    A funded replacement records a structured proposal reason on the link between
    the historical original and its replacement. It is shown with its confirmed
    state and mode, deliberately distinct from the withdrawal reason and from a
    staged InvoiceRevision. The list view prefetches only confirmed proposals
    through both links, so this reads from bounded caches.
    """
    for attr, related in (
        ("prefetched_funded_as_original", "funded_corrections"),
        ("prefetched_funded_as_replacement", "funded_correction_of"),
    ):
        rows = getattr(invoice, attr, None)
        if rows is None:
            # Not reached through the list view's prefetch (e.g. a direct call):
            # still bounded — one confirmed proposal per link.
            rows = getattr(invoice, related).filter(
                status=FUNDED_CORRECTION_CONFIRMED,
            ).order_by("-created_at")[:1]
        for proposal in rows:
            reason = (proposal.reason or "").strip()
            if reason:
                return {
                    "reason": reason,
                    "state": "confirmed",
                    "mode_display": proposal.get_mode_display(),
                }
    return None


def build_invoice_history(invoice) -> dict:
    """Build the read-only inline history bundle for one prefetched invoice."""
    snapshot = invoice.document_snapshot or {}
    issued = invoice.frozen_total_cents is not None
    repairs_raw = getattr(invoice, "prefetched_retraction_repairs", None)
    if repairs_raw is None:
        repairs_raw = invoice.retraction_repairs.all()
    all_repairs = list(repairs_raw)
    retraction_repairs = all_repairs[:MAX_INLINE_RETRACTION_REPAIRS]
    # Service weeks/links come from the issued snapshot only. An unissued draft
    # may inherit the original's snapshot, but that copied work is not the
    # draft's own, so work history is omitted until the draft is issued.
    work_links = resolve_work_links(invoice, snapshot) if issued else []
    return {
        "invoice": invoice,
        "lifecycle": _lifecycle_label(invoice),
        "relationship": _relationship(invoice),
        "amounts": _amounts(invoice),
        "work_links": work_links,
        "issued": issued,
        "has_snapshot": bool(invoice.document_snapshot),
        "work_history_omitted": not issued,
        "dates": {
            "issue_date": invoice.issue_date,
            "due_date": invoice.due_date,
            "submission_date": invoice.submission_date,
            "retracted_at": invoice.retracted_at,
        },
        "references": {
            "submission_reference": invoice.submission_reference or None,
            "retraction_reference": invoice.retraction_reference or None,
        },
        # No trustworthy withdrawal-reason source exists (documented gap).
        "withdrawal_reason": None,
        "correction_reason": _correction_reason(invoice),
        "funded_correction_reason": _funded_correction_reason(invoice),
        "pdf": _pdf_versions(invoice),
        "retraction_repairs": retraction_repairs,
        "retraction_repairs_truncated": len(all_repairs) > MAX_INLINE_RETRACTION_REPAIRS,
    }
