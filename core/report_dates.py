"""M11-001 readable report-scope labels: one place that names a report's dates.

Controlling documents: ``M11_TICKETS.md`` 001 ("Centralize readable date labels
and clear date-range versus cutoff selection", "Invalid or overlapping inputs
never silently change scope") and its boundary ("Change presentation and
navigation only. Preserve existing reporting services, cash basis, exact
amounts, coverage, export and as-of semantics"), ``M0_REPORTS.md``
§Common controls ("Each report has an as-of date or inclusive start/end dates,
timezone, business/personal scope, included accounts, report basis, and
coverage status"), and ``core/report_scope.py``, which owns the one accepted
request shape every label here describes.

What this module owns
---------------------
One readable name for the scope a report has already applied, built only from a
request that ``core.report_scope.build_report_request`` produced or from a span
those same accepted readers produced. Every report page says the same thing the
same way for the same window, and the ISO form the accepted M7 tests, the
report links and the owner's old bookmarks already use stays beside the readable
form instead of being replaced by it.

The two scope shapes are named as the accepted request names them
(``REPORT_MODE_RANGE`` and ``REPORT_MODE_AS_OF``): an inclusive date range with
both ends included, or one cutoff date that reads balances through that day. A
label never merges them and never implies one was converted into the other.

Boundary: labels only. This module never chooses a scope, never parses a
browser's filters (that is ``core.report_views``), never reads a model, never
recomputes an amount, and never judges coverage. A value that is not a real
date is returned unchanged rather than dressed up: a label never invents a date
it cannot read.
"""

from __future__ import annotations

from datetime import date

from .report_scope import REPORT_MODE_AS_OF, REPORT_MODE_RANGE

REPORT_DATES_VERSION = "m11-001-report-dates-1"

#: Fixed English month names: the manuals, the walkthrough and the reports are
#: English, and ``strftime("%B")`` would answer to the machine's locale.
MONTH_NAMES = ("January", "February", "March", "April", "May", "June",
               "July", "August", "September", "October", "November", "December")

#: The two names the owner chooses between, taken from the accepted request's
#: own mode constants so the form, the page summary and the request cannot drift.
SCOPE_MODE_RANGE = REPORT_MODE_RANGE
SCOPE_MODE_AS_OF = REPORT_MODE_AS_OF
SCOPE_MODES = (SCOPE_MODE_RANGE, SCOPE_MODE_AS_OF)

#: mode -> (short label, what the mode actually includes)
SCOPE_MODE_LABELS = {
    SCOPE_MODE_RANGE: ("date range", "both ends included"),
    SCOPE_MODE_AS_OF: ("cutoff date", "balances and status through this date"),
}


def _as_date(value):
    """Read one date, ISO string or ``None``, without guessing."""
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def date_label(value) -> str:
    """``2026-04-30`` or ``date(2026, 4, 30)`` -> ``"April 30, 2026"``.

    Anything that is not a date is returned as its own text: an undisclosed
    date stays undisclosed instead of becoming an invented one.
    """
    read = _as_date(value)
    if read is None:
        return "" if value is None else str(value)
    return f"{MONTH_NAMES[read.month - 1]} {read.day}, {read.year}"


def month_label(value) -> str:
    """A month-start date -> ``"April 2026"``. Month links are month starts
    (``core.report_ops_views._month_param``); this names one readably."""
    read = _as_date(value)
    if read is None:
        return "" if value is None else str(value)
    return f"{MONTH_NAMES[read.month - 1]} {read.year}"


def range_label(start, end) -> str:
    """One inclusive span named the way a person reads it:
    ``April 1–30, 2026``, ``April 1–5, 2026``, ``March 30, 2026 – April 5, 2027``
    or ``April 30, 2026`` when the span is a single day."""
    first, last = _as_date(start), _as_date(end)
    if first is None or last is None:
        return f"{start} through {end}"
    if first == last:
        return date_label(first)
    if first.year == last.year:
        if first.month == last.month:
            return (f"{MONTH_NAMES[first.month - 1]} {first.day}"
                    f"–{last.day}, {first.year}")
        return (f"{MONTH_NAMES[first.month - 1]} {first.day}"
                f" – {MONTH_NAMES[last.month - 1]} {last.day}, {first.year}")
    return f"{date_label(first)} – {date_label(last)}"


def window_label(request: dict) -> dict:
    """Readable and ISO names for the window one accepted request selected.

    ``iso`` keeps the exact phrasing the accepted report pages, their links and
    their tests use today ("2026-04-01 through 2026-04-30 inclusive",
    "as of 2026-04-30"), so a readable label is added to a report rather than
    substituted for the scope statement the report already carried.
    """
    window = request["economic_window"]
    mode = request["mode"]
    short, includes = SCOPE_MODE_LABELS[mode]
    single = window["start"] == window["end"]
    if mode == SCOPE_MODE_AS_OF:
        iso = f"as of {window['end']}"
    else:
        iso = f"{window['start']} through {window['end']} inclusive"
    return {
        "version": REPORT_DATES_VERSION,
        "mode": mode,
        "mode_label": short,
        "mode_includes": includes,
        "readable": range_label(window["start"], window["end"]),
        "iso": iso,
        "start": window["start"],
        "end": window["end"],
        "days": window["days"],
        "is_single_day": single,
        "is_cutoff": mode == SCOPE_MODE_AS_OF,
    }


def span_label(span: dict) -> dict:
    """Readable and ISO names for a coverage span (the selected-window judgment
    or the cumulative span) produced by the accepted coverage readers.

    A span that is not a real span — a coverage judgment that does not apply,
    or one the accepted reader reported as unavailable — returns ``None`` so the
    page says nothing about a span it was never given, rather than dressing up
    a missing span as a date range.
    """
    if not isinstance(span, dict) or "start" not in span or "end" not in span:
        return None
    short, includes = SCOPE_MODE_LABELS[SCOPE_MODE_RANGE]
    return {
        "version": REPORT_DATES_VERSION,
        "readable": range_label(span["start"], span["end"]),
        "iso": f"{span['start']} through {span['end']}",
        "start": span["start"],
        "end": span["end"],
        "days": span.get("days"),
        "mode_label": short,
        "mode_includes": includes,
    }


def as_of_label(value) -> str:
    """One balance date shown both ways: ``April 30, 2026 (2026-04-30)``.

    The aging and financial-position pages head themselves with a single date;
    the readable form leads and the ISO form stays beside it so the date the
    report read is still exactly the date a comparison or an export names.
    """
    read = _as_date(value)
    if read is None:
        return "" if value is None else str(value)
    return f"{date_label(read)} ({read.isoformat()})"


def modes_for_form() -> tuple:
    """The scope choices the scope control offers, in the order the accepted
    request lists them: activity over a range first, one balance date second."""
    return tuple({"value": mode, "label": SCOPE_MODE_LABELS[mode][0],
                  "includes": SCOPE_MODE_LABELS[mode][1]}
                 for mode in SCOPE_MODES)
