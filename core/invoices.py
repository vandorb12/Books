"""Invoice draft domain service (M2-002).

Controlling documents: M2_002_TICKET.md, M0_INVOICE_CONTRACT.md (Draft,
Rates and weekly work, Terms and due dates), M0_TECHNICAL_PLAN.md (integer
cents, Decimal intermediates), DECISIONS.md (DEC-RATE-002, DEC-BILL-TERM-001,
DEC-TERM-002).

Provides:
- create_draft: create an unnumbered draft for one client
- add_allocation: atomically reserve a confirmed week against a draft
- compute_rate_segments: determine applicable rates and split hours
- abandon_draft: delete draft and release allocations
- check_rate_staleness: flag drafts whose rates have been superseded
- resolve_invoice_terms: payment-term and late-wording resolution

No issued number, PDF, purchase/mileage lines, Bill.com, payment/credit,
ledger posting, invoice correction, or tax treatment.
"""

import datetime
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import transaction

from .models import (
    EffectiveRate,
    Invoice,
    InvoiceRateSegment,
    InvoiceWorkAllocation,
    INVOICE_STATUS_DRAFT,
    WorkWeek,
    WORK_WEEK_CONFIRMED,
)
from .terms import MissingBusinessSettings, resolve_late_wording, resolve_payment_term


class InvoiceServiceError(ValidationError):
    """Domain-level error for invoice operations."""


def _compute_line_cents(allocated_hours: Decimal, hourly_cents: int) -> int:
    """Compute line cents from allocated hours and hourly cents.

    Rule: round(allocated_hours * hourly_cents, ROUND_HALF_UP).
    Since allocated_hours has at most 2 decimal places and hourly_cents is
    an integer, the product has at most 2 decimal places (e.g. 0.50 * 10001
    = 5000.50). Rounding to the nearest whole cent is required.
    """
    product = allocated_hours * Decimal(hourly_cents)
    return int(product.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _compute_allocation_cents(
    segments: list[tuple[Decimal, int]]
) -> tuple[int, list[int]]:
    """Compute the allocation total and per-segment stored cents.

    The weekly service line total is rounded once from the exact sum of
    products (M2-002 requirement 6). Individual segment display values are
    rounded individually; the last segment absorbs any residual so that
    sum(stored_segments) == allocation_total.

    Args:
        segments: list of (allocated_hours, hourly_cents) tuples.

    Returns:
        (allocation_total_cents, [segment_cents, ...])
    """
    # Compute exact products
    exact_products = [hours * Decimal(cents) for hours, cents in segments]
    # Allocation total: round the exact sum once
    exact_total = sum(exact_products, Decimal("0"))
    allocation_total = int(exact_total.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    # Individual segment display values
    seg_cents = [
        int(p.quantize(Decimal("1"), rounding=ROUND_HALF_UP)) for p in exact_products
    ]
    # Adjust last segment so sum matches allocation total
    residual = allocation_total - sum(seg_cents)
    if seg_cents:
        seg_cents[-1] += residual
    return allocation_total, seg_cents


def create_draft(client) -> Invoice:
    """Create an unnumbered draft invoice for one client."""
    return Invoice.objects.create(client=client, status=INVOICE_STATUS_DRAFT)


def _find_applicable_rates(engagement, service_start: datetime.date, service_end: datetime.date) -> list[EffectiveRate]:
    """Find current rates applicable to the service week.

    Returns the rate in force at the start of the week (latest current rate
    with effective_from <= service_start) plus any current rates whose
    effective_from falls strictly inside the week (service_start <
    effective_from <= service_end). Historical rates that were replaced
    before the week began are excluded.
    """
    # The rate in force at the start of the week: latest effective_from <= service_start
    in_force_rate = (
        EffectiveRate.objects.filter(
            engagement=engagement,
            is_current=True,
            effective_from__lte=service_start,
        )
        .order_by("-effective_from")
        .first()
    )
    # In-week boundaries: effective_from strictly after service_start, up to service_end
    boundary_rates = list(
        EffectiveRate.objects.filter(
            engagement=engagement,
            is_current=True,
            effective_from__gt=service_start,
            effective_from__lte=service_end,
        )
        .order_by("effective_from")
    )
    rates = []
    if in_force_rate:
        rates.append(in_force_rate)
    rates.extend(boundary_rates)
    return rates


@dataclass(frozen=True)
class RateOption:
    rate: EffectiveRate
    day_kind: str
    hourly_cents: int
    dates: tuple[datetime.date, ...]

    @property
    def key(self):
        return segment_key(self.rate.pk, self.day_kind)


def segment_key(rate, day_kind=None):
    """Identify one price category of one rate version: "74" or "74_weekend".

    Accepts a rate id, an EffectiveRate, a snapshot segment, or an already-built
    key. One version can supply both prices (DEC-WORK-RATE-005), so the day
    category is part of the identity and two splits can share a rate id.
    """
    if isinstance(rate, dict):
        rate, day_kind = rate["rate_id"], rate.get("day_kind")
    elif hasattr(rate, "pk"):
        rate, day_kind = rate.pk, day_kind
    return f"{rate}_weekend" if day_kind == "weekend" else str(rate)


def rate_options_for_week(week):
    """Group actual service dates by version and negotiated price category."""
    start, end = week.service_start_date, week.service_end_date
    rates = _find_applicable_rates(week.engagement, start, end)
    if not rates or rates[0].effective_from > start:
        raise InvoiceServiceError(f"Needs rate: no applicable rate for the start of the week ({start}).")
    groups = {}
    for offset in range((end - start).days + 1):
        day = start + datetime.timedelta(days=offset)
        rate = next(r for r in reversed(rates) if r.effective_from <= day)
        weekend = day.weekday() >= 5 and rate.weekend_hourly_cents is not None
        groups.setdefault((rate, "weekend" if weekend else "regular"), []).append(day)
    return [RateOption(rate, kind, rate.hourly_cents_on(days[0]), tuple(days))
            for (rate, kind), days in groups.items()]


def _price_snapshot(options):
    return [dict(rate_id=o.rate.pk, day_kind=o.day_kind, hourly_cents=o.hourly_cents,
                 dates=[d.isoformat() for d in o.dates]) for o in options]


def weekend_evidence(week, options):
    """Hours this week actually records on the days each weekend price applies to.

    DEC-WORK-RATE-004 and DEC-WORK-RATE-007: a Saturday or Sunday price applies to
    hours recorded on a Saturday or Sunday. Only undated hours the owner explicitly
    reviewed at that same version's weekend price count as well. A weekly total
    never invents weekend work.
    """
    from .workweeks import week_activity

    activity = week_activity(week)
    evidence = {o.key: sum((activity.daily.get(d, Decimal(0)) for d in o.dates), Decimal(0))
                for o in options if o.day_kind == "weekend"}
    for change in week.adjustments.filter(service_date=None, reviewed_weekend=True):
        key = segment_key(change.reviewed_rate_id, "weekend")
        if key in evidence:
            evidence[key] += change.hours
    return evidence


def _check_weekend_evidence(week, options, by_key):
    """Refuse weekend-priced hours the recorded service days do not support."""
    priced_options = [o for o in options if o.day_kind == "weekend"]
    priced = sum((by_key.get(o.key, Decimal(0)) for o in priced_options), Decimal(0))
    if priced <= 0:
        # Nothing is priced at a weekend rate, so no dated evidence is required.
        # This also keeps the derived activity read out of an ordinary single-rate
        # week, including an older week whose span predates Monday identity.
        return
    evidence = weekend_evidence(week, priced_options)
    known = sum(evidence.values(), Decimal(0))
    if priced > known:
        raise InvoiceServiceError(
            f"Weekend-priced hours cannot exceed the hours recorded on Saturday and Sunday "
            f"({known} recorded, {priced} priced). Record the Saturday or Sunday hours first, "
            "or split the week at the regular rate.")
    for option in priced_options:
        if by_key.get(option.key, Decimal(0)) > evidence[option.key]:
            raise InvoiceServiceError(
                "Each weekend price applies only to the hours recorded on its own Saturday or Sunday.")


def recorded_weekend_hours(week):
    """Hours this week actually records on a Saturday or Sunday."""
    from .workweeks import week_activity

    activity = week_activity(week)
    known = sum((hours for day, hours in activity.daily.items() if day.weekday() >= 5), Decimal(0))
    return known + sum((change.hours for change in
                        week.adjustments.filter(service_date=None, reviewed_weekend=True)), Decimal(0))


def check_weekend_evidence(week, segments, service_date=None, hours_delta=Decimal(0)):
    """Refuse weekend-priced hours the recorded service days do not support.

    DEC-WORK-RATE-007. A dated weekend change carries its own evidence: the day it
    names. An undated change may only reach hours the week already records on a
    Saturday or Sunday. This is the same rule the allocation screen enforces, read
    from a snapshot whose prices are frozen historical versions rather than the
    week's current options.
    """
    priced = sum((Decimal(segment["hours"]) for segment in segments
                  if segment.get("day_kind") == "weekend"), Decimal(0))
    if priced <= 0:
        return
    known = recorded_weekend_hours(week)
    if service_date is not None and service_date.weekday() >= 5:
        known += Decimal(hours_delta)
    if priced > known:
        raise InvoiceServiceError(
            f"Weekend-priced hours cannot exceed the hours recorded on Saturday and Sunday "
            f"({known} recorded, {priced} priced). Name the Saturday or Sunday the work happened "
            "on, or price the change at the regular rate.")


def _reviewed_segments(week, options, split):
    total = week.effective_hours
    if split is None:
        if len(options) != 1:
            raise InvoiceServiceError("Rate boundary inside this week: enter the hours at each rate.")
        split = {options[0].key: total}
    keys = {o.key for o in options}
    by_key = {}
    for supplied, hours in split.items():
        if isinstance(supplied, EffectiveRate):
            matches = [o for o in options if o.rate == supplied]
            if len(matches) != 1:
                raise InvoiceServiceError("Rate is not applicable or needs separate weekend hours.")
            key = matches[0].key
        else:
            key = supplied
        if key not in keys or key in by_key:
            raise InvoiceServiceError("Duplicate rate or rate not applicable to this week.")
        if not isinstance(hours, Decimal) or not hours.is_finite():
            raise InvoiceServiceError("Hours must be a finite number.")
        if hours < 0 or hours > Decimal("9999.99"):
            raise InvoiceServiceError("Hours must be non-negative and at most 9999.99.")
        if hours != hours.quantize(Decimal("0.01")):
            raise InvoiceServiceError("Hours must have at most 2 decimal places.")
        by_key[key] = hours
    if sum(by_key.values(), Decimal(0)) != total:
        raise InvoiceServiceError(f"Hours split must total {total}.")
    _check_weekend_evidence(week, options, by_key)
    active = [(o, by_key[o.key]) for o in options if by_key.get(o.key)]
    _, cents = _compute_allocation_cents([(h, o.hourly_cents) for o, h in active])
    return [(o, h, amount) for (o, h), amount in zip(active, cents)]


def _store_segments(allocation, rows):
    for option, hours, cents in rows:
        InvoiceRateSegment.objects.create(
            allocation=allocation, rate=option.rate, day_kind=option.day_kind,
            hourly_cents=option.hourly_cents, allocated_hours=hours, line_cents=cents)


def get_selectable_weeks(client) -> list[WorkWeek]:
    """Return confirmed positive-hour weeks for this client's engagements
    that are not already allocated to any invoice."""
    weeks = (
        WorkWeek.objects.filter(
            engagement__client=client,
            status=WORK_WEEK_CONFIRMED,
        )
        .select_related("engagement", "engagement__client")
        .order_by("-service_start_date")
    )
    # Filter to positive hours and unallocated
    selectable = []
    for ww in weeks:
        if ww.effective_hours > 0 and not ww.allocations.exists() and not ww.legacy_coverage.filter(is_reviewed=True).exists():
            selectable.append(ww)
    return selectable


def get_reserved_weeks(client) -> list[WorkWeek]:
    """Return weeks reserved by active drafts for this client."""
    weeks = (
        WorkWeek.objects.filter(
            engagement__client=client,
            allocations__invoice__status=INVOICE_STATUS_DRAFT,
        )
        .select_related("engagement")
        .distinct()
    )
    return list(weeks)


@transaction.atomic
def add_allocation(
    invoice: Invoice,
    work_week: WorkWeek,
    owner_hours_split: dict[EffectiveRate | str, Decimal] | None = None,
) -> InvoiceWorkAllocation:
    """Atomically reserve a confirmed week against a draft invoice.

    - Invoice must be in draft status.
    - Work week must be confirmed with positive hours.
    - Work week must not already be allocated to any invoice.
    - Work week's engagement must belong to the invoice's client.

    If owner_hours_split is provided (for midweek rate boundaries), it maps
    each applicable rate to the allocated hours. The sum must equal the
    week's effective hours.

    If owner_hours_split is None and there's a single applicable rate,
    all hours are allocated to that rate.

    If a rate boundary is inside the week and no split is provided,
    raises InvoiceServiceError prompting the owner to enter the split.
    """
    if invoice.status != INVOICE_STATUS_DRAFT:
        raise InvoiceServiceError(
            f"Cannot add allocation: invoice is '{invoice.status}', not 'draft'."
        )
    if invoice.abandoned_at is not None:
        raise InvoiceServiceError(
            "This replacement was abandoned. Resume it before adding or changing lines."
        )
    if work_week.legacy_coverage.filter(is_reviewed=True).exists():
        raise InvoiceServiceError("This week is covered by a reviewed legacy invoice and cannot be billed again.")
    if work_week.status != WORK_WEEK_CONFIRMED:
        raise InvoiceServiceError(
            f"Cannot allocate: week is '{work_week.status}', not 'confirmed'."
        )
    if work_week.effective_hours <= 0:
        raise InvoiceServiceError(
            "Cannot allocate: week has zero or negative effective hours."
        )
    if work_week.engagement.client_id != invoice.client_id:
        raise InvoiceServiceError(
            "Cannot allocate: week belongs to a different client."
        )

    # Check if already allocated (atomic via unique constraint, but check first
    # for a clearer error message)
    if work_week.allocations.exists():
        raise InvoiceServiceError(
            "Cannot allocate: week is already reserved by another invoice."
        )

    engagement = work_week.engagement
    options = rate_options_for_week(work_week)
    rows = _reviewed_segments(work_week, options, owner_hours_split)

    # Create the allocation
    description = engagement.description
    allocation = InvoiceWorkAllocation.objects.create(
        invoice=invoice,
        work_week=work_week,
        description_snapshot=description,
        reviewed_prices=_price_snapshot(options),
    )

    _store_segments(allocation, rows)
    return allocation


@transaction.atomic
def abandon_draft(invoice: Invoice) -> None:
    """Abandon a draft invoice, releasing all its week allocations.

    Only works on draft invoices. Deletes the invoice (cascading to
    allocations and segments), which releases the weeks for re-selection.
    """
    if invoice.status != INVOICE_STATUS_DRAFT or invoice.abandoned_at:
        raise InvoiceServiceError(
            f"Cannot abandon: invoice is '{invoice.status}', not 'draft'."
        )
    if invoice.replacement_for_id:
        from django.utils import timezone
        invoice.abandoned_at = timezone.now()
        invoice.save(update_fields=["abandoned_at", "updated_at"])
        return
    # Only never-issued ordinary drafts release their reservations.
    invoice.delete()


def check_rate_staleness(invoice: Invoice) -> list[dict]:
    """Find superseded prices and new effective dates introduced after review.

    Returns a list of dicts with segment info for stale rates.
    Empty list means all current rates are still valid.
    """
    stale = []
    for allocation in invoice.allocations.select_related("work_week__engagement"):
        week = allocation.work_week
        try:
            current = _price_snapshot(rate_options_for_week(week))
        except InvoiceServiceError:
            current = []
        segments = list(allocation.segments.filter(is_current=True).select_related("rate"))
        if allocation.reviewed_prices:
            changed = allocation.reviewed_prices != current
        else:
            # Historical drafts have only the actual billed segments.
            changed = {(x["rate_id"], x["day_kind"], x["hourly_cents"]) for x in current} != {
                (s.rate_id, s.day_kind, s.hourly_cents) for s in segments}
        for seg in segments:
            if changed or not seg.rate.is_current:
                stale.append({
                    "segment": seg,
                    "allocation": allocation,
                    "old_rate_cents": seg.hourly_cents,
                    "work_week": allocation.work_week,
                })
    return stale


@transaction.atomic
def recompute_draft_rates(invoice: Invoice) -> dict:
    """Recompute a draft's rate segments using current rates (F1 fix).

    For each allocation, finds the current applicable rates and recreates
    the segments. Old segments are marked is_current=False (preserved for
    history). The rate_review_acknowledged_at is reset so the owner must
    re-review.

    Returns a dict with before/after totals for the review preview.
    """
    if invoice.status != INVOICE_STATUS_DRAFT or invoice.abandoned_at:
        raise InvoiceServiceError(
            f"Cannot recompute rates: invoice is '{invoice.status}', not 'draft'."
        )

    before_total = invoice.service_cents
    after_total = 0

    for allocation in invoice.allocations.select_related("work_week"):
        ww = allocation.work_week
        options = rate_options_for_week(ww)
        old = list(allocation.segments.filter(is_current=True).select_related("rate"))
        prior = {(seg.rate.effective_from, seg.day_kind): seg.allocated_hours for seg in old}
        if len(options) == len(old) == 1 and options[0].day_kind == old[0].day_kind:
            split = None
        elif set(prior) == {(o.rate.effective_from, o.day_kind) for o in options}:
            split = {o.key: prior[o.rate.effective_from, o.day_kind] for o in options}
        else:
            raise InvoiceServiceError(
                "Rate boundaries changed. Remove this draft week and add it again with your exact hours at each rate.")
        rows = _reviewed_segments(ww, options, split)
        allocation.segments.filter(is_current=True).update(is_current=False)
        allocation.reviewed_prices = _price_snapshot(options)
        allocation.save(update_fields=["reviewed_prices", "updated_at"])
        _store_segments(allocation, rows)
        after_total += sum(amount for _, _, amount in rows)

    # Reset the review acknowledgment (a new correction invalidates the previous review)
    invoice.rate_review_acknowledged_at = None
    invoice.save(update_fields=["rate_review_acknowledged_at", "updated_at"])

    return {
        "before_total_cents": before_total,
        "after_total_cents": after_total,
        "delta_cents": after_total - before_total,
    }


def suggest_payment_deadline(term: str, issue_date):
    """Owner-approved calendar-day suggestion; custom agreements need input."""
    import calendar
    import datetime
    days = {"net_7": 7, "net_15": 15, "net_30": 30, "net_45": 45,
            "net_60": 60, "net_90": 90}
    if term in days:
        return issue_date + datetime.timedelta(days=days[term])
    if term == "due_on_receipt":
        return issue_date
    if term == "eom":
        return issue_date.replace(day=calendar.monthrange(issue_date.year, issue_date.month)[1])
    return None


def resolve_invoice_terms(invoice: Invoice) -> dict:
    """Resolve payment-term and late-wording for an invoice.

    Precedence (M0_INVOICE_CONTRACT.md, D5):
    invoice override -> engagement -> client -> business.

    An explicit Omit late wording on the invoice suppresses inherited text.
    """
    from .models import Business

    if invoice.document_snapshot:
        return {"payment_term": invoice.document_snapshot["payment_term"],
                "late_wording": invoice.document_snapshot["late_wording"],
                "late_wording_source": "saved invoice version",
                "source": "preserved_invoice_version"}

    business = Business.objects.first()
    client = invoice.client

    # Use the first allocation's engagement for term resolution
    first_alloc = invoice.allocations.select_related("work_week__engagement").first()
    engagement = first_alloc.work_week.engagement if first_alloc else None

    # D5: invoice-level override takes highest precedence
    if invoice.payment_term_override:
        term = invoice.payment_term_override
        source = "invoice_override"
    else:
        try:
            term = resolve_payment_term(business, client=client, engagement=engagement)
            source = _term_source(business, client, engagement)
        except MissingBusinessSettings:
            # No business settings record exists; this is a configuration error,
            # not a silent fallback. Surface it clearly.
            raise InvoiceServiceError(
                "Cannot resolve payment term: no business settings record exists. "
                "Create business settings with a default payment term."
            )

    # Invoice wording is an explicit three-way choice: omit, custom, inherit.
    if invoice.omit_late_wording:
        late_wording = ""
        late_wording_source = "omitted on this invoice"
    elif invoice.late_wording_override:
        late_wording = invoice.late_wording_override
        late_wording_source = "this invoice"
    else:
        late_wording = resolve_late_wording(business, client=client, engagement=engagement)
        late_wording_source = next(
            (name for name, record in (("engagement", engagement), ("client", client), ("business", business))
             if record is not None and record.late_payment_wording),
            "no saved wording",
        )

    return {
        "payment_term": term,
        "late_wording": late_wording,
        "late_wording_source": late_wording_source,
        "source": source,
    }


def _term_source(business, client, engagement) -> str:
    """Describe which level supplied the payment term."""
    if engagement is not None and engagement.default_payment_term:
        return "engagement"
    if client is not None and client.default_payment_term:
        return "client"
    if business is not None and business.default_payment_term:
        return "business"
    return "default"


def _suggested_hours(week, options):
    """Suggest only from known days and still-valid explicit price choices."""
    from .workweeks import week_activity
    activity = week_activity(week)
    if not activity.daily:
        return None
    split = {o.key: sum((activity.daily.get(d, Decimal(0)) for d in o.dates), Decimal(0))
             for o in options}
    for change in week.adjustments.filter(service_date=None):
        if not change.reviewed_rate_id:
            return None
        key = str(change.reviewed_rate_id) + ("_weekend" if change.reviewed_weekend else "")
        if key not in split:
            return None
        split[key] += change.hours
    if min(split.values()) < 0 or sum(split.values()) != week.effective_hours:
        return None
    return split


def preview_allocation(
    work_week: WorkWeek,
    owner_hours_split: dict[EffectiveRate | str, Decimal] | None = None,
) -> dict:
    """Preview the rate allocation for a week without creating records.

    Returns a dict with applicable rates, suggested split, and computed totals.
    """
    try:
        options = rate_options_for_week(work_week)
    except InvoiceServiceError as error:
        return {"error": error.messages[0], "rates": [], "segments": [],
                "total_cents": 0, "total_hours": Decimal(0)}
    if len(options) > 1 and owner_hours_split is None:
        owner_hours_split = _suggested_hours(work_week, options)
    pending = len(options) > 1 and owner_hours_split is None
    rows = [] if pending else _reviewed_segments(work_week, options, owner_hours_split)
    amounts = {o.key: (h, cents) for o, h, cents in rows}
    segments = []
    for option in options:
        hours, cents = amounts.get(option.key, (None if pending else Decimal(0), 0))
        segments.append(dict(rate=option.rate, key=option.key, day_kind=option.day_kind,
                             hourly_cents=option.hourly_cents, allocated_hours=hours, line_cents=cents))
    return dict(rates=list(dict.fromkeys(o.rate for o in options)), has_boundary=len(options) > 1,
                segments=segments, total_cents=sum(c for _, _, c in rows), pending=pending,
                total_hours=sum((h for _, h, _ in rows), Decimal(0)), effective_hours=work_week.effective_hours)
