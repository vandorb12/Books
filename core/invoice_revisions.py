"""Staged, reviewed corrections under M2-006 C1/C3; no payment mutations."""
import datetime
import hashlib
import json
from copy import deepcopy
from decimal import Decimal, InvalidOperation

from django import forms
from django.db import transaction
from .models import Invoice, InvoiceRevision, InvoiceSourceChange, InvoiceRateSegment, PurchaseCorrection, PAYMENT_TERM_CHOICES
from .invoice_documents import build_snapshot, freeze_snapshot
from .invoices import (
    InvoiceServiceError, _compute_allocation_cents, check_weekend_evidence, segment_key,
)


def signature(snapshot):
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()


def invoice_signature(invoice):
    return signature({"content": build_snapshot(invoice),
                      "version": invoice.pdf_versions.filter(is_current=True).values_list("pk", flat=True).first()})


def allowed(invoice, require_unpaid=True):
    from .corrections import CorrectionServiceError
    from .corrections import require_unpaid as _require_unpaid
    if require_unpaid:
        _require_unpaid(invoice)
    if invoice.abandoned_at or invoice.retracted_at or invoice.submission_date or invoice.status == "submitted":
        raise CorrectionServiceError("This invoice cannot be revised. Use its linked replacement after external retraction.")
    if invoice.status != "finalized" and not (invoice.status == "draft" and invoice.replacement_for_id):
        raise CorrectionServiceError("Only an unsent finalized invoice or its replacement draft can use this correction flow.")


def exact_hours(value):
    from .corrections import CorrectionServiceError
    try:
        result = Decimal(str(value))
        if not result.is_finite() or result < 0 or result > Decimal("9999.99") or result.as_tuple().exponent < -2:
            raise ValueError
        return result
    except (ValueError, InvalidOperation):
        raise CorrectionServiceError("Hours must be non-negative with at most two decimal places.")


def _hours_field(key, segment):
    return f"hours_{key}_{segment_key(segment)}"


def _weekend_price_options(line):
    """Weekend price fields for the weekend days this stored span really contains.

    A week billed entirely at the regular rate must still be correctable when a
    Saturday or Sunday hour turns up. Only the rate versions frozen on this line are
    offered, only for a span that actually reaches a weekend, and each field starts
    at zero hours. DEC-WORK-RATE-007 then refuses weekend-priced hours the recorded
    service days do not support, so the field alone never invents weekend work.
    """
    from .models import EffectiveRate

    start = datetime.date.fromisoformat(line["start"])
    end = datetime.date.fromisoformat(line["end"])
    if not any((start + datetime.timedelta(days=offset)).weekday() >= 5
               for offset in range((end - start).days + 1)):
        return []
    offered = {segment_key(segment) for segment in line["segments"]}
    extra = []
    for rate in EffectiveRate.objects.filter(
            pk__in=[segment["rate_id"] for segment in line["segments"]]).order_by("effective_from"):
        if rate.weekend_hourly_cents is None or segment_key(rate.pk, "weekend") in offered:
            continue
        extra.append(dict(rate_id=rate.pk, day_kind="weekend",
                          hourly_cents=rate.weekend_hourly_cents, hours="0", cents=0))
    return extra


def _reviewed_day(line, value, changed_segments):
    """Validate against the invoice's frozen rate versions, including at apply."""
    from .corrections import CorrectionServiceError
    from .models import EffectiveRate

    if value is None:
        return None
    try:
        day = datetime.date.fromisoformat(value)
        if not line["start"] <= day.isoformat() <= line["end"]:
            raise ValueError
    except (TypeError, ValueError):
        raise CorrectionServiceError("Choose a service day within the invoiced week.")
    rate = EffectiveRate.objects.filter(
        pk__in=[s["rate_id"] for s in line["segments"]],
        effective_from__lte=day,
    ).order_by("-effective_from").first()
    if (not rate or len(changed_segments) != 1
            or changed_segments[0]["rate_id"] != rate.pk
            or (changed_segments[0].get("day_kind") == "weekend")
            != (day.weekday() >= 5 and rate.weekend_hourly_cents is not None)
            or changed_segments[0]["hourly_cents"] != rate.hourly_cents_on(day)):
        raise CorrectionServiceError(
            "The changed rate does not match this day. Check the day and the hours at each rate.")
    return day


class RevisionForm(forms.Form):
    unsent_confirmed = forms.BooleanField(label="I confirm that no version of this invoice has been sent by any channel.")
    due_date = forms.DateField(widget=forms.DateInput(attrs={"type": "date"}))
    payment_term = forms.ChoiceField(choices=PAYMENT_TERM_CHOICES, label="Payment terms")
    late_wording = forms.CharField(required=False, max_length=2000, widget=forms.Textarea(attrs={"rows": 2}), label="Reviewed late-payment wording")
    business_name = forms.CharField(max_length=200, label="Sender name on this invoice")
    business_contact = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 2}), label="Sender contact details")
    business_address = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 2}), label="Sender mailing address")
    business_phone = forms.CharField(required=False, max_length=40, label="Sender phone")
    client_name = forms.CharField(max_length=200, label="Client name on this invoice")
    client_email = forms.EmailField(required=False, label="Client billing email")
    client_contact = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 2}), label="Client contact details")
    client_address = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 2}), label="Client billing address")
    client_phone = forms.CharField(required=False, max_length=40, label="Client phone")
    payment_to = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 2}), label="Payment instructions")
    reason = forms.CharField(widget=forms.Textarea(attrs={"rows": 2}), label="Reason for this correction")

    def __init__(self, invoice, *args, **kwargs):
        self.snapshot = build_snapshot(invoice)
        snap = self.snapshot
        initial = {key: snap.get(key, "") for key in ("due_date", "payment_term", "late_wording", "payment_to")}
        initial.update(business_name=snap["business"]["name"], business_contact=snap["business"].get("contact_details", ""),
            business_address=snap["business"].get("postal_address", ""), business_phone=snap["business"].get("phone", ""),
            client_name=snap["client"]["name"], client_email=snap["client"].get("email", ""), client_contact=snap["client"].get("contact_details", ""))
        initial.update(client_address=snap["client"].get("postal_address", ""), client_phone=snap["client"].get("phone", ""))
        super().__init__(*args, initial=initial, **kwargs)
        for line in snap["service_lines"]:
            key = str(line["allocation_id"])
            line["segments"].extend(_weekend_price_options(line))
            self.fields[f"description_{key}"] = forms.CharField(max_length=500, initial=line["description"], label=f"Service description: {line['start']} to {line['end']}")
            start = datetime.date.fromisoformat(line["start"])
            end = datetime.date.fromisoformat(line["end"])
            days = [start + datetime.timedelta(days=i) for i in range((end - start).days + 1)]
            self.fields[f"correction_day_{key}"] = forms.ChoiceField(
                label=f"Day of the hours change for the week of {start}",
                required=False,
                choices=[("", "Choose a day if changing hours")]
                + [(day.isoformat(), day.strftime("%A, %b %d")) for day in days]
                + [("undated", "Day unknown — adjust the weekly total")],
                help_text="Change the hours at the applicable rate below. Leave the day blank for text-only edits.",
            )
            for segment in line["segments"]:
                kind = "weekend " if segment.get("day_kind") == "weekend" else ""
                self.fields[_hours_field(key, segment)] = forms.DecimalField(max_digits=6, decimal_places=2, min_value=0,
                    initial=segment["hours"], label=f"{line['start']}: {kind}hours at ${Decimal(segment['hourly_cents']) / 100:.2f}")
        for purchase in snap["purchases"]:
            self.fields[f"purchase_{purchase['allocation_id']}"] = forms.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0.01"),
                initial=Decimal(purchase["cents"]) / 100, label=f"Reimbursement amount: {purchase['description']}")
        for trip in snap["trips"]:
            self.fields[f"trip_{trip['allocation_id']}"] = forms.DecimalField(max_digits=8, decimal_places=2, min_value=0,
                initial=trip["miles"], label=f"Miles for trip #{trip['trip_id']}")

    def clean(self):
        from .corrections import CorrectionServiceError
        data = super().clean()
        for line in self.snapshot["service_lines"]:
            key = line["allocation_id"]
            field = f"correction_day_{key}"
            day = data.get(field)
            changes = [seg for seg in line["segments"]
                       if data.get(_hours_field(key, seg), Decimal(seg["hours"]))
                       != Decimal(seg["hours"])]
            if not changes or field in self.errors:
                continue
            if not day:
                self.add_error(field, "Choose the day the hours changed or select Day unknown.")
            elif len(changes) > 1:
                self.add_error(field, "Change the hours at one price at a time, so this correction names one price.")
            elif day == "undated":
                if changes[0].get("day_kind") == "weekend":
                    self.add_error(field, "Day unknown cannot use the weekend price. Choose the Saturday or "
                                          "Sunday the work actually happened on.")
            else:
                try:
                    _reviewed_day(line, day, changes)
                except CorrectionServiceError as error:
                    self.add_error(field, error)
        return data

    def proposed(self):
        snap = deepcopy(self.snapshot)
        data = self.cleaned_data
        snap.update(due_date=data["due_date"].isoformat(), payment_term=data["payment_term"], late_wording=data["late_wording"], payment_to=data["payment_to"])
        snap["business"].update(name=data["business_name"], contact_details=data["business_contact"],
                                postal_address=data["business_address"], phone=data["business_phone"])
        snap["client"].update(name=data["client_name"], email=data["client_email"],
                              contact_details=data["client_contact"], postal_address=data["client_address"],
                              phone=data["client_phone"])
        for line in snap["service_lines"]:
            key = line["allocation_id"]
            line["description"] = data[f"description_{key}"]
            changed = []
            for segment in line["segments"]:
                if data[_hours_field(key, segment)] != Decimal(segment["hours"]):
                    changed.append(segment_key(segment))
                segment["hours"] = str(data[_hours_field(key, segment)])
            line["segments"] = [s for s in line["segments"] if "id" in s or Decimal(s["hours"])]
            if sum(Decimal(s["hours"]) for s in line["segments"]) != Decimal(line["hours"]):
                day = data[f"correction_day_{key}"]
                line["correction_day"] = None if day == "undated" else day
                # Day unknown still names the price the owner chose, so the week's
                # own record explains the invoice amount (DEC-WORK-CORRECTION-006).
                if day == "undated" and len(changed) == 1:
                    line["undated_rate"] = changed[0]
        for purchase in snap["purchases"]:
            purchase["cents"] = int(data[f"purchase_{purchase['allocation_id']}"] * 100)
        for trip in snap["trips"]:
            trip["miles"] = str(data[f"trip_{trip['allocation_id']}"])
        recalculate(snap)
        return snap


def recalculate(snapshot):
    for line in snapshot["service_lines"]:
        hours = [exact_hours(s["hours"]) for s in line["segments"]]
        total, cents = _compute_allocation_cents(list(zip(hours, [s["hourly_cents"] for s in line["segments"]])))
        for seg, value in zip(line["segments"], cents):
            seg["cents"] = value
        line["hours"] = str(sum(hours, Decimal(0)))
        exact_hours(line["hours"])
        line["cents"] = total
    snapshot["service_cents"] = sum(line["cents"] for line in snapshot["service_lines"])
    snapshot["reimbursements_cents"] = sum(p["cents"] for p in snapshot["purchases"])
    from .mileage import summarize_mileage
    if any(t.get("rate") for t in snapshot["trips"]):
        snapshot.update(summarize_mileage(snapshot["trips"]))
    snapshot["total_cents"] = (snapshot["service_cents"] + snapshot["reimbursements_cents"]
                               + snapshot.get("mileage_cents", 0))


@transaction.atomic
def stage_revision(invoice, proposed, reason, actor, unsent_confirmed):
    from .corrections import CorrectionServiceError
    allowed(invoice)
    if not unsent_confirmed:
        raise CorrectionServiceError("Confirm that this invoice has not been sent by any channel.")
    if not reason.strip():
        raise CorrectionServiceError("A correction reason is required.")
    before = build_snapshot(invoice)
    # Superseded proposals remain inspectable; none have changed the invoice.
    InvoiceRevision.objects.filter(invoice=invoice, status="pending").update(status="cancelled")
    return InvoiceRevision.objects.create(invoice=invoice, base_signature=invoice_signature(invoice), before_snapshot=before,
        proposed_snapshot=proposed, reason=reason.strip(), actor=actor, unsent_confirmed=True)


@transaction.atomic
def confirm_revision(revision, *, user=None, login_reference=None,
                     browser_label=None):
    """Apply a staged, reviewed invoice correction.

    M10-003 B: `user` is the signed-in account applying it, where the caller has
    one (the browser review page). It is recorded on the affected week's audit
    receipt alongside `revision.actor`, who staged that correction; the two are
    never merged, and an unresolvable text actor is never matched to a guessed
    account. `login_reference`/`browser_label` are the optional audit context of
    this sign-in. Signature, pending-state and payment guards are unchanged.
    """
    from .corrections import CorrectionServiceError
    revision.refresh_from_db()
    if revision.status != "pending":
        raise CorrectionServiceError("This correction has already been applied or cancelled.")
    invoice = Invoice.objects.get(pk=revision.invoice_id)
    allowed(invoice)
    if invoice_signature(invoice) != revision.base_signature:
        raise CorrectionServiceError("The invoice or its sources changed. Open a new correction and review it again.")
    return _apply_revision(revision, invoice, application_user=user,
                           login_reference=login_reference,
                           browser_label=browser_label)


@transaction.atomic
def confirm_funded_revision(revision, *, user=None, login_reference=None,
                            browser_label=None):
    """Apply a reviewed funded-correction invoice change through the same source
    seam as ordinary revisions (WorkAdjustment + week reconfirmation +
    InvoiceSourceChange + new PDF version), but without the unpaid guard: the
    funded review is the authorization, and `require_unpaid` is never globally
    disabled (M3_004_TICKET integration design 1; M3_IMPLEMENTATION_HANDOFF
    source-work integration). Rate-boundary splits stay exact.

    M10-003 B: the applying account and sign-in context are recorded on the
    affected week's audit receipt, separately from the actor who staged the
    funded correction.
    """
    from .corrections import CorrectionServiceError
    revision.refresh_from_db()
    if revision.status != "pending":
        raise CorrectionServiceError("This funded correction change has already been applied or cancelled.")
    invoice = Invoice.objects.get(pk=revision.invoice_id)
    if invoice.abandoned_at or invoice.retracted_at or invoice.submission_date or invoice.status == "submitted":
        raise CorrectionServiceError("This invoice cannot be corrected in place. Use its linked replacement.")
    if invoice.status != "finalized":
        raise CorrectionServiceError("Only an unsent finalized invoice can be corrected under the same number.")
    if invoice_signature(invoice) != revision.base_signature:
        raise CorrectionServiceError("The invoice or its sources changed. Cancel this funded correction and review it again.")
    return _apply_revision(revision, invoice, enforce_unpaid=False,
                           application_user=user,
                           login_reference=login_reference,
                           browser_label=browser_label)


def _apply_revision(revision, invoice, enforce_unpaid=True, *,
                    application_user=None, login_reference=None,
                    browser_label=None):
    from .corrections import CorrectionServiceError, correct_finalized_invoice
    from .week_changes import (
        SOURCE_FUNDED_CORRECTION, SOURCE_INVOICE_REVISION, WeekChangeConflict,
        execute_invoice_week_change,
    )
    before, proposed = revision.before_snapshot, deepcopy(revision.proposed_snapshot)
    recalculate(proposed)
    for old, new in zip(before["service_lines"], proposed["service_lines"]):
        if old == new:
            continue
        allocation = invoice.allocations.select_related("work_week").get(pk=old["allocation_id"])
        ww = allocation.work_week
        # Only a real hour change touches the week. A description-only revision
        # rewrites the line text and never invents hours or bumps the revision.
        changed = [segment for index, segment in enumerate(new["segments"])
                   if index >= len(old["segments"])
                   or Decimal(old["segments"][index]["hours"]) != Decimal(segment["hours"])]
        hours_delta = Decimal(new["hours"]) - ww.effective_hours
        if hours_delta == 0 and changed:
            # A pure re-split changes the invoiced amount while leaving the week's
            # total, and therefore its own record, untouched. Refuse it: change one
            # price at a time so each amount has a dated, receipted command behind it.
            raise CorrectionServiceError(
                "This correction moves hours between prices without changing the week's total. "
                "Change one price at a time.")
        if hours_delta != 0:
            service_date = _reviewed_day(old, new.get("correction_day"), changed)
            try:
                check_weekend_evidence(ww, new["segments"], service_date, hours_delta)
            except InvoiceServiceError as error:
                raise CorrectionServiceError(error.messages[0]) from None
            # M10-003 B: the week change carries the same revision claim and
            # append-only receipt an ordinary edit has, and it stays behind this
            # invoice's own seam (pending revision, active allocation, payment
            # guard). A stale week is a conflict: the whole correction rolls
            # back, nothing is half-applied.
            try:
                execute_invoice_week_change(
                    week_id=ww.pk,
                    expected_revision=ww.revision,
                    invoice_revision=revision,
                    hours_delta=hours_delta,
                    service_date=service_date,
                    # Day unknown names the price the owner chose, so the week's
                    # own record explains the invoice amount. A weekend price is
                    # refused: it needs a Saturday or Sunday service date.
                    undated_rate=(new.get("undated_rate")
                                  if new.get("correction_day") is None and len(changed) == 1 else None),
                    reason=revision.reason,
                    staged_by=revision.actor,
                    user=application_user,
                    login_reference=login_reference,
                    browser_label=browser_label,
                    source=(SOURCE_INVOICE_REVISION if enforce_unpaid
                            else SOURCE_FUNDED_CORRECTION),
                    require_unpaid=enforce_unpaid,
                )
            except WeekChangeConflict as exc:
                raise CorrectionServiceError(
                    "The invoice or its sources changed. " + str(exc)
                ) from exc
        allocation.description_snapshot = new["description"]
        allocation.save(update_fields=["description_snapshot", "updated_at"])
        allocation.segments.filter(is_current=True).update(is_current=False)
        for segment in new["segments"]:
            InvoiceRateSegment.objects.create(allocation=allocation, rate_id=segment["rate_id"],
                day_kind=segment.get("day_kind", "regular"),
                hourly_cents=segment["hourly_cents"], allocated_hours=segment["hours"], line_cents=segment["cents"])
        InvoiceSourceChange.objects.create(revision=revision, kind="work", source_id=ww.pk, before=old, after=new)
    for old, new in zip(before["purchases"], proposed["purchases"]):
        if old["cents"] == new["cents"]:
            continue
        allocation = invoice.purchase_allocations.select_related("purchase").get(pk=old["allocation_id"])
        purchase = allocation.purchase
        PurchaseCorrection.objects.create(purchase=purchase, previous_amount_cents=purchase.amount_cents,
            new_amount_cents=new["cents"], reason=revision.reason, actor=revision.actor)
        purchase.amount_cents = new["cents"]
        purchase.save(update_fields=["amount_cents", "updated_at"])
        allocation.amount_cents_snapshot = new["cents"]
        allocation.save(update_fields=["amount_cents_snapshot"])
        InvoiceSourceChange.objects.create(revision=revision, kind="purchase", source_id=purchase.pk, before=old, after=new)
    for old, new in zip(before["trips"], proposed["trips"]):
        if old["miles"] == new["miles"]:
            continue
        allocation = invoice.mileage_allocations.select_related("trip").get(pk=old["allocation_id"])
        allocation.trip.entered_miles = Decimal(new["miles"])
        allocation.trip.save(update_fields=["entered_miles", "updated_at"])
        allocation.entered_miles_snapshot = Decimal(new["miles"])
        allocation.save(update_fields=["entered_miles_snapshot"])
        InvoiceSourceChange.objects.create(revision=revision, kind="trip", source_id=allocation.trip_id, before=old, after=new)
    invoice.document_snapshot = proposed
    invoice.due_date = datetime.date.fromisoformat(proposed["due_date"])
    invoice.payment_term_override = proposed["payment_term"]
    invoice.omit_late_wording = not bool(proposed["late_wording"])
    invoice.late_wording_override = proposed["late_wording"]
    # M2 PDF deadline gate (M2_M3_CLOSEOUT.md): recompute the deadline provenance
    # for the corrected version from the proposed term and dates, so a same-number
    # correction keeps carrying the override provenance (or clears it when the
    # corrected deadline now matches the saved term). Saved terms/dates unchanged.
    from .invoices import suggest_payment_deadline
    suggested = suggest_payment_deadline(proposed["payment_term"], invoice.issue_date) if invoice.issue_date else None
    invoice.due_date_override = bool(suggested) and invoice.due_date != suggested
    freeze_snapshot(invoice)
    invoice.correction_reason = (invoice.correction_reason + f"\nCorrection by {revision.actor}: {revision.reason}").strip()
    if invoice.status == "finalized":
        correct_finalized_invoice(invoice, invoice.due_date, enforce_unpaid=enforce_unpaid)
    else:
        invoice.save()
    revision.status = "applied"
    revision.save(update_fields=["status", "updated_at"])
    return invoice


@transaction.atomic
def cancel_revision(revision):
    InvoiceRevision.objects.filter(pk=revision.pk, status="pending").update(status="cancelled")
