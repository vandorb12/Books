"""Overview links to existing review workflows, with no posting authority."""
from datetime import time, timedelta
from itertools import groupby

from . import month_review as mr
from .expenses import get_needs_review_captures
from .models import (Business, Client, MileageTrip, ReimbursablePurchase, ClientPayment, CLIENT_PAYMENT_PENDING,
                     CLIENT_PAYMENT_RECEIVED, MonthReview, PostingRecord,
                     StatementImportRow, StatementMovement)
from .workweeks import PACIFIC, pacific_instant


REASON_TEXT = {
    "correction_impact": "A correction changed this month",
    "reconciliation_flip": "Recheck a statement",
    "reconciliation_stale_lineage": "Check the starting balance again",
    "newly_recorded_activity": "New activity was recorded",
    "backfilled_source": "Earlier activity was added",
    "newly_imported_register_row": "New transactions need review",
    "unregistered_statement_rows": "Review imported rows",
    "unresolved_register_rows": "Resolve register entries",
    "unreviewed_expense_captures": "Review expenses",
    "legacy_outside_statement_coverage": "Check earlier invoice history",
    "stale_review_coverage": "Review a statement again",
    "unknown_lineage": "Check the starting balance",
    "before_verified_checkpoint": "Check earlier statement history",
    "after_checkpoint": "Review statements since the starting balance",
    "before_first_reviewed_coverage": "Earlier statements need review",
    "between_reviewed_coverage": "Fill a gap between reviewed statements",
    "after_reviewed_coverage": "Review the next statement",
    "no_reviewed_coverage": "Check missing statement history",
}


def next_month(day):
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1)


def month_actions(now, action):
    business = Business.objects.first()
    today = now.astimezone(PACIFIC).date()
    signed = set(MonthReview.objects.order_by().values_list("month_start", flat=True).distinct())
    pending = set()
    if business:
        month = business.review_from
        while month < today.replace(day=1):
            if pacific_instant(next_month(month), time(9)) <= now:
                pending.add(month)
            month = next_month(month)
    # Check every signed month. A correction may predate the selected start.
    # Avoid loading a full close packet per historic unsigned month.
    # Keep the latest and oldest live and link every intervening review.
    unsigned = pending - signed
    full = {min(unsigned), max(unsigned)} if unsigned else set()
    for month in sorted(signed | pending):
        if month not in signed and month not in full:
            yield action("month", month, "unreviewed", f"Review month · {month:%B %Y}",
                         "Open this month to check readiness and coverage.",
                         "month_review_page", month.isoformat(), cycle=month,
                         due=pacific_instant(next_month(month), time(9)))
            continue
        if month in signed and mr.month_review_status(month)["status"] == mr.REVIEW_CURRENT:
            continue
        view = mr.month_review_view(month)
        review = view["review"]
        if review["status"] == mr.REVIEW_CURRENT:
            continue
        recheck = review["status"] == mr.REVIEW_NEEDS_RECHECK
        reasons = review["needs_recheck_reasons"]
        state = (review["status"], reasons, view["blockers"], view["coverage_status"],
                 (review["latest_signoff"] or {}).get("revision"))
        label = "Needs Recheck" if recheck else "Review month"
        readiness = "Ready to review" if view["ready"] else f"Blocked ({len(view['blockers'])})"
        detail = f"{readiness} · {view['coverage_status'].title()} coverage"
        if reasons or view["blockers"]:
            first = (reasons or view["blockers"])[0]
            detail += " · " + REASON_TEXT.get(first["kind"], "Check month details")
        yield action("month", month, state, f"{label} · {month:%B %Y}", detail,
                     "month_review_page", month.isoformat(), cycle=month,
                     due=pacific_instant(next_month(month), time(9)) if not recheck
                     else pacific_instant(today, time()))


def review_actions(now, action):
    captures = get_needs_review_captures()
    if captures:
        yield action("expenses", "queue", [c.pk for c in captures],
                     "Review expenses", f"{len(captures)} in Needs Review",
                     "expense_capture_list", count=len(captures))

    notices = list(ClientPayment.objects.filter(status=CLIENT_PAYMENT_PENDING)
                   .order_by("pk").values_list("pk", flat=True))
    if notices:
        yield action("notices", "queue", notices, "Check payment notices",
                     "Confirm whether funds arrived.", "payment_list")
    posted = set(PostingRecord.objects.filter(event_key__startswith="evt-receipt-")
                 .values_list("event_key", flat=True))
    received = ClientPayment.objects.filter(status=CLIENT_PAYMENT_RECEIVED,
                                            component_review__isnull=True)
    ids = sorted(pk for pk in received.values_list("pk", flat=True)
                 if f"evt-receipt-{pk}" not in posted)
    if ids:
        yield action("receipts", "queue", ids, "Review receipts",
                     "Check the ledger review status before posting.", "receipt_review_queue")

    staged = (StatementImportRow.objects.filter(movement__isnull=True, movement_source__isnull=True)
              .order_by("pk").values_list("pk", flat=True))
    rows = list(staged)
    if rows:
        yield action("imports", "queue", rows, "Check statement imports",
                     "Review registration and possible duplicates.", "statement_import_list")
    movements = (StatementMovement.objects.filter(resolution__isnull=True)
                 .order_by("account_id", "pk").values_list("account_id", "pk"))
    for account, group in groupby(movements, lambda pair: pair[0]):
        yield action("register", account, [pk for _, pk in group], "Review register",
                     "Resolve outstanding movements before month review.", "account_register", account)
    yield from month_actions(now, action)
    yield from billing_support(action)


def billing_support(action):
    from .purchases import partition_unbilled_purchases
    from .mileage import get_unbilled_trips

    ids = set(ReimbursablePurchase.objects.filter(allocations=None).values_list("client_id", flat=True))
    ids.update(MileageTrip.objects.filter(allocations=None).values_list("client_id", flat=True))
    for client in Client.objects.filter(pk__in=ids).order_by("name"):
        available, blocked = partition_unbilled_purchases(client)
        trips = get_unbilled_trips(client)
        for kind, title, route, records in (
            ("purchases", "Unbilled purchases", "purchase_list", available),
            ("blocked", "Check purchase eligibility", "purchase_list",
             [r["purchase"] for r in blocked]),
            ("trips", "Unbilled mileage", "mileage_trip_list", trips),
        ):
            if records:
                yield action(kind, client.pk, [r.pk for r in records], title,
                             f"{client.name} · {len(records)} to check", route)
