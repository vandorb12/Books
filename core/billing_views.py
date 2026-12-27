"""Owner-facing M2 revision and lifecycle screens."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from .models import Invoice, InvoiceRevision
from .corrections import CorrectionServiceError, void_invoice
from .invoice_revisions import RevisionForm, allowed, stage_revision, confirm_revision, cancel_revision
from .finalize import FinalizeServiceError


@login_required
def legacy_list(request):
    from . import report_links
    from .models import LegacyInvoice
    archives = LegacyInvoice.objects.select_related("client").order_by("-pk")
    total_count = archives.count()
    parsed_filter = report_links.parse_id_list(request, "invoice_ids")
    return_url = report_links.safe_return_url(request)
    if parsed_filter["active"]:
        if parsed_filter["ids"]:
            archives = archives.filter(pk__in=parsed_filter["ids"])
        else:
            archives = archives.none()
        matched_ids = list(archives.values_list("pk", flat=True))
        existing = set(matched_ids)
        missing_ids = [value for value in parsed_filter["ids"]
                       if value not in existing]
    else:
        matched_ids = []
        missing_ids = []
    filter_state = report_links.filter_context(
        param="invoice_ids", parsed=parsed_filter,
        matched_ids=matched_ids, missing_ids=missing_ids,
        return_url=return_url, total_count=total_count)
    return render(request, "core/legacy_list.html", {
        "archives": archives,
        "filter_state": filter_state,
        "total_count": total_count,
    })


@login_required
def legacy_edit(request, pk=None):
    from .models import LegacyInvoice
    from .legacy import LegacyInvoiceForm, save_legacy
    from django.core.exceptions import ValidationError
    archive = get_object_or_404(LegacyInvoice, pk=pk, reviewed_at__isnull=True) if pk else None
    form = LegacyInvoiceForm(request.POST or None, request.FILES or None, instance=archive)
    if request.method == "POST" and form.is_valid():
        try:
            archive = save_legacy(form)
            return redirect("legacy_detail", pk=archive.pk)
        except ValidationError as error:
            form.add_error(None, error)
    return render(request, "core/legacy_edit.html", {"form": form})


@login_required
def legacy_detail(request, pk):
    from .models import LegacyInvoice
    from .legacy import review_legacy, legacy_conflicts
    from django.core.exceptions import ValidationError
    archive = get_object_or_404(LegacyInvoice, pk=pk)
    if request.method == "POST" and request.POST.get("review_confirmed"):
        try:
            review_legacy(archive, request.user.username)
            messages.success(request, "Legacy evidence reviewed. No payment or revenue was created.")
        except ValidationError as error:
            messages.error(request, str(error))
    from .receivables import legacy_projection
    from django.utils import timezone

    projection = legacy_projection(archive, timezone.localdate())
    applications = archive.payment_applications.select_related("payment").order_by("created_at")
    return render(
        request,
        "core/legacy_detail.html",
        {"archive": archive, "conflicts": legacy_conflicts(archive), "projection": projection, "applications": applications},
    )


@login_required
def legacy_pdf(request, pk):
    from .models import LegacyInvoice
    from django.http import FileResponse, Http404
    from pathlib import Path
    import hashlib
    import io
    archive = get_object_or_404(LegacyInvoice, pk=pk)
    path = Path(archive.document_path) if archive.document_path else None
    if path is None or not path.is_file():
        raise Http404("No original PDF is stored.")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != archive.document_sha256:
        raise Http404("The stored document does not match its recorded hash.")
    return FileResponse(io.BytesIO(data), as_attachment=True, filename=f"legacy-{archive.pk}.pdf", content_type="application/pdf")


@login_required
def numbering_setup(request):
    from django import forms
    from django.core.exceptions import ValidationError
    from django.utils import timezone
    from .legacy import review_next_number
    from .finalize import get_next_number_preview
    class NumberForm(forms.Form):
        year = forms.IntegerField(min_value=2000, max_value=3000, initial=timezone.localdate().year)
        next_number = forms.IntegerField(min_value=1, label="Next sequence number")
        reason = forms.CharField(label="Reason / reviewed legacy-number evidence")
        confirmed = forms.BooleanField(label="I reviewed the existing and legacy numbers; lower numbers will not be reused.")
    year = timezone.localdate().year
    preview = get_next_number_preview(year)
    form = NumberForm(request.POST or None, initial={"next_number": int(preview.split("-")[1])})
    if request.method == "POST" and form.is_valid():
        try:
            review_next_number(form.cleaned_data["year"], form.cleaned_data["next_number"], request.user.username, form.cleaned_data["reason"])
            messages.success(request, "Next-number setup recorded. No invoice has been issued.")
            return redirect("invoice_draft_list")
        except ValidationError as error:
            form.add_error(None, error)
    return render(request, "core/numbering_setup.html", {"form": form, "preview": preview})


@login_required
def revision_edit(request, pk):
    invoice = get_object_or_404(Invoice, pk=pk)
    try:
        allowed(invoice)
    except CorrectionServiceError as error:
        messages.error(request, str(error))
        return redirect("invoice_detail", pk=pk)
    form = RevisionForm(invoice, request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            revision = stage_revision(invoice, form.proposed(), form.cleaned_data["reason"],
                request.user.username, form.cleaned_data["unsent_confirmed"])
            return redirect("invoice_revision_review", pk=revision.pk)
        except CorrectionServiceError as error:
            form.add_error(None, error)
    return render(request, "core/invoice_revision_edit.html", {"invoice": invoice, "form": form})


def differences(before, after):
    rows = []
    def add(label, old, new):
        if old != new:
            rows.append((label, old, new))
    for key, label in (("due_date", "Due date"), ("payment_term", "Payment terms"),
                       ("late_wording", "Late-payment wording"), ("payment_to", "Payment instructions")):
        add(label, before[key], after[key])
    for party, title in (("business", "Sender"), ("client", "Client")):
        for key, label in (("name", "name"), ("email", "email"),
                           ("postal_address", "address"), ("phone", "phone"),
                           ("contact_details", "contact details")):
            add(f"{title} {label}", before[party].get(key, ""), after[party].get(key, ""))
    for old, new in zip(before["service_lines"], after["service_lines"]):
        add(f"{old['start']} description", old["description"], new["description"])
        if "correction_day" in new:
            add(f"{old['start']} day of hours change", "—",
                new["correction_day"] or "Day unknown (weekly total only)")
        for index, b in enumerate(new["segments"]):
            previous = old["segments"][index]["hours"] if index < len(old["segments"]) else "0"
            kind = "weekend " if b.get("day_kind") == "weekend" else ""
            add(f"{old['start']} {kind}hours at ${b['hourly_cents']/100:.2f}", previous, b["hours"])
        add(f"{old['start']} service amount", f"${old['cents']/100:.2f}", f"${new['cents']/100:.2f}")
    for old, new in zip(before["purchases"], after["purchases"]):
        add(old["description"], f"${old['cents']/100:.2f}", f"${new['cents']/100:.2f}")
    for old, new in zip(before["trips"], after["trips"]):
        add(f"Trip #{old['trip_id']} miles", old["miles"], new["miles"])
    return rows


@login_required
def revision_review(request, pk):
    from .invoice_work_links import resolve_revision_work_links
    revision = get_object_or_404(InvoiceRevision.objects.select_related("invoice"), pk=pk)
    if request.method == "POST":
        if request.POST.get("action") == "cancel":
            cancel_revision(revision)
            messages.success(request, "Correction cancelled. The current invoice and PDF were kept.")
            return redirect("invoice_detail", pk=revision.invoice_id)
        if request.POST.get("action") == "confirm":
            try:
                from .week_identity import week_login_context
                invoice = confirm_revision(
                    revision, user=request.user, **week_login_context(request))
                messages.success(request, "Correction applied. Earlier invoice versions remain available.")
                return redirect("invoice_detail" if invoice.status == "finalized" else "invoice_draft_detail", pk=invoice.pk)
            except CorrectionServiceError as error:
                messages.error(request, str(error))
            except FinalizeServiceError as error:
                # D4: a PDF render/storage failure is recoverable. The revision is
                # still pending (the service rolled back), the original PDF is
                # unchanged, and the owner can retry once storage is available.
                messages.error(
                    request,
                    "The corrected invoice could not be produced right now. The "
                    "original PDF is unchanged and the correction was not applied. "
                    "Fix the rendering/storage issue and confirm again.",
                )
    return render(request, "core/invoice_revision_review.html", {"revision": revision,
        "changes": differences(revision.before_snapshot, revision.proposed_snapshot),
        "work_links": resolve_revision_work_links(revision)})


@login_required
@require_POST
def resume_replacement(request, pk):
    from .corrections import resume_abandoned_replacement
    invoice = get_object_or_404(Invoice, pk=pk)
    try:
        resume_abandoned_replacement(invoice)
        messages.success(
            request,
            "Replacement resumed. You can add or change lines and finalize it.")
    except CorrectionServiceError as error:
        messages.error(request, str(error))
    return redirect("invoice_draft_detail", pk=invoice.pk)


@login_required
def invoice_void(request, pk):
    invoice = get_object_or_404(Invoice, pk=pk)
    if request.method == "POST":
        try:
            void_invoice(invoice, request.POST.get("reason", ""))
            messages.success(request, "Invoice voided; its number and documents are preserved.")
            return redirect("invoice_detail", pk=pk)
        except CorrectionServiceError as error:
            messages.error(request, str(error))
    return render(request, "core/invoice_void.html", {"invoice": invoice})
