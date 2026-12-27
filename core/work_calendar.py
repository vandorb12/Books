"""M10-005 · read-only Work calendar (month / week / day).

Controlling documents: M10_005_TICKET.md; M10_ROADMAP.md sections Controls,
Calendar reads and Billing and summary; DEC-WORK-REVIEW-002 through
DEC-WORK-RATE-007, DEC-WORK-WEEKEND-001, DEC-WORK-CORRECTION-006 and
DEC-WORK-PRINT-003 (DECISIONS.md); the approved docs/m9/preview.html
month-grid layout; PERMISSIONS.md (single owner, sign-in required).

Boundary — this page reads only:
* Browsing a month, week or day never materializes weeks, changes a status,
  or writes books. Hours come from ``core.workweeks.week_activity`` and
  ``billing_month``; payment state comes from ``core.receivables``.
* Only confirmed hours count in worked and month-assignment totals. Proposed
  (needs_confirmation) hours are totaled separately and labeled proposed.
  Weekly totals with no dated facts stay "no daily evidence" — never spread
  into days. Attribution is named "assigned to this month" (the Wednesday
  billing month), never "billed".
* Scheduled (pending confirmation), expected-but-missing, skipped and
  not-yet-due weeks are labeled differently.
* Draft holds and reviewed legacy coverage are named distinctly from an
  issued invoice. Payment labels describe the linked invoice as a whole —
  no payment is attributed to any individual day.
* Invalid dates, views or filters return the page with a plain-language
  notice and a safe fallback; nothing 500s or redirects to an arbitrary URL.

M10-008 adds the month summary on top of this read model (M10_008_TICKET.md;
M10_ROADMAP §Billing and summary; M10_TICKETS 008; DEC-WORK-CORRECTION-006):
* The Month view offers two named totals — hours worked on this month's
  service dates, and billing-cycle attribution (each whole week counted once
  in the month containing its Wednesday) — selectable with
  `mode=worked|billing`. The active month, client and engagement are
  preserved when switching; the choice rides the same small validated cookie
  as the view.
* Cross-month differences are explained in one plain sentence with numbers.
  Proposals, expected-but-missing weeks and undated totals stay separate.
* Each invoice linked to this month's work is listed once, even across
  several weeks, using the existing receivables projections
  (core.receivables.invoice_projection — the same payment and credit math as
  Receivables). Balances stay at invoice level; no payment is attributed to
  any individual day. Status text and next actions route to the existing
  review, correction, draft and invoice pages.
"""

import calendar
import datetime
from dataclasses import dataclass, field
from decimal import Decimal
from urllib.parse import parse_qs, urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Prefetch
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET

from .daily_entry import (
    known_day_hours, quick_edit_block_reason, quick_edit_eligible,
)
from .forms import WeekQuickEditForm
from .models import (
    Business, Client, Engagement, InvoiceWorkAllocation, WorkWeek,
    INVOICE_STATUS_DRAFT,
    WORK_WEEK_NEEDS_CONFIRMATION, WORK_WEEK_SKIPPED,
)
from .receivables import (
    PAYMENT_STATUS_PAID, PAYMENT_STATUS_PARTIAL, invoice_projection,
)
from .week_forms import week_command
from .workweeks import (
    PACIFIC, WEEK, billing_month, eligible_weeks_for_engagement,
    get_holiday_suggestions, holidays_in_week, in_correction, latest_due_week,
    missing_holiday_years, week_activity,
)

VIEWS = ("month", "week", "day")
# M10-008: which total the Month view puts first. Display context only —
# both totals are always computed and shown; the choice changes emphasis and
# the explanation, never a number.
MODES = ("worked", "billing")
WEEKDAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

# The remembered selection lives in one small cookie and drives only the
# plain Work-nav visit. Every review round trip carries its own explicit
# view/date/filter parameters instead, so an open review never depends on
# what another tab browsed afterwards. Values are display context only:
# nothing authorizes anything from them, every value is re-validated on
# read, and an invalid value falls back to the safe default. Same posture
# as the M10-003 browser-label cookie.
CAL_COOKIE = "books_work_calendar"
CAL_COOKIE_MAX_AGE = 60 * 60 * 24 * 90  # 90 days

MAX_FILTER_ID = 2 ** 63 - 1  # SQLite INTEGER bound

STATUS_LABELS = {
    "scheduled": "Scheduled",
    "review": "Needs review",
    "skipped": "Skipped",
    "missing": "Expected · no record",
    "billable": "Ready to bill",
    "zero": "Confirmed · no hours",
    "draft": "Held in a draft",
    "awaiting": "Issued · awaiting submission",
    "invoiced": "Invoiced",
    "partial": "Partially paid",
    "paid": "Paid",
    "overdue": "Overdue",
    "legacy": "Legacy coverage",
    "inactive": "Invoice no longer active",
}


@dataclass
class CalendarEntry:
    """One week: a stored week, or an expected week with no record."""

    engagement: Engagement
    monday: datetime.date
    span_end: datetime.date
    status_key: str
    total: Decimal
    undated: Decimal
    proposed: bool
    week: WorkWeek | None = None
    activity: object | None = None
    invoice: object | None = None
    billing_month: datetime.date | None = None
    month_hours: Decimal | None = None
    legacy_covered: bool = False
    holidays: list = field(default_factory=list)
    missing_years: list = field(default_factory=list)
    cells: list = field(default_factory=list)

    @property
    def status_label(self):
        return STATUS_LABELS[self.status_key]


def pacific_today(now=None):
    return (now or timezone.now()).astimezone(PACIFIC).date()


def compact_hours(value):
    """Short hour text for grid cells: 8.00 -> '8', 2.50 -> '2.5'."""
    value = Decimal(str(value))
    if value == value.to_integral_value():
        return str(int(value))
    return f"{value:f}".rstrip("0").rstrip(".")


# --- selection parsing ---------------------------------------------------------

def _parse_date(value):
    try:
        return datetime.date.fromisoformat(str(value).strip())
    except (ValueError, TypeError):
        return None


def _positive_int(value):
    raw = str(value).strip()
    if not raw.isascii() or not raw.isdigit() or len(raw) > 19:
        return None
    number = int(raw)
    return number if 0 < number <= MAX_FILTER_ID else None


def _cookie_state(request):
    state = {}
    for key, values in parse_qs(request.COOKIES.get(CAL_COOKIE, "")).items():
        if key in ("view", "date", "client", "engagement", "mode") and values:
            state[key] = values[0].strip()[:40]
    return state


def _resolve_engagement(engagement_id, client_id, notices):
    """Validate an engagement filter and keep it compatible with the client."""
    if engagement_id is None:
        return client_id, None
    engagement = Engagement.objects.filter(pk=engagement_id).first()
    if engagement is None:
        notices.append("That engagement filter no longer matches a saved "
                       "engagement.")
        return client_id, None
    if client_id is not None and client_id != engagement.client_id:
        # Switching the client resets an engagement that cannot belong to it.
        notices.append("Engagement filter reset — it belongs to a different "
                       "client.")
        return client_id, None
    return engagement.client_id, engagement_id


def _selection(request, today):
    """Resolve view/date/client/engagement from query over cookie.

    A present-but-invalid query value is announced and dropped; it never
    becomes a redirect and never poisons the rest of the selection.
    """
    cookie = _cookie_state(request)
    # The cookie serves only the plain Work-nav visit (no calendar query
    # parameters at all). Any explicit link — even one carrying just a date —
    # defines the whole selection, so an opened link never silently picks up
    # filters another tab left behind.
    if any(key in request.GET for key in
           ("view", "date", "client", "engagement", "mode")):
        cookie = {}
    notices = []

    view = cookie.get("view") if cookie.get("view") in VIEWS else "month"
    if "view" in request.GET:
        raw = request.GET.get("view", "").strip()
        if raw in VIEWS:
            view = raw
        elif raw:
            notices.append("Choose Month, Week or Day for the calendar view.")

    # M10-008: which month total is put first. Invalid values are announced
    # and fall back to "worked"; nothing else in the selection is touched.
    mode = cookie.get("mode") if cookie.get("mode") in MODES else "worked"
    if "mode" in request.GET:
        raw = request.GET.get("mode", "").strip()
        if raw in MODES:
            mode = raw
        elif raw:
            notices.append("Choose Hours worked or Billing cycle for the "
                           "month totals.")

    date = _parse_date(cookie.get("date")) if cookie.get("date") else None
    if "date" in request.GET:
        raw = request.GET.get("date", "").strip()
        if raw:
            parsed = _parse_date(raw)
            if parsed is not None:
                date = parsed
            else:
                notices.append("Enter the calendar date as YYYY-MM-DD.")
    if date is None:
        date = today

    client_id = _positive_int(cookie.get("client")) if cookie.get("client") else None
    engagement_id = _positive_int(cookie.get("engagement")) if cookie.get("engagement") else None
    if "client" in request.GET:
        raw = request.GET.get("client", "").strip()
        if not raw:
            client_id = None
        else:
            parsed = _positive_int(raw)
            if parsed is None:
                client_id = None
                notices.append("Check the client filter — choose a client "
                               "from the list.")
            else:
                client_id = parsed
    if "engagement" in request.GET:
        raw = request.GET.get("engagement", "").strip()
        if not raw:
            engagement_id = None
        else:
            parsed = _positive_int(raw)
            if parsed is None:
                engagement_id = None
                notices.append("Check the engagement filter — choose an "
                               "engagement from the list.")
            else:
                engagement_id = parsed

    # A remembered or typed client id must still name a real record.
    if client_id is not None and not Client.objects.filter(pk=client_id).exists():
        notices.append("That client filter no longer matches a saved client.")
        client_id = None
    client_id, engagement_id = _resolve_engagement(engagement_id, client_id,
                                                   notices)
    # M10-007: ?edit=<pk> asks the Week view to open one saved week's editor.
    # It is display context only — the id is checked against the weeks this view
    # actually shows, eligibility is rechecked before rendering, and the save
    # rechecks it again after claiming the revision.
    edit_pk = None
    if "edit" in request.GET:
        parsed = _positive_int(request.GET.get("edit", ""))
        if parsed is None:
            notices.append("That week editor link no longer matches a saved week.")
        else:
            edit_pk = parsed

    return {"view": view, "date": date, "mode": mode,
            "client_id": client_id,
            "engagement_id": engagement_id, "edit_pk": edit_pk,
            "notices": notices}


def _remember(response, request, state):
    value = {"view": state["view"], "date": state["date"].isoformat(),
             "mode": state["mode"]}
    if state["client_id"]:
        value["client"] = str(state["client_id"])
    if state["engagement_id"]:
        value["engagement"] = str(state["engagement_id"])
    secure = bool(getattr(settings, "SESSION_COOKIE_SECURE", False)) or request.is_secure()
    response.set_cookie(CAL_COOKIE, urlencode(value), max_age=CAL_COOKIE_MAX_AGE,
                        httponly=True, samesite="Lax", secure=secure, path="/")


# --- links ---------------------------------------------------------------------

def _cal_url(view, date, client_id, engagement_id, mode=None):
    parts = {"view": view, "date": date.isoformat()}
    if client_id:
        parts["client"] = client_id
    if engagement_id:
        parts["engagement"] = engagement_id
    if mode:
        parts["mode"] = mode
    return f"{reverse('work_calendar')}?{urlencode(parts)}"


def _cal_return_params(state):
    """The explicit calendar selection a week page carries back to Books."""
    parts = {"cal_view": state["view"], "cal_date": state["date"].isoformat()}
    if state["client_id"]:
        parts["cal_client"] = state["client_id"]
    if state["engagement_id"]:
        parts["cal_engagement"] = state["engagement_id"]
    return urlencode(parts)


def _review_url(week_pk, state):
    """The week review page, carrying its own explicit calendar return."""
    return f"{reverse('workweek_detail', args=[week_pk])}?{_cal_return_params(state)}"


def _daily_entry_url(week_pk, state):
    """Day-by-day entry for this week, carrying the same calendar return.

    The quick week editor is a shortcut, not a replacement: the ordinary review
    page and 006's day-by-day entry stay reachable from the editor itself and
    both come back to the same calendar date and filters (M10_007_TICKET.md).
    """
    return f"{reverse('workweek_daily_entry', args=[week_pk])}?{_cal_return_params(state)}"


def calendar_return_state(request):
    """Validated calendar selection a form carried back (GET or POST).

    Only the fixed calendar path with re-validated view/date/filter params —
    never a caller-supplied URL. Absent or invalid params return None so the
    caller falls back to the plain Work-nav calendar link.
    """
    params = request.POST if request.method == "POST" else request.GET
    raw_date = params.get("cal_date", "")
    if not raw_date:
        return None
    date = _parse_date(raw_date)
    if date is None:
        return None
    view = params.get("cal_view", "").strip()
    if view not in VIEWS:
        view = "month"
    client_id = _positive_int(params.get("cal_client", ""))
    engagement_id = _positive_int(params.get("cal_engagement", ""))
    if client_id is not None and not Client.objects.filter(pk=client_id).exists():
        client_id = None
    client_id, engagement_id = _resolve_engagement(engagement_id, client_id, [])
    return {"view": view, "date": date, "client_id": client_id,
            "engagement_id": engagement_id}


def calendar_return_url(request):
    """Validated back-to-calendar link for the week review and editor pages."""
    state = calendar_return_state(request)
    if state is None:
        return None
    return _cal_url(state["view"], state["date"], state["client_id"],
                    state["engagement_id"])


def calendar_week_url(week):
    """The Week view that shows this saved week, with no filters."""
    return _cal_url("week", week.service_start_date, None, None)


def week_editor_url(week, state=None):
    """The Week view with this saved week's editor open.

    With the selection this view is showing, the link carries that date, client
    and engagement, so opening the editor — and leaving it through Cancel,
    Escape or a save — cannot silently change what the owner was looking at
    (M10_007_TICKET.md: "Return to the same calendar date and filters").
    """
    if state is None:
        base = calendar_week_url(week)
    else:
        base = _cal_url(state["view"], state["date"], state["client_id"],
                        state["engagement_id"])
    return f"{base}&edit={week.pk}"


# --- period math ---------------------------------------------------------------

def _shift(view, date, delta):
    if view == "month":
        year = date.year + (date.month - 1 + delta) // 12
        month = (date.month - 1 + delta) % 12 + 1
        year = min(9999, max(1, year))
        day = min(date.day, calendar.monthrange(year, month)[1])
        return datetime.date(year, month, day)
    days = 1 if view == "day" else 7
    try:
        return date + datetime.timedelta(days=days * delta)
    except OverflowError:
        return date


def _month_bounds(date):
    start = date.replace(day=1)
    end = start + datetime.timedelta(
        days=calendar.monthrange(start.year, start.month)[1] - 1)
    try:
        grid_start = start - datetime.timedelta(days=start.weekday())
    except OverflowError:
        grid_start = datetime.date.min
    try:
        grid_end = end + datetime.timedelta(days=6 - end.weekday())
    except OverflowError:
        grid_end = datetime.date.max
    return grid_start, grid_end, start, end


def _week_bounds(date):
    try:
        monday = date - datetime.timedelta(days=date.weekday())
    except OverflowError:
        monday = datetime.date.min
    try:
        end = monday + WEEK - datetime.timedelta(days=1)
    except OverflowError:
        end = datetime.date.max
    return monday, end


# --- read model ----------------------------------------------------------------

def _billing_month(week):
    """Wednesday attribution, defensive about pre-Monday-identity archive rows."""
    try:
        return billing_month(week.service_start_date)
    except ValueError:
        return (week.service_start_date + datetime.timedelta(days=2)).replace(day=1)


def _status_key(week, allocation, legacy_covered, activity, as_of):
    if legacy_covered:
        return "legacy"
    if week.status == WORK_WEEK_SKIPPED:
        return "skipped"
    if week.status == WORK_WEEK_NEEDS_CONFIRMATION:
        if allocation is not None or in_correction(week):
            return "review"
        return "scheduled"
    if allocation is None:
        return "billable" if activity.total > 0 else "zero"
    invoice = allocation.invoice
    if invoice.status == INVOICE_STATUS_DRAFT:
        return "draft"
    projection = invoice_projection(invoice, as_of)
    if not projection["active"]:
        return "inactive"
    if projection["awaiting_submission"]:
        return "awaiting"
    if projection["is_overdue"]:
        return "overdue"
    if projection["payment_status"] == PAYMENT_STATUS_PAID:
        return "paid"
    if projection["payment_status"] == PAYMENT_STATUS_PARTIAL:
        return "partial"
    return "invoiced"


def _cells(monday, span_end, daily, selected=None):
    """Seven Monday–Sunday cells. Never a number the record does not hold."""
    cells = []
    for offset in range(7):
        day = monday + datetime.timedelta(days=offset)
        if day > span_end:
            state, hours = "outside", None
        elif day in daily:
            state, hours = "hours", daily[day]
        else:
            state, hours = "unknown", None
        cells.append({"date": day, "state": state, "hours": hours,
                      "selected": day == selected})
    return cells


def _entry(week, as_of, selected=None):
    legacy_covered = any(c.is_reviewed for c in week.legacy_coverage.all())
    allocation = next((a for a in week.allocations.all() if a.is_active), None)
    activity = week_activity(week)
    status = _status_key(week, allocation, legacy_covered, activity, as_of)
    return CalendarEntry(
        engagement=week.engagement,
        monday=week.service_start_date,
        span_end=week.service_end_date,
        status_key=status,
        total=activity.total,
        undated=activity.undated,
        proposed=week.status == WORK_WEEK_NEEDS_CONFIRMATION,
        week=week,
        activity=activity,
        invoice=allocation.invoice if allocation is not None else None,
        billing_month=_billing_month(week),
        legacy_covered=legacy_covered,
        holidays=holidays_in_week(week.service_start_date, week.service_end_date),
        missing_years=missing_holiday_years(week),
        cells=_cells(week.service_start_date, week.service_end_date,
                     activity.daily, selected),
    )


def _missing_entry(engagement, monday):
    return CalendarEntry(
        engagement=engagement,
        monday=monday,
        span_end=monday + WEEK - datetime.timedelta(days=1),
        status_key="missing",
        total=Decimal(0),
        undated=Decimal(0),
        proposed=False,
        holidays=holidays_in_week(monday, monday + WEEK - datetime.timedelta(days=1)),
        cells=_cells(monday, monday + WEEK - datetime.timedelta(days=1), {}),
    )


def load_entries(span_start, span_end, client_id, engagement_id, as_of,
                 now=None, selected=None):
    """Stored weeks overlapping the span, plus expected weeks with no record.

    Read-only. `eligible_weeks_for_engagement` mirrors the pending queue's
    eligibility without creating anything.
    """
    now = now or timezone.now()
    weeks = (WorkWeek.objects
             .select_related("engagement__client")
             .prefetch_related("adjustments", "legacy_coverage",
                               Prefetch("allocations",
                                        queryset=InvoiceWorkAllocation.objects
                                        .select_related("invoice")))
             .filter(service_start_date__lte=span_end,
                     service_end_date__gte=span_start))
    if client_id:
        weeks = weeks.filter(engagement__client_id=client_id)
    if engagement_id:
        weeks = weeks.filter(engagement_id=engagement_id)
    entries = [_entry(week, as_of, selected) for week in weeks]

    business = Business.objects.first()
    if business:
        engagements = Engagement.objects.select_related("client").filter(
            is_active=True, first_expected_week_start__isnull=False)
        if client_id:
            engagements = engagements.filter(client_id=client_id)
        if engagement_id:
            engagements = engagements.filter(pk=engagement_id)
        for engagement in engagements:
            for monday in eligible_weeks_for_engagement(engagement, now,
                                                         business=business):
                if monday <= span_end and monday + WEEK > span_start:
                    entries.append(_missing_entry(engagement, monday))
    entries.sort(key=lambda e: (e.monday, e.engagement.client.name,
                                e.engagement.description))
    return entries


# --- grid ----------------------------------------------------------------------

def _day_maps(entries):
    """Confirmed and proposed dated hours per day; weekly totals without
    dated facts are marked on their Monday only, never spread into days."""
    confirmed, proposed, weekly = {}, {}, {}
    for entry in entries:
        if entry.week is None:
            continue
        target = proposed if entry.proposed else confirmed
        for day, hours in entry.activity.daily.items():
            target[day] = target.get(day, Decimal(0)) + hours
        if entry.undated:
            key = (entry.monday, entry.proposed)
            weekly[key] = weekly.get(key, Decimal(0)) + entry.undated
    return confirmed, proposed, weekly


def _grid_cells(start, end, maps, link_view, state, month_start=None,
                month_end=None, selected=None):
    """One continuous Monday-anchored row of cells. Every real date in the
    period links to `link_view` for that exact date; neighbor dates are
    subdued with no link. A missing day shows nothing — never a 0."""
    confirmed, proposed, weekly = maps
    cells = []
    day = start
    while True:
        in_period = (month_start is None or (month_start <= day <= month_end))
        cell = {"date": day, "in_period": in_period,
                "selected": day == selected, "hours": "", "note": "",
                "proposed": False, "url": None}
        if in_period:
            cell["url"] = _cal_url(link_view, day, state["client_id"],
                                   state["engagement_id"])
        hours = confirmed.get(day)
        prop = proposed.get(day)
        notes = []
        if hours is not None:
            cell["hours"] = f"{compact_hours(hours)} h"
        if prop is not None:
            if hours is None:
                cell["hours"] = f"{compact_hours(prop)} h"
                notes.append("proposed")
                cell["proposed"] = True
            else:
                notes.append(f"+{compact_hours(prop)} h proposed")
        for is_proposal in (False, True):
            amount = weekly.get((day, is_proposal))
            if amount is None:
                continue
            label = f"{compact_hours(amount)} h wk"
            qualifier = "proposed, no daily evidence" if is_proposal else "no daily evidence"
            if cell["hours"]:
                notes.append(f"{label} ({qualifier})")
            else:
                cell["hours"] = label
                cell["proposed"] = is_proposal
                notes.append(qualifier)
        cell["note"] = " · ".join(notes)
        cells.append(cell)
        if day >= end:
            break
        day += datetime.timedelta(days=1)
    return cells


def _entry_links(entry, state):
    links = {
        "week": _cal_url("week", entry.monday, state["client_id"],
                         state["engagement_id"]),
    }
    for cell in entry.cells:
        cell["url"] = _cal_url("day", cell["date"], state["client_id"],
                               state["engagement_id"])
    if entry.week is not None:
        links["review"] = _review_url(entry.week.pk, state)
    if entry.invoice is not None:
        name = ("invoice_draft_detail"
                if entry.invoice.status == INVOICE_STATUS_DRAFT
                else "invoice_detail")
        links["invoice"] = reverse(name, args=[entry.invoice.pk])
    return links


def _week_note(week_start, state, now):
    """Why an empty week is empty: not yet due, before records begin, or a
    genuine expected-but-missing gap."""
    engagements = Engagement.objects.filter(
        is_active=True, first_expected_week_start__isnull=False)
    if state["client_id"]:
        engagements = engagements.filter(client_id=state["client_id"])
    if state["engagement_id"]:
        engagements = engagements.filter(pk=state["engagement_id"])
    firsts = [e.first_expected_week_start for e in engagements]
    if not firsts:
        return "No record for this week."
    if week_start < min(firsts):
        return "This week is before the first expected week on record."
    business = Business.objects.first()
    if business and week_start > latest_due_week(business, now):
        return "This week is not due for confirmation yet."
    return "No record for this week."


# --- month summary (M10-008) ----------------------------------------------------

def _money(cents):
    """Whole-cents money text — integer math, never a float."""
    return f"${cents // 100:,}.{cents % 100:02d}"


def _cross_note(month, incoming, outgoing, undated):
    """Explain the billing total without guessing service dates."""
    notes = [
        f"{month:%B} billing includes {compact_hours(hours)} h worked in {other:%B %Y}."
        for other, hours in sorted(incoming.items()) if hours
    ]
    notes.extend(
        f"{other:%B %Y} billing includes {compact_hours(hours)} h worked in {month:%B}."
        for other, hours in sorted(outgoing.items()) if hours
    )
    if undated:
        notes.append(f"{month:%B} billing also includes {compact_hours(undated)} h "
                     "with no recorded service date.")
    return " ".join(notes)


def _month_invoices(cards, as_of):
    """One row per invoice linked to this month's work — listed once even
    when several weeks share it (M10_TICKETS 008: 'Multiweek invoice counted
    once'). Payment math is reused unchanged from core.receivables; a draft
    hold is named distinctly from an issued bill, and balances stay at
    invoice level — no payment is attributed to a day (M10_ROADMAP §Controls,
    M3 application rules)."""
    rows = {}
    for entry in cards:
        invoice = entry.invoice
        if invoice is None:
            continue
        row = rows.get(invoice.pk)
        if row is None:
            draft = invoice.status == INVOICE_STATUS_DRAFT
            projection = None if draft else invoice_projection(invoice, as_of)
            if draft:
                status_key = "draft"
            elif not projection["active"]:
                status_key = "inactive"
            elif projection["awaiting_submission"]:
                status_key = "awaiting"
            elif projection["is_overdue"]:
                status_key = "overdue"
            elif projection["payment_status"] == PAYMENT_STATUS_PAID:
                status_key = "paid"
            elif projection["payment_status"] == PAYMENT_STATUS_PARTIAL:
                status_key = "partial"
            else:
                status_key = "invoiced"
            rows[invoice.pk] = {
                "invoice": invoice, "projection": projection,
                "status_key": status_key, "weeks": 0, "draft": draft,
                "label": "Open draft" if draft else "Open invoice",
                "url": reverse("invoice_draft_detail" if draft
                               else "invoice_detail", args=[invoice.pk]),
            }
        rows[invoice.pk]["weeks"] += 1
    out = []
    for row in rows.values():
        row["status_label"] = STATUS_LABELS[row["status_key"]]
        projection = row["projection"]
        if projection is None:
            row["detail"] = "Held in a draft — nothing is issued yet."
        else:
            row["detail"] = (f"{row['status_label']} — balance "
                             f"{_money(projection['balance_cents'])} of "
                             f"{_money(projection['total_cents'])}")
            if row["status_key"] == "overdue":
                row["detail"] += (f" ({projection['days_past_due']} days "
                                  "past due)")
        out.append(row)
    out.sort(key=lambda r: (r["status_key"], r["invoice"].pk))
    return out


# --- page context --------------------------------------------------------------

def calendar_context(request, state, today=None, now=None):
    """Build the calendar page context for one validated selection.

    Read-only: browsing a month, week or day never materializes weeks, changes a
    status or writes books. `state` comes from `_selection` (a plain Work visit)
    or `calendar_return_state` (a page carrying its own calendar return
    parameters), so an open editor never depends on what another tab browsed.
    """
    now = now or timezone.now()
    today = today or pacific_today(now)
    view, date = state["view"], state["date"]
    mode = state.get("mode", "worked")
    grid = []
    entries = []
    cards = []
    invoices = []
    month_start = month_end = week_start = week_end = None
    summary = {}
    week_note = None
    if view == "month":
        grid_start, grid_end, month_start, month_end = _month_bounds(date)
        entries = load_entries(grid_start, grid_end, state["client_id"],
                               state["engagement_id"], today, now)
        grid = _grid_cells(grid_start, grid_end, _day_maps(entries), "week",
                           state, month_start, month_end, selected=date)
        cards = [e for e in entries
                 if e.monday <= month_end and e.span_end >= month_start]
        worked = assigned = proposed = undated = Decimal(0)
        incoming, outgoing = {}, {}
        for entry in cards:
            if entry.week is None:
                continue
            if entry.proposed:
                proposed += entry.activity.total
                continue
            in_month = entry.activity.worked_in(month_start)
            worked += in_month
            cycle_hours = Decimal(0)
            if entry.billing_month == month_start:
                cycle_hours = entry.activity.total
                assigned += cycle_hours
                undated += entry.activity.undated
                for day, hours in entry.activity.daily.items():
                    other = day.replace(day=1)
                    if other != month_start:
                        incoming[other] = incoming.get(other, 0) + hours
            else:
                other = entry.billing_month
                outgoing[other] = outgoing.get(other, 0) + in_month
            entry.month_hours = cycle_hours if mode == "billing" else in_month
        summary = {"worked": worked, "assigned": assigned,
                   "proposed": proposed, "undated": undated,
                   "missing": sum(1 for e in cards if e.week is None),
                   "cross_note": _cross_note(month_start, incoming, outgoing, undated)}
        invoices = _month_invoices(cards, today)
    elif view == "week":
        week_start, week_end = _week_bounds(date)
        entries = load_entries(week_start, week_end, state["client_id"],
                               state["engagement_id"], today, now)
        grid = _grid_cells(week_start, week_end, _day_maps(entries), "day",
                           state, week_start, week_end, selected=date)
        cards = entries
        if not entries:
            week_note = _week_note(week_start, state, now)
    else:
        entries = load_entries(date, date, state["client_id"],
                               state["engagement_id"], today, now,
                               selected=date)
        cards = entries
    for entry in cards:
        entry.links = _entry_links(entry, state)
        # M10-007: the explicit Edit week control appears in the Week view, and
        # only for a week the shortcut may actually reach. Every other client,
        # week and day on this page stays read-only.
        entry.quick_edit_url = None
        if (view == "week" and entry.week is not None
                and quick_edit_eligible(entry.week)):
            entry.quick_edit_url = week_editor_url(entry.week, state)

    nav_mode = mode if view == "month" else None
    return {
        "view": view,
        "mode": mode,
        "sel_date": date,
        "today": today,
        "month_start": month_start,
        "month_end": month_end,
        "week_start": week_start,
        "week_end": week_end,
        "weekdays": WEEKDAY_NAMES,
        "grid": grid,
        "summary": summary,
        "cards": cards,
        "week_note": week_note,
        "client_id": state["client_id"],
        "engagement_id": state["engagement_id"],
        "clients": Client.objects.order_by("name"),
        "engagements": Engagement.objects.select_related("client").order_by(
            "client__name", "description"),
        "nav": {
            "prev": _cal_url(view, _shift(view, date, -1), state["client_id"],
                             state["engagement_id"], mode=nav_mode),
            "next": _cal_url(view, _shift(view, date, 1), state["client_id"],
                             state["engagement_id"], mode=nav_mode),
            "today": _cal_url(view, today, state["client_id"],
                              state["engagement_id"], mode=nav_mode),
        },
        "view_tabs": [{"name": name, "url": _cal_url(
            name, date, state["client_id"], state["engagement_id"],
            mode=(mode if name == "month" else None))}
            for name in VIEWS],
        "month_modes": [
            {"key": "worked", "label": "Hours worked by service date",
             "url": _cal_url("month", date, state["client_id"],
                             state["engagement_id"], mode="worked")},
            {"key": "billing", "label": "Billing cycle",
             "url": _cal_url("month", date, state["client_id"],
                             state["engagement_id"], mode="billing")},
        ],
        "mode_explainer": (
            "Week rows show confirmed hours worked on dates in this month."
            if mode == "worked" else
            "Each confirmed week counts toward the month containing its Wednesday. "
            "The calendar still shows actual work dates."),
        "invoices": invoices,
        "base_url": reverse("work_calendar"),
        "queue_url": reverse("workweek_pending_list"),
        "unbilled_url": reverse("workweek_unbilled_list"),
        "editor": None,
    }


# --- the week editor block ------------------------------------------------------

def editor_block(request, week, form, state):
    """Editor display data for a saved week whose eligibility was already checked.

    The saved hours come from the record, the entered total is a browser preview
    only, and the write credentials are the same signed set every ordinary week
    form carries (core.week_forms). `return_url` is the validated calendar link
    this page returns to, never a caller-supplied URL.
    """
    total = week.effective_hours
    return {
        "week": week,
        "form": form,
        "rows": form.rows(),
        "saved_total": total,
        "entered_total": form.entered_total,
        "entered_total_text": ("" if form.entered_total is None
                                else f"{form.entered_total:.2f}"),
        "action": reverse("workweek_quick_edit", args=[week.pk]),
        "command": week_command(request, week, "quick_edit", total),
        "return_url": (_cal_url(state["view"], state["date"], state["client_id"],
                                state["engagement_id"])
                       if state else calendar_week_url(week)),
        "daily_entry_url": (_daily_entry_url(week.pk, state) if state
                            else reverse("workweek_daily_entry", args=[week.pk])),
        "holidays": get_holiday_suggestions(week),
        "filters": state or {},
    }


def editor_for(request, week, state):
    """Open editor for one eligible saved week, with the saved hours prefilled."""
    form = WeekQuickEditForm(
        week=week, known_days=known_day_hours(week),
        holidays=dict(get_holiday_suggestions(week)))
    return editor_block(request, week, form, state)


def _open_editor(request, state, cards):
    """Resolve ?edit=<pk> against the weeks this Week view actually shows."""
    pk = state.get("edit_pk")
    if pk is None:
        return None
    card = next((c for c in cards if c.week is not None and c.week.pk == pk), None)
    if card is None:
        messages.error(request, "That week is not in this calendar view. Open the "
                                "week it belongs to, or choose Edit week here.")
        return None
    blocked = quick_edit_block_reason(card.week)
    if blocked is not None:
        messages.error(request, blocked)
        return None
    return editor_for(request, card.week, state)


# --- view ----------------------------------------------------------------------

@login_required
@require_GET
def work_calendar(request):
    """Authenticated, GET-only Work calendar. Writes nothing."""
    now = timezone.now()
    today = pacific_today(now)
    state = _selection(request, today)
    for notice in state["notices"]:
        messages.error(request, notice)
    context = calendar_context(request, state, today=today, now=now)
    context["editor"] = (_open_editor(request, state, context["cards"])
                         if state["view"] == "week" else None)
    response = render(request, "core/work_calendar.html", context)
    _remember(response, request, state)
    return response
