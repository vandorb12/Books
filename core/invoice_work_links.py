"""Resolve invoice snapshot service lines to current work-week source links."""
from django.urls import reverse


def resolve_work_links(invoice, snapshot):
    """Return per-line dicts with snapshot hours/dates and a validated source URL.

    Uses invoice.allocations (including inactive/historical) to validate that
    the snapshot allocation_id belongs to this invoice and its week_id matches.
    Never guesses a week by date or uses hardcoded IDs.
    """
    allocations = {a.pk: a for a in invoice.allocations.all()}
    links = []
    for line in snapshot.get("service_lines", []):
        alloc_id = line.get("allocation_id")
        week_id = line.get("week_id")
        alloc = allocations.get(alloc_id)
        url = None
        if alloc is not None and alloc.work_week_id == week_id:
            url = reverse("workweek_detail", args=[week_id])
        links.append({
            "start": line.get("start", ""),
            "end": line.get("end", ""),
            "hours": line.get("hours", "Not recorded"),
            "week_id": week_id,
            "url": url,
        })
    return links


def resolve_revision_work_links(revision):
    """Return per-line dicts with before/after snapshot hours and a validated source URL.

    Matches before_snapshot and proposed_snapshot service_lines by allocation_id.
    Validates allocation_id against invoice.allocations (including inactive).
    """
    invoice = revision.invoice
    allocations = {a.pk: a for a in invoice.allocations.all()}
    before_lines = revision.before_snapshot.get("service_lines", [])
    after_lines = revision.proposed_snapshot.get("service_lines", [])
    after_by_alloc = {l.get("allocation_id"): l for l in after_lines}
    rows = []
    for before in before_lines:
        alloc_id = before.get("allocation_id")
        week_id = before.get("week_id")
        after = after_by_alloc.get(alloc_id)
        alloc = allocations.get(alloc_id)
        url = None
        if alloc is not None and alloc.work_week_id == week_id:
            url = reverse("workweek_detail", args=[week_id])
        rows.append({
            "start": before.get("start", ""),
            "end": before.get("end", ""),
            "before_hours": before.get("hours", "Not recorded"),
            "after_hours": after.get("hours", "Not recorded") if after else "Not recorded",
            "week_id": week_id,
            "url": url,
        })
    return rows
