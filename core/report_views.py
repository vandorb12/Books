"""M7-002 authenticated ledger report entry points.

Controlling documents: ``M7_002_TICKET.md`` (ledger reports built on posted
lines; boundary: no operational aging, archive or posting changes),
``M0_REPORTS.md`` §Common controls ("Each report has an as-of date or inclusive
start/end dates, timezone, business/personal scope, included accounts, report
basis, and coverage status"; a displayed total drills to entries and then
original evidence) and the read-only discipline established by M4-005 and
M6-005: every report page is ``@login_required`` and ``@require_GET``, opens
only derived reads through ``core.report_scope`` / ``core.report_coverage`` /
``core.report_ledger``, and posts, confirms, corrects or archives nothing.

The scope form is the shared M7-001 request: inclusive ``start``/``end`` or a
single ``as_of``, the app timezone, the cash basis. An unparseable filter is
reported and the default scope is used instead — a report never guesses a date
the owner did not ask for. With no explicit dates the default is the current
calendar month through today, which is always shown with its honest
coverage label (a year-to-date view stays Partial until the relevant backfill
and reconciliation are complete).

M11-001 (``M11_TICKETS.md`` 001) keeps those accepted rules and makes the scope
visible instead of inferred. The form now offers the two shapes as a choice —
an inclusive date range or one cutoff date — while still reading a link or an
older bookmark that carries only dates. ``_report_request`` returns the accepted
request together with the scope state the page renders: the controls as they
arrived, the window actually applied, its readable and ISO names from
``core.report_dates``, and the reason printed on the page whenever the two
differ. A refused request therefore cannot pass as the owner's own scope: the
page says it is showing the default window for this report.

Every page shows both coverage scopes the report's facts depend on: the
selected-window judgment and the cumulative-history judgment over the span from
the earliest posted business event through the as-of date
(``core.report_ledger.cumulative_coverage``), because a carried-in balance, an
opening band or an as-of position is built from that span and a verified opening
checkpoint proves a balance on one date only. And every report link and account
drilldown on these pages carries the page's own ``start``/``end`` or ``as_of``
query, so a drilled-to page reads the same window the total came from instead of
silently re-defaulting its scope.

M11-002 (``M11_TICKETS.md`` 002) turns the Reports landing into a question-first
entry point without adding any read: ``landing_shortcuts`` names four scope
shortcuts (this month through today per DEC-REPORT-SCOPE-001, the last completed
month — December when the book clock is in January — the whole span of posted
activity through today, and the shared scope form for custom dates) as plain
GET links naming their own inclusive dates, exactly the shape an old bookmark
carries. The landing partial renders those shortcuts and question cards whose
links carry the page's ``report_query``, so every drilldown and return keeps the
range or cutoff it came from. The shortcut windows are derived from the books
and the book clock, never assumed, and no shortcut or card posts or re-decides
anything.

M11-003 (``M11_TICKETS.md`` 003) keeps both coverage reads exactly as the
accepted readers judged them and restates them on the page as compact notices
through ``core.report_notices``: each open reason shows a concise impact, the
affected account and dates, a specific next step, and the reader's own full
detail and record evidence inside a disclosure. The reason codes and record
identities travel with each notice unchanged so a later slice can link them to
the existing review screens; the opening-history statement stays outside the
disclosure, and no notice, label or amount here is re-judged.

Source drilldown reuses the M4-005 resolver: only a recognized reference kind
naming a record that still exists becomes a link; anything else renders as its
recorded reference text.
"""

from __future__ import annotations

from datetime import date, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Max, Min
from django.http import Http404
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

from . import report_dates
from . import report_ledger as rl
from .journal_views import _resolve_source_ref
from .models import JOURNAL_STATUS_POSTED, JournalEntry, LedgerAccount
from .report_coverage import report_coverage
from .report_notices import coverage_notices
from .report_scope import ReportScopeError, build_report_request

#: The scope controls every report page offers. ``scope_mode`` is the M11-001
#: choice between the two accepted shapes; it is optional, so a report link, a
#: saved comparison or an old bookmark that carries only dates still reads
#: exactly the window it always read.
SCOPE_CONTROLS = ("start", "end", "as_of", "scope_mode")


def _asked_scope(request) -> dict:
    """The scope controls exactly as this page received them, kept verbatim so
    the page can show back what the owner asked for instead of overwriting it
    with what it ended up applying."""
    return {name: (request.GET.get(name) or "").strip() for name in SCOPE_CONTROLS}


def _date_param(request, name: str, problems: list | None = None):
    """Parse one optional YYYY-MM-DD filter. An invalid value is reported and
    the caller falls back to the default scope; nothing is written either way.

    ``problems`` collects the same wording for the page body, so the reason the
    scope was not applied is visible on the report and not only in the message
    strip that scrolls away.
    """
    raw = (request.GET.get(name) or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        reason = (f"“{raw}” is not a YYYY-MM-DD date; the {name} filter was "
                  "ignored and the default scope is shown instead.")
        messages.error(request, reason)
        if problems is not None:
            problems.append(reason)
        return None


def _default_window() -> tuple:
    """DEC-REPORT-SCOPE-001. Use the book clock, including on the first day."""
    today = timezone.localdate()
    return today.replace(day=1), today


def month_index_window() -> tuple:
    """The honest default scope: the whole span of posted journal activity
    through today. It is derived from the books, never assumed."""
    bounds = (JournalEntry.objects.filter(status=JOURNAL_STATUS_POSTED)
              .aggregate(first=Min("economic_date"), last=Max("economic_date")))
    today = timezone.localdate()
    if bounds["first"] is None:
        return today, today
    return bounds["first"], max(bounds["last"], today)


def landing_shortcuts(report_request: dict) -> list:
    """M11-002 landing scope shortcuts, presentation only.

    Each shortcut is a plain GET link naming its own inclusive ``start``/``end``
    dates — the same accepted shape an old bookmark carries — so opening a
    shortcut reads exactly the window the shortcut names, and every card drilled
    into from it keeps it. The windows are derived, never assumed: this month
    through today (DEC-REPORT-SCOPE-001), the last completed month (December of
    the previous year when the book clock is in January), and the whole span of
    posted activity through today (``month_index_window``). A shortcut is marked
    current only when the applied window is a range that matches it exactly;
    any other scope — custom dates or a cutoff — marks none of them.
    """
    month_start, month_end = _default_window()
    last_month_end = month_start - timedelta(days=1)
    last_month_start = last_month_end.replace(day=1)
    all_start, all_end = month_index_window()
    has_activity = JournalEntry.objects.filter(status=JOURNAL_STATUS_POSTED).exists()
    window = report_request["economic_window"]
    shortcuts = []
    for key, label, detail, start, end in (
            ("this-month", "This month through today", "", month_start, month_end),
            ("last-month", "Last completed month",
             report_dates.month_label(last_month_start),
             last_month_start, last_month_end),
            ("all-activity", "All activity",
             report_dates.range_label(all_start, all_end) if has_activity
             else "nothing posted yet", all_start, all_end)):
        query = f"start={start.isoformat()}&end={end.isoformat()}"
        shortcuts.append({
            "key": key, "label": label, "detail": detail, "query": query,
            "current": (report_request["mode"] == report_dates.SCOPE_MODE_RANGE
                        and window["start"] == start.isoformat()
                        and window["end"] == end.isoformat()),
        })
    return shortcuts


def _report_request(request, *, default_window=_default_window):
    """Build the shared report request from the page's GET filters.

    Returns ``(report_request, scope_state)``. ``scope_state`` is presentation
    only: what the controls said, what the page actually applied, and — when the
    two differ — the reason the page prints. The accepted request rules in
    ``core.report_scope`` are unchanged: a request that would need a guess is
    refused and the page falls back to the derived default window. What M11-001
    adds is that this fallback is named as the default scope on the page, so an
    invalid or overlapping request can never pass as the owner's own scope.
    """
    asked = _asked_scope(request)
    problems: list = []
    control_notes: list = []
    for name in SCOPE_CONTROLS:
        values = request.GET.getlist(name)
        if len(values) > 1:
            asked[name] = ", ".join(values)
            problems.append(f"Supply {name} only once.")
    start = _date_param(request, "start", problems)
    end = _date_param(request, "end", problems)
    as_of = _date_param(request, "as_of", problems)

    wanted_mode = asked["scope_mode"] if len(request.GET.getlist("scope_mode")) == 1 else ""
    if wanted_mode in report_dates.SCOPE_MODES and not (start or end or as_of or problems):
        problems.append("Enter a cutoff date." if wanted_mode == report_dates.SCOPE_MODE_AS_OF
                        else "Enter both dates for the range.")
    if wanted_mode and wanted_mode not in report_dates.SCOPE_MODES:
        # A damaged choice is reported, but it does not by itself make the
        # dates ambiguous: the window the dates name is still the window the
        # owner asked for, so it is applied and the damage is stated outright.
        note = (f"“{wanted_mode}” is not a scope Books offers. The scope was "
                "read from the dates you supplied, which are used as given.")
        messages.error(request, note)
        control_notes.append(note)
        wanted_mode = ""

    # The scope choice and the dates must describe the same shape. A control
    # that contradicts the dates is a contradiction, not a preference: nothing
    # is dropped and nothing is blended.
    mode_conflict = None
    if wanted_mode == report_dates.SCOPE_MODE_AS_OF and (start or end):
        mode_conflict = ("the scope choice says one cutoff date, but range dates "
                         "were also supplied")
    elif wanted_mode == report_dates.SCOPE_MODE_RANGE and as_of:
        mode_conflict = ("the scope choice says a date range, but a cutoff date "
                         "was also supplied")

    if mode_conflict or (as_of is not None and (start is not None or end is not None)):
        reason = ("Choose either an as-of date or a start/end range, not both; "
                  "the default scope is shown instead.")
        messages.error(request, reason)
        problems.append(reason)
        if mode_conflict:
            problems.append(mode_conflict)

    applied_default = bool(problems) or (as_of is None and start is None and end is None)
    if applied_default:
        start, end = default_window()
        as_of = None

    try:
        report_request = build_report_request(start_date=start, end_date=end,
                                              as_of=as_of)
    except ReportScopeError as exc:
        messages.error(request, str(exc))
        problems.append(str(exc))
        start, end = default_window()
        report_request = build_report_request(start_date=start, end_date=end)
        applied_default = True

    return report_request, _scope_state(report_request, asked, problems,
                                        control_notes, applied_default)


def _scope_state(report_request: dict, asked: dict, problems: list,
                 control_notes: list, applied_default: bool) -> dict:
    """One record of what was asked and what was applied, for the page body.

    ``problems`` are the reasons the owner's own scope could not be applied;
    ``control_notes`` are damaged controls that were reported without changing
    the scope the dates named. Only ``problems`` produce the "not applied"
    notice, so a report never claims a scope change it did not make.
    """
    label = report_dates.window_label(report_request)
    return {
        "version": report_dates.REPORT_DATES_VERSION,
        "asked": asked,
        "mode": label["mode"],
        "label": label,
        "inputs": _scope_form_values(report_request),
        "modes": report_dates.modes_for_form(),
        "applied_default": applied_default,
        "notice": {"reasons": list(problems), "asked": asked} if problems else None,
        "control_notes": list(control_notes),
    }


def _scope_context(report_request: dict, scope_state: dict | None = None) -> dict:
    """The scope keys every report template reads, built in one place so no
    page names its own dates or its own scope control."""
    if scope_state is None:
        scope_state = _scope_state(report_request,
                                   {name: "" for name in SCOPE_CONTROLS},
                                   [], [], False)
    return {
        "scope": scope_state["inputs"],
        "scope_state": scope_state,
        "scope_label": scope_state["label"],
        "scope_modes": scope_state["modes"],
        "scope_notice": scope_state["notice"],
        "report_query": _scope_query(report_request),
    }


def _scope_form_values(report_request: dict) -> dict:
    window = report_request["economic_window"]
    if report_request["mode"] == "as_of":
        return {"as_of": window["end"], "start": "", "end": ""}
    return {"as_of": "", "start": window["start"], "end": window["end"]}


def _scope_query(report_request: dict) -> str:
    """The exact GET filter that reproduces this report's own scope.

    Report navigation and account drilldown links carry it, so opening a total
    from a report page reads the same inclusive window or as-of date the total
    was derived from — a drilldown that quietly fell back to the default scope
    would be a different report wearing the same numbers.
    """
    window = report_request["economic_window"]
    if report_request["mode"] == "as_of":
        return f"as_of={window['end']}"
    return f"start={window['start']}&end={window['end']}"


def _link_source_lines(report: dict) -> dict:
    """Attach a safe in-app URL to each source reference a report line names.

    Only ``journal_views._resolve_source_ref`` decides what may become a link:
    an unrecognized kind, or a recognized kind whose record no longer exists,
    stays plain reference text. Labels and amounts already produced by the
    report read are preserved unchanged."""
    for line in report.get("lines", []):
        line["source_links"] = [
            {**link, **_resolve_source_ref({"kind": link["kind"], "ref": link["ref"]})}
            for link in line.get("source_links", [])
        ]
    for key in ("personally_funded_events", "business_card_charge_events"):
        for event in report.get(key, []):
            event["source_links"] = [
                {**link, **_resolve_source_ref({"kind": link["kind"], "ref": link["ref"]})}
                for link in event.get("source_links", [])
            ]
    return report


def _render(request, template: str, report: dict, *, active: str,
            extra: dict | None = None, scope_state: dict | None = None):
    context = {
        "report": report,
        "active_report": active,
        "report_accounts": (LedgerAccount.objects
                            .annotate(line_count=Count("journal_lines"))
                            .order_by("code")),
    }
    context.update(_scope_context(report["request"], scope_state))
    context["coverage_notices"] = coverage_notices(
        report, return_to=request.get_full_path())
    context.update(extra or {})
    return render(request, template, context)


# --- entry points ---------------------------------------------------------------


@login_required
@require_GET
def report_index(request):
    """The report entry point: the shared scope form, this scope's coverage
    judgment, the M11-002 question-first landing (scope shortcuts and cards
    that carry the current scope), and a link to each contracted report."""
    report_request, scope_state = _report_request(request)
    coverage = report_coverage(report_request)
    report = rl.report_shell("index", report_request, coverage,
                             rl.cumulative_coverage(report_request))
    return render(request, "core/report_index.html", {
        "report": report,
        "report_accounts": (LedgerAccount.objects
                            .annotate(line_count=Count("journal_lines"))
                            .order_by("code")),
        "active_report": "index",
        "report_landing": {"shortcuts": landing_shortcuts(report_request)},
        "coverage_notices": coverage_notices(
            report, return_to=request.get_full_path()),
        **_scope_context(report_request, scope_state),
    })


@login_required
@require_GET
def report_trial_balance(request):
    """Trial balance: opening balances, period movement and ending balances per
    account, with the debit/credit control totals proved at each level."""
    report_request, scope_state = _report_request(request)
    coverage = report_coverage(report_request)
    report = rl.ledger_trial_balance(report_request, coverage=coverage)
    return _render(request, "core/report_trial_balance.html", report,
                   active="trial_balance", scope_state=scope_state)


@login_required
@require_GET
def report_account_detail(request, code: str):
    """Account transactions (general ledger) for one chart account: the
    carried-in balance, every posted line with a running balance, and each
    line's entry, source and correction links."""
    report_request, scope_state = _report_request(request)
    coverage = report_coverage(report_request)
    try:
        report = rl.account_activity(report_request, code, coverage=coverage)
    except rl.ReportLedgerAccountMissing:
        raise Http404(f"No ledger account with code {code}.") from None
    return _render(request, "core/report_account_detail.html",
                   _link_source_lines(report), active="account_detail",
                   extra={"selected_code": code}, scope_state=scope_state)


@login_required
@require_GET
def report_profit_and_loss(request):
    """Cash-basis P&L over income and expense accounts, each excluded group
    named with its amount, plus monthly results over the same filters."""
    report_request, scope_state = _report_request(request)
    coverage = report_coverage(report_request)
    report = rl.profit_and_loss(report_request, coverage=coverage)
    return _render(request, "core/report_profit_and_loss.html", report,
                   active="profit_and_loss", scope_state=scope_state)


@login_required
@require_GET
def report_financial_position(request):
    """Management financial position as of the window end: business assets,
    business card liabilities, client credits and owner equity including
    cumulative current earnings, balancing from journal lines."""
    report_request, scope_state = _report_request(request)
    coverage = report_coverage(report_request)
    report = rl.financial_position(report_request, coverage=coverage)
    return _render(request, "core/report_financial_position.html", report,
                   active="financial_position", scope_state=scope_state,
                   extra={"as_of_display":
                          report_dates.as_of_label(report["as_of"])})


@login_required
@require_GET
def report_cash_movement(request):
    """Business cash movement: beginning and ending balances of the tracked
    business cash accounts with movement classified apart from owner flows and
    transfers, plus the personally funded/received business events."""
    report_request, scope_state = _report_request(request)
    coverage = report_coverage(report_request)
    report = rl.cash_movement(report_request, coverage=coverage)
    return _render(request, "core/report_cash_movement.html",
                   _link_source_lines(report), active="cash_movement",
                   scope_state=scope_state)
