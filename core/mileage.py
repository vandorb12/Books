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

Boundary: NO rate, NO amount, NO tax. Rate-dependent billing is
OPEN-MILE-001 (owner must supply charging policy and rate source).
A missing rate is an explicit blocked subfeature, not zero dollars.
"""

from decimal import Decimal, InvalidOperation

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
        .order_by("-trip_date", "-created_at")
    )


def get_draft_trips(invoice) -> list[MileageTripAllocation]:
    """Trip allocations on this invoice."""
    return list(
        MileageTripAllocation.objects.filter(invoice=invoice)
        .select_related("trip", "trip__client")
        .order_by("trip__trip_date")
    )


def allocate_trips_to_draft(invoice, trips) -> list[MileageTripAllocation]:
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
                alloc = MileageTripAllocation.objects.create(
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
