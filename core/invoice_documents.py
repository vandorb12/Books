"""Versioned invoice content. M2-005 snapshot contract; M2-006 history.

JSON contains exact integer cents and decimal strings. Rendering never resolves
live client/business defaults for an already issued version.
"""
from copy import deepcopy
from decimal import Decimal

from .models import Business, PAYMENT_TERM_CHOICES


def build_snapshot(invoice):
    from .invoices import resolve_invoice_terms
    old = deepcopy(invoice.document_snapshot or {})
    if old:
        header = {key: old.get(key, "") for key in (
            "business", "client", "payment_to", "payment_term", "late_wording")}
    else:
        business = Business.objects.first()
        terms = resolve_invoice_terms(invoice)
        header = {
            "business": {"name": business.name, "postal_address": business.postal_address,
                         "phone": business.phone, "contact_details": business.contact_details},
            "client": {"name": invoice.client.name, "email": invoice.client.email,
                       "postal_address": invoice.client.postal_address,
                       "phone": invoice.client.phone,
                       "contact_details": invoice.client.contact_details},
            "payment_to": business.payment_to,
            "payment_term": invoice.frozen_terms or terms["payment_term"],
            "late_wording": invoice.frozen_late_wording if invoice.frozen_terms else terms["late_wording"],
        }
    # Provenance for the M2 PDF deadline gate: recorded from the invoice's current
    # confirmed state at the moment this version is built/frozen, so each stored
    # version keeps the provenance that applied when it was rendered. Saved terms
    # and dates above are left untouched.
    header["due_date_override"] = bool(invoice.due_date_override)
    lines = []
    for alloc in invoice.allocations.select_related("work_week").order_by("pk"):
        segments = [{"id": seg.pk, "rate_id": seg.rate_id,
                     **({"day_kind": seg.day_kind} if seg.day_kind == "weekend" else {}),
                     "hourly_cents": seg.hourly_cents,
                     "hours": str(seg.allocated_hours), "cents": seg.line_cents}
                    for seg in alloc.segments.filter(is_current=True).order_by("pk")]
        lines.append({"allocation_id": alloc.pk, "week_id": alloc.work_week_id,
                      "description": alloc.description_snapshot,
                      "start": alloc.work_week.service_start_date.isoformat(),
                      "end": alloc.work_week.service_end_date.isoformat(),
                      "segments": segments,
                      "hours": str(sum((Decimal(s["hours"]) for s in segments), Decimal(0))),
                      "cents": sum(s["cents"] for s in segments)})
    purchases = [{"allocation_id": a.pk, "purchase_id": a.purchase_id,
                  "description": a.purchase.description, "vendor": a.purchase.vendor,
                  "date": a.purchase.purchase_date.isoformat(), "cents": a.amount_cents_snapshot,
                  "receipt_ids": list(a.purchase.receipts.values_list("pk", flat=True))}
                 for a in invoice.purchase_allocations.select_related("purchase").order_by("pk")]
    trips = [{"allocation_id": a.pk, "trip_id": a.trip_id, "miles": str(a.entered_miles_snapshot), **a.pricing}
             for a in invoice.mileage_allocations.order_by("pk")]
    service = sum(line["cents"] for line in lines)
    reimbursements = sum(line["cents"] for line in purchases)
    from .mileage import summarize_mileage
    mileage = summarize_mileage(trips)
    return {**header, "schema_version": 1, "invoice_id": invoice.pk,
            "number": invoice.number or "(unnumbered draft)",
            "issue_date": invoice.issue_date.isoformat() if invoice.issue_date else "",
            "due_date": invoice.due_date.isoformat() if invoice.due_date else "",
            "service_lines": lines, "purchases": purchases, "trips": trips,
            "service_cents": service, "reimbursements_cents": reimbursements,
            **mileage, "total_cents": service + reimbursements + mileage["mileage_cents"]}


def render_context(snapshot):
    result = deepcopy(snapshot)
    result["payment_term_label"] = dict(PAYMENT_TERM_CHOICES).get(
        snapshot["payment_term"], snapshot["payment_term"])
    # M2 PDF deadline gate (M2_M3_CLOSEOUT.md): a customer-facing issued PDF
    # shows only the explicit due date as the payment deadline and omits the
    # conflicting saved Net wording when the owner confirmed an overriding
    # deadline. New versions store the provenance explicitly; older stored
    # versions fall back to detecting the same-number conflict from the frozen
    # term and dates so re-rendered corrections behave consistently. Saved
    # terms, dates and late wording are never changed by this decision.
    if "due_date_override" in snapshot:
        omitted = bool(snapshot["due_date_override"])
    else:
        omitted = _snapshot_deadline_conflict(snapshot)
    result["payment_terms_omitted"] = omitted
    return result


def _snapshot_deadline_conflict(snapshot):
    import datetime
    from .invoices import suggest_payment_deadline
    term = snapshot.get("payment_term") or ""
    issue_raw = snapshot.get("issue_date") or ""
    due_raw = snapshot.get("due_date") or ""
    try:
        issue_date = datetime.date.fromisoformat(issue_raw) if issue_raw else None
        due_date = datetime.date.fromisoformat(due_raw) if due_raw else None
    except ValueError:
        return False
    if not issue_date or not due_date:
        return False
    suggested = suggest_payment_deadline(term, issue_date)
    return bool(suggested) and suggested != due_date


def freeze_snapshot(invoice):
    snapshot = build_snapshot(invoice)
    invoice.document_snapshot = snapshot
    invoice.frozen_service_cents = snapshot["service_cents"]
    invoice.frozen_reimbursements_cents = snapshot["reimbursements_cents"]
    invoice.frozen_total_cents = snapshot["total_cents"]
    invoice.frozen_terms = snapshot["payment_term"]
    invoice.frozen_late_wording = snapshot["late_wording"]
    return snapshot
