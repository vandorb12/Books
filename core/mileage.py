"""Personal vehicle mileage domain service (M2-004 independent part).

Controlling documents: M2_004_TICKET.md, M0_SCOPE.md (Personal Vehicle
Mileage), M0_INVOICE_CONTRACT.md, DECISIONS.md (DEC-BILL-MILE-001,
DEC-M2-MILE-DETAIL-001).

Provides:
- create_trip: capture a dated trip (exact Decimal miles, no rate/amount)
- get_unbilled_trips: trips not reserved by any invoice
- get_draft_trips: trips reserved by a draft
- allocate_trips_to_draft: atomically reserve trips for a draft
- release_trips: release trips from a draft (abandon path)

Only explicitly selected trips carry a frozen price. No tax inference.
A missing rate is an explicit blocked subfeature, not zero dollars.
"""

from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from .models import (
    INVOICE_STATUS_DRAFT,
    MileageTrip,
    MileageTripAllocation,
)


class MileageServiceError(ValidationError):
    """Domain-level error for mileage operations."""


def create_trip(
    client,
    trip_date,
    start_location,
    destination,
    entered_miles,
    engagement=None,
    purpose="",
    odometer_start=None,
    odometer_end=None,
) -> MileageTrip:
    """Capture a personal vehicle mileage trip.

    - entered_miles must be a nonnegative Decimal (exact quantity).
    - No rate or amount is stored (OPEN-MILE-001).
    - Odometer fields are optional and advisory.
    """
    try:
        miles = Decimal(str(entered_miles))
    except (InvalidOperation, ValueError, TypeError):
        raise MileageServiceError("Entered miles must be a valid number.")
    if miles < 0:
        raise MileageServiceError("Entered miles must be nonnegative.")
    if miles > Decimal("999999.99"):
        raise MileageServiceError("Entered miles exceed maximum.")
    if not start_location or not str(start_location).strip():
        raise MileageServiceError("Start location is required.")
    if not destination or not str(destination).strip():
        raise MileageServiceError("Destination is required.")

    trip = MileageTrip(
        client=client,
        engagement=engagement,
        trip_date=trip_date,
        start_location=str(start_location).strip(),
        destination=str(destination).strip(),
        purpose=(purpose or "").strip(),
        entered_miles=miles.quantize(Decimal("0.01")),
        odometer_start=odometer_start,
        odometer_end=odometer_end,
    )
    trip.full_clean()
    trip.save()
    return trip


def get_unbilled_trips(client) -> list[MileageTrip]:
    """Trips for a client not reserved by any invoice."""
    return list(
        MileageTrip.objects.filter(client=client, allocations=None)
        .select_related("client", "engagement")
        .prefetch_related("allocations", "engagement__mileage_rates")
        .order_by("-trip_date", "-created_at")
    )


def get_draft_trips(invoice) -> list[MileageTripAllocation]:
    """Trip allocations on this invoice."""
    return list(
        MileageTripAllocation.objects.filter(invoice=invoice)
        .select_related("trip", "trip__client")
        .order_by("trip__trip_date")
    )


# https://www.irs.gov/tax-professionals/standard-mileage-rates
# Closed intervals only. Never extrapolate into an unpublished period.
IRS_BUSINESS = (
    (date(2025, 1, 1), date(2025, 12, 31), "0.700"),
    (date(2026, 1, 1), date(2026, 6, 30), "0.725"),
    (date(2026, 7, 1), date(2026, 12, 31), "0.760"),
)


def quote(trip):
    if not trip.engagement_id or trip.engagement.client_id != trip.client_id:
        return {}
    policy = next((p for p in trip.engagement.mileage_rates.all()
                   if p.effective <= trip.trip_date), None)
    if not policy or policy.schedule == "off":
        return {}
    if policy.schedule == "irs":
        matches = [(start, end, rate) for start, end, rate in IRS_BUSINESS
                   if start <= trip.trip_date <= end]
        if len(matches) != 1:
            return {}
        start, end, rate = matches[0]
        source = f"IRS business {start} to {end}"
    elif policy.schedule == "custom" and policy.dollars_per_mile and policy.dollars_per_mile > 0:
        rate = str(policy.dollars_per_mile)
        source = f"Custom from {policy.effective}"
    else:
        return {}
    return {"rate": rate, "source": source, "policy_id": policy.pk,
            "date": trip.trip_date.isoformat()}


def summarize_mileage(trips):
    """Group by rate for display. Round once across every billed trip."""
    groups = {}
    exact = Decimal(0)
    for trip in trips:
        if not trip.get("rate"):
            continue
        miles = Decimal(trip["miles"])
        rate = trip["rate"]
        groups[rate] = groups.get(rate, Decimal(0)) + miles
        exact += miles * Decimal(rate)
    return {"mileage_groups": [{"rate": rate, "miles": str(miles)}
                                for rate, miles in sorted(groups.items())],
            "mileage_cents": int((exact * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))}


def allocate_trips_to_draft(invoice, trips, *, bill=None) -> list[MileageTripAllocation]:
    """Atomically reserve trips for a draft invoice.

    - Invoice must be in draft status.
    - Each trip must belong to the invoice's client.
    - Each trip must not already be reserved.
    """
    if invoice.status != INVOICE_STATUS_DRAFT:
        raise MileageServiceError(
            f"Cannot allocate: invoice is '{invoice.status}', not 'draft'."
        )
    if invoice.abandoned_at is not None:
        raise MileageServiceError(
            "This replacement was abandoned. Resume it before adding or changing lines."
        )
    if not trips:
        raise MileageServiceError("Select at least one trip.")

    for t in trips:
        if t.client_id != invoice.client_id:
            raise MileageServiceError(
                f"Cannot allocate: trip belongs to {t.client.name}, "
                f"not {invoice.client.name}."
            )
        if t.legacy_invoices.filter(reviewed_at__isnull=False).exclude(evidence_label="pdf_only").exists() or MileageTripAllocation.objects.filter(trip=t).exists():
            raise MileageServiceError(
                "Cannot allocate: a selected trip is already reserved."
            )

    created = []
    try:
        with transaction.atomic():
            for t in trips:
                pricing = {}
                if bill is not None:
                    t = MileageTrip.objects.select_for_update().get(pk=t.pk, client=invoice.client)
                    pricing = quote(t)
                    if not pricing or bill.get(t.pk) != pricing["rate"]:
                        raise MileageServiceError("Mileage rate unavailable or changed. Review the trips again.")
                alloc = MileageTripAllocation.objects.create(
                    pricing=pricing,
                    invoice=invoice,
                    trip=t,
                    entered_miles_snapshot=t.entered_miles,
                )
                created.append(alloc)
    except IntegrityError:
        raise MileageServiceError(
            "A selected trip is already reserved by another invoice."
        )
    return created


def release_trips(invoice) -> int:
    """Release a draft's trip reservations."""
    if invoice.status != INVOICE_STATUS_DRAFT:
        raise MileageServiceError(
            f"Cannot release: invoice is '{invoice.status}', not a draft."
        )
    deleted, _ = MileageTripAllocation.objects.filter(invoice=invoice).delete()
    return deleted
