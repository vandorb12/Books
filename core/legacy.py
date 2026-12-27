"""Reviewed legacy evidence; never creates receipts or revenue (M2-006 C4/C5)."""
import datetime
import hashlib
import re
import uuid
from decimal import Decimal
from pathlib import Path

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from .models import (Invoice, LegacyInvoice, LegacyCoverage, WorkWeek, Engagement,
    ReimbursablePurchase, MileageTrip, InvoiceNumberSequence)


def known_number_floor(year):
    pattern = re.compile(rf"^{year}-(\d+)$")
    numbers = list(Invoice.objects.filter(number__startswith=f"{year}-").values_list("number", flat=True))
    numbers += list(LegacyInvoice.objects.filter(number__startswith=f"{year}-").values_list("number", flat=True))
    numbers += list(LegacyCoverage.objects.filter(original_invoice_number__startswith=f"{year}-").values_list("original_invoice_number", flat=True))
    return max((int(match.group(1)) for number in numbers if (match := pattern.fullmatch(number))), default=0)


class LegacyInvoiceForm(forms.ModelForm):
    total = forms.DecimalField(max_digits=12, decimal_places=2, min_value=0, required=False, label="Original total, if known")
    balance = forms.DecimalField(max_digits=12, decimal_places=2, min_value=0, required=False, label="Unpaid balance, if known")
    weeks = forms.ModelMultipleChoiceField(queryset=WorkWeek.objects.all(), required=False, label="Covered work weeks")
    engagement = forms.ModelChoiceField(queryset=Engagement.objects.all(), required=False, label="Or add a covered date range for this engagement")
    coverage_start = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}), label="First covered Monday")
    coverage_end = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}), label="Last covered Friday")
    pdf = forms.FileField(required=False, label="Original PDF (optional; does not establish payment or coverage by itself)")
    evidence_label = forms.ChoiceField(choices=[("reviewed_coverage", "Invoice/source evidence"), ("billed_through", "Billed-through statement (lower evidence)"), ("pdf_only", "PDF archive only; no reviewed coverage")])

    class Meta:
        model = LegacyInvoice
        fields = ["client", "original_id", "number", "issue_date", "due_date", "total", "balance", "externally_settled",
                  "evidence_source", "evidence_label", "notes", "weeks", "engagement", "coverage_start", "coverage_end", "covered_purchases", "covered_trips", "pdf"]
        widgets = {"issue_date": forms.DateInput(attrs={"type": "date"}), "due_date": forms.DateInput(attrs={"type": "date"})}

    def clean_number(self):
        return self.cleaned_data.get("number") or None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.initial["weeks"] = list(self.instance.coverage.values_list("week_id", flat=True))
            self.initial["total"] = Decimal(self.instance.original_total_cents) / 100 if self.instance.original_total_cents is not None else None
            self.initial["balance"] = Decimal(self.instance.known_balance_cents) / 100 if self.instance.known_balance_cents is not None else None

    def clean_pdf(self):
        upload = self.cleaned_data.get("pdf")
        if upload:
            if self.instance.document_path:
                raise forms.ValidationError("The original PDF is already retained. Keep it as source evidence.")
            if upload.size > 20 * 1024 * 1024 or upload.read(5) != b"%PDF-":
                raise forms.ValidationError("Choose a PDF smaller than 20 MiB.")
            upload.seek(0)
        return upload

    def clean(self):
        data = super().clean()
        client = data.get("client")
        for item in data.get("weeks", []):
            if client and item.engagement.client_id != client.pk:
                self.add_error("weeks", "Every selected week must belong to this client.")
        for field in ("covered_purchases", "covered_trips"):
            if client and any(item.client_id != client.pk for item in data.get(field, [])):
                self.add_error(field, "Every selected source must belong to this client.")
        start, end, engagement = data.get("coverage_start"), data.get("coverage_end"), data.get("engagement")
        if start or end or engagement:
            if not (start and end and engagement):
                self.add_error("coverage_start", "Provide an engagement, first Monday and last Friday together.")
            elif start.weekday() != 0 or end.weekday() != 4 or end < start or (end-start).days > 3653:
                self.add_error("coverage_start", "Use a Monday-to-Friday range of at most ten years.")
            elif client and engagement.client_id != client.pk:
                self.add_error("engagement", "The engagement must belong to this client.")
        if data.get("externally_settled") and data.get("balance") not in (None, Decimal(0)):
            self.add_error("balance", "An externally settled archive cannot also have an unpaid balance.")
        if data.get("total") is not None and data.get("balance") is not None and data["balance"] > data["total"]:
            self.add_error("balance", "The unpaid balance cannot exceed the original total.")
        return data


@transaction.atomic
def save_legacy(form):
    archive = form.save(commit=False)
    if archive.reviewed_at:
        raise ValidationError("Reviewed archive evidence cannot be overwritten.")
    if archive.pk:
        archive.coverage.filter(is_reviewed=False).delete()
    archive.original_total_cents = int(form.cleaned_data["total"] * 100) if form.cleaned_data["total"] is not None else None
    archive.known_balance_cents = int(form.cleaned_data["balance"] * 100) if form.cleaned_data["balance"] is not None else None
    if archive.externally_settled:
        archive.known_balance_cents = 0
    upload = form.cleaned_data.get("pdf")
    if upload:
        raw = upload.read()
        directory = Path(settings.DATA_DIR) / "legacy"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{uuid.uuid4().hex}.pdf"
        with path.open("xb") as stream:
            stream.write(raw)
        archive.document_path, archive.document_sha256, archive.document_size = str(path), hashlib.sha256(raw).hexdigest(), len(raw)
    archive.save()
    form.save_m2m()
    weeks = list(form.cleaned_data["weeks"])
    start = form.cleaned_data.get("coverage_start")
    if start:
        end, engagement = form.cleaned_data["coverage_end"], form.cleaned_data["engagement"]
        while start <= end:
            week, _ = WorkWeek.objects.get_or_create(engagement=engagement, service_start_date=start,
                defaults={"service_end_date": start + datetime.timedelta(days=4), "baseline_hours": engagement.expected_weekly_hours})
            weeks.append(week)
            start += datetime.timedelta(days=7)
    for week in {week.pk: week for week in weeks}.values():
        LegacyCoverage.objects.create(legacy_invoice=archive, week=week,
            original_invoice_id=f"legacy:{archive.pk}", original_invoice_number=archive.number or "",
            client=archive.client.name, evidence_source=archive.evidence_source, evidence_label=archive.evidence_label)
    return archive


def legacy_conflicts(archive):
    issues = []
    if archive.number and Invoice.objects.filter(number=archive.number).exists():
        issues.append("This invoice number has already been issued by this app.")
    for coverage in archive.coverage.select_related("week"):
        if LegacyCoverage.objects.filter(week=coverage.week, is_reviewed=True).exclude(legacy_invoice=archive).exists():
            issues.append(f"Work week {coverage.week.service_start_date} already has reviewed legacy coverage.")
        if coverage.week.allocations.exists():
            issues.append(f"Work week {coverage.week.service_start_date} is already allocated to an app invoice.")
    for relation, label in ((archive.covered_purchases, "Purchase"), (archive.covered_trips, "Trip")):
        for source in relation.all():
            if source.allocations.exists() or source.legacy_invoices.filter(reviewed_at__isnull=False).exclude(pk=archive.pk).exists():
                issues.append(f"{label} #{source.pk} already belongs to another billed record.")
    return issues


@transaction.atomic
def review_legacy(archive, actor):
    archive.refresh_from_db()
    if archive.reviewed_at:
        return archive
    conflicts = legacy_conflicts(archive)
    if conflicts:
        raise ValidationError(conflicts)
    archive.reviewed_at = timezone.now()
    archive.reviewer = actor
    archive.save(update_fields=["reviewed_at", "reviewer", "updated_at"])
    if archive.evidence_label != "pdf_only":
        archive.coverage.update(is_reviewed=True, reviewer=actor, reviewed_at=archive.reviewed_at)
    return archive


@transaction.atomic
def review_next_number(year, next_number, actor, reason):
    seq, _ = InvoiceNumberSequence.objects.get_or_create(year=year)
    floor = max(seq.last_number, known_number_floor(year))
    if next_number <= floor:
        raise ValidationError(f"The next number must be at least {floor + 1}; earlier numbers stay reserved.")
    seq.last_number = next_number - 1
    seq.reviewed_at = timezone.now()
    seq.reviewed_by = actor
    seq.review_note = (seq.review_note + f"\n{actor}: next {year}-{next_number:03d}. {reason}").strip()
    seq.save()
