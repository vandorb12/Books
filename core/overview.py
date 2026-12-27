"""Read-only owner actions. Money and lifecycle remain in the source services."""
import hashlib
import logging
from functools import cache
from itertools import groupby

from django.db import transaction
from django.db.models import Prefetch
from django.urls import reverse

from .models import (FundedCorrectionProposal, FUNDED_CORRECTION_OPEN, Engagement, Invoice, InvoiceWorkAllocation,
                     INVOICE_STATUS_DRAFT)
from .review_actions import review_actions
from .receivables import build_receivables, unallocated_weeks
from .workweeks import PACIFIC, pending_sources


def action(kind, source, state, title, detail, route, *args, **extra):
    version = hashlib.sha256(str(state).encode()).hexdigest()
    return dict(key=f"{kind}:{source}", kind=kind, version=version, title=title,
                detail=detail, url=reverse(route, args=args), **extra)


def week_label(week):
    return (f"{week.engagement.description} · {week.service_start_date} to "
            f"{week.service_end_date} · {week.effective_hours} h")


def billing_actions(book, excluded=()):
    for row in sorted(book["awaiting_submission"],
                      key=lambda r: (str(r["invoice"].issue_date or "z"), r["invoice"].pk)):
        inv = row["invoice"]
        if inv.pk in excluded:
            continue
        yield action("submit", inv.pk, inv.updated_at, "Review for submission",
                     f"{inv.client.name} · {inv.number} · finalized {inv.issue_date}",
                     "invoice_detail", inv.pk)

    allocations = (InvoiceWorkAllocation.objects.filter(is_active=True)
                   .select_related("work_week__engagement").order_by("work_week__service_start_date")
                   .prefetch_related(Prefetch("work_week__adjustments", to_attr="queue_adjustments"),
                                     "segments__rate"))
    drafts = (Invoice.objects.filter(status=INVOICE_STATUS_DRAFT).select_related("client")
              .prefetch_related(Prefetch("allocations", queryset=allocations, to_attr="reserved"),
                                "purchase_allocations", "mileage_allocations"))
    for inv in drafts.exclude(pk__in=excluded).order_by("created_at", "pk"):
        weeks = [a.work_week for a in inv.reserved]
        purchases = [a.pk for a in inv.purchase_allocations.all() if a.is_active]
        trips = [a.pk for a in inv.mileage_allocations.all() if a.is_active]
        if not (weeks or purchases or trips or inv.replacement_for_id or inv.document_snapshot):
            continue
        stale = any(s.is_current and not s.rate.is_current
                    for a in inv.reserved for s in a.segments.all())
        label, route = "Continue draft", "invoice_draft_detail"
        if inv.abandoned_at:
            label, route = "Review paused replacement", "invoice_detail"
        elif inv.document_snapshot:
            label, route = "Continue correction", "invoice_revision_edit"
        elif inv.replacement_for_id:
            label = "Continue replacement"
        detail = f"{inv.client.name} · draft #{inv.pk}"
        if weeks:
            detail += f" · {sum(w.effective_hours for w in weeks)} h reserved"
        if purchases or trips:
            detail += f" · {len(purchases)} purchases · {len(trips)} trips"
        if stale:
            detail += " · Review rate changes"
        yield action("draft", inv.pk, (inv.updated_at, [w.pk for w in weeks], purchases, trips, stale),
                     label, detail, route, inv.pk, lines=[week_label(w) for w in weeks])

    free = (unallocated_weeks().select_related("engagement__client")
            .order_by("engagement__client_id", "service_start_date", "pk"))
    groups = []
    for client_id, rows in groupby(free, lambda w: w.engagement.client_id):
        weeks = [w for w in rows if w.effective_hours > 0]
        if weeks:
            groups.append((weeks[0].service_start_date, client_id, weeks))
    for _, client_id, weeks in sorted(groups):
        name = weeks[0].engagement.client.name
        yield action("bill", client_id, [(w.pk, w.confirmed_at, w.effective_hours) for w in weeks],
                     "Bill confirmed work", f"{name} · {sum(w.effective_hours for w in weeks)} h available",
                     "workweek_unbilled_list", lines=[week_label(w) for w in weeks])


def work_actions(now):
    for eng, monday, row in sorted(pending_sources(now), key=lambda w: (w[1], w[0].pk)):
        yield action("confirm", f"{eng.pk}:{monday}", (row.last_event, row.last_change) if row else (None, None),
                     "Confirm hours", f"{eng.client.name} · {eng.description} · week of {monday}",
                     "workweek_detail" if row else "workweek_pending_list",
                     *([row.pk] if row else []), monday=monday)
    for eng in Engagement.objects.filter(is_active=True, first_expected_week_start=None).select_related("client"):
        yield action("setup", eng.pk, eng.updated_at, "Choose first week",
                     f"{eng.client.name} · {eng.description}", "engagement_set_first_week", eng.pk)


def collection_actions(book, excluded):

    rows = [(row, False) for row in book["open_submitted"]]
    rows.extend((row, True) for row in book["legacy_open"])
    for row, legacy in sorted(rows, key=lambda pair: (not pair[0]["is_overdue"],
                                                      str(pair[0]["due_date"] or "z"))):
        inv = row["legacy" if legacy else "invoice"]
        balance = row["remaining_cents" if legacy else "balance_cents"]
        if not balance or (not legacy and inv.pk in excluded):
            continue
        due = f"due {inv.due_date}" if inv.due_date else "no due date recorded"
        title = "Overdue" if row["is_overdue"] else "Open balance"
        yield action("legacy" if legacy else "collect", inv.pk,
                     (balance, inv.updated_at, row["is_overdue"]),
                     f"{title} · ${balance // 100:,}.{balance % 100:02d}",
                     f"{inv.client.name} · {inv.number or (inv.original_id if legacy else inv.pk)} · {due}",
                     "legacy_detail" if legacy else "invoice_detail", inv.pk,
                     highlight=row["is_overdue"], balance_cents=balance)
    for row in book["legacy_reconstruction"]:
        inv = row["legacy"]
        if not inv.externally_settled:
            yield action("history", inv.pk, inv.updated_at, "Check legacy history",
                         f"{inv.client.name} · {row['status_label']}", "legacy_detail", inv.pk)


def correction_actions(book, proposals, excluded):
    for proposal in proposals:
        yield action("funded", proposal.pk, proposal.updated_at, "Review funded correction",
                     proposal.original.number, "funded_correction_detail", proposal.pk)
    for row in book["historical"]:
        inv = row["invoice"]
        if (inv.retracted_at and not inv.superseded_by_id and inv.pk not in excluded
                and inv.status != "void" and not inv.replacements.exists()):
            yield action("retracted", inv.pk, inv.updated_at, "Review retraction",
                         inv.number, "invoice_detail", inv.pk)


def overview_groups(now, *, unavailable=None):
    """Isolate failed sections for display. A scheduled scan must fail as a unit."""
    @cache
    def current():
        book = build_receivables(now.astimezone(PACIFIC).date())
        proposals = list(FundedCorrectionProposal.objects.filter(
            status=FUNDED_CORRECTION_OPEN).select_related("original"))
        excluded = {pk for p in proposals for pk in (p.original_id, p.replacement_id) if pk}
        return book, proposals, excluded

    def billing():
        book, proposals, excluded = current()
        yield from billing_actions(book, excluded)
        yield from correction_actions(book, proposals, excluded)

    def collections():
        book, _, excluded = current()
        yield from collection_actions(book, excluded)

    groups = []
    for heading, read in (("Billing", billing), ("Hours", lambda: work_actions(now)),
                          ("Collections", collections), ("Bookkeeping", lambda: review_actions(now, action))):
        try:
            with transaction.atomic():
                rows = list(read())
        except Exception as exc:
            if unavailable is None:
                raise
            logging.getLogger(__name__).error("Overview %s unavailable (%s)", heading, type(exc).__name__)
            unavailable.append(heading)
            rows = []
        groups.append((heading, rows))
    current.cache_clear()
    return groups
