"""M11-003 coverage notices: a compact, honest restatement of the coverage
reads a report page already made.

Controlling documents: ``M11_TICKETS.md`` 003 (input "Existing evidence and
opening history → compact impact, affected accounts and next action, details
in disclosure"; independent acceptance "Missing opening history stays visible.
Changing April to all dates explains why May notices appear. Out-of-window
issues never shown as resolved") and the milestone boundary ("Change
presentation and navigation only. Preserve existing reporting services, cash
basis, exact amounts, coverage, export and as-of semantics"),
``M0_REPORTS.md`` §Common controls (every report shows its coverage status),
``M7_001_TICKET.md`` / ``core.report_coverage`` (the accepted reader: reason
kinds, account judgments, and the rule that a coverage label never changes an
amount and an amount never closes a gap), ``DEC-M6-ANCHOR-001`` (a verified
opening checkpoint anchors a balance on its closing date only), and
``M11_001_BASELINE.md`` (the captured figures and coverage labels this slice
must not move).

What this module does
---------------------
It turns the coverage dicts the view already computed —
``report["coverage"]`` (the selected window) and ``report["cumulative_coverage"]``
(the carried-in span) — into one notice per existing reason: a concise impact
sentence, the affected account and dates, a specific next step naming the
existing screen that handles it, and the accepted reader's own full detail and
record evidence kept for the disclosure. It is a restatement, never a second
judgment:

* every reason keeps the reader's own ``kind`` code and record identities
  (account id, dates, movement/capture/legacy ids, journal entry ids) —
  unchanged, so M11-004 can turn those identities into filtered review links;
* nothing is dropped, renamed, merged or resolved here: a notice only ever
  says what is open, and a Complete label is restated as a statement about
  the judged span only — dates outside it are not judged and never claimed
  resolved;
* the opening-history facts (the checkpoint-anchors-only-its-own-date rule and
  the reader's own note when the carried-in span cannot be judged) are kept
  outside the disclosure, so they stay visible even when the evidence is
  collapsed;
* whether that carried-in span reaches dates outside the selected window is
  decided here by comparing the dates (``_span_relation``): only a span that
  starts *before* the selected start puts dates outside the window, so a book
  whose earliest posted event falls on or after the window's first date is
  never described as holding partly-outside history.

M11-004 adds a plain GET ``resolution`` to each notice: the 003 record
identities become a filtered existing review screen with a safe return to the
same report, or an explicit evidence-only/stale statement when no safe target
exists. Target identity checks here only decide whether a link is safe to
offer; they never re-judge coverage, change an amount or write anything.

Boundary: presentation and navigation only. This module reads target record
identities to avoid stale links, judges no coverage, chooses no scope, and
changes no amount; the wording keys on the existing reason codes from
``core.statement_coverage`` and ``core.report_coverage``.
"""

from __future__ import annotations

from datetime import date as _date

from . import report_dates, report_links
from .models import (
    ExpenseCapture,
    FinancialAccount,
    LegacyInvoice,
    StatementMovement,
)
from .report_coverage import (
    REASON_LEGACY_OUTSIDE_STATEMENT_COVERAGE,
    REASON_UNRESOLVED_REGISTER_ROWS,
    REASON_UNREVIEWED_EXPENSE_CAPTURES,
)
from .statement_coverage import (
    GAP_AFTER_CHECKPOINT,
    GAP_AFTER_COVERAGE,
    GAP_BEFORE_CHECKPOINT,
    GAP_BEFORE_FIRST_COVERAGE,
    GAP_BETWEEN_COVERAGE,
    GAP_NO_COVERAGE,
    GAP_STALE_REVIEW,
    GAP_UNKNOWN_LINEAGE,
)

NOTICE_VERSION = "m11-003-coverage-notices-1"

#: One concise impact per accepted reason kind. The kinds themselves are the
#: accepted readers' vocabulary (``core.statement_coverage`` and
#: ``core.report_coverage``) and are never renamed here.
IMPACT_BY_KIND = {
    GAP_STALE_REVIEW: (
        "A stored review covers these dates, but its evidence no longer "
        "matches the current records, so they cannot be treated as verified."),
    GAP_UNKNOWN_LINEAGE: (
        "A stored review or checkpoint covers these dates, but its saved "
        "evidence cannot be read, so they cannot be treated as verified."),
    GAP_BEFORE_CHECKPOINT: (
        "These earlier dates sit on or before the verified opening "
        "checkpoint; the checkpoint anchors only its own closing date, so "
        "this carried-in history is unreviewed."),
    GAP_AFTER_CHECKPOINT: (
        "These dates sit between the verified checkpoint and the first "
        "reviewed coverage; no reviewed statement reaches them."),
    GAP_BEFORE_FIRST_COVERAGE: (
        "These dates precede this account's first reviewed coverage; "
        "nothing reviewed reaches them."),
    GAP_BETWEEN_COVERAGE: (
        "These dates sit between two reviewed coverage ranges; no reviewed "
        "statement bridges them."),
    GAP_AFTER_COVERAGE: (
        "Reviewed coverage stops before these dates; they are not reviewed."),
    GAP_NO_COVERAGE: (
        "This account has no reviewed statement coverage for any of these "
        "dates."),
    REASON_UNRESOLVED_REGISTER_ROWS: (
        "Register rows in this window still await your decision and can "
        "still change postings."),
    REASON_UNREVIEWED_EXPENSE_CAPTURES: (
        "Captured expenses in this window are unreviewed and can still "
        "become postings."),
    REASON_LEGACY_OUTSIDE_STATEMENT_COVERAGE: (
        "Legacy invoices still have unresolved review or payment history "
        "that may reach into this window."),
}

#: One specific next step per accepted reason kind, naming the existing
#: screen that handles it by name. M11-004 turns these into links; here the
#: step is stated outright so the notice is actionable on its own.
NEXT_STEP_BY_KIND = {
    GAP_STALE_REVIEW: (
        "Re-reconcile this period on the account's reconcile page so its "
        "evidence is checked against the current records."),
    GAP_UNKNOWN_LINEAGE: (
        "Open the account's coverage page, then re-reconcile the period "
        "whose saved evidence cannot be read."),
    GAP_BEFORE_CHECKPOINT: (
        "Reconcile the statements covering these earlier dates, or run the "
        "backfill queue for this account, so the carried-in history becomes "
        "reviewed."),
    GAP_AFTER_CHECKPOINT: (
        "Reconcile the statements covering these dates on the account's "
        "reconcile page, so the gap between the checkpoint and the reviewed "
        "coverage closes."),
    GAP_BEFORE_FIRST_COVERAGE: (
        "Reconcile the statements covering these dates on the account's "
        "reconcile page."),
    GAP_BETWEEN_COVERAGE: (
        "Reconcile the statements covering these dates on the account's "
        "reconcile page, so the two reviewed ranges connect."),
    GAP_AFTER_COVERAGE: (
        "Reconcile the statements covering these dates on the account's "
        "reconcile page."),
    GAP_NO_COVERAGE: (
        "Import and reconcile the statements covering these dates on the "
        "account's reconcile page."),
    REASON_UNRESOLVED_REGISTER_ROWS: (
        "Open the account's register page and decide each flagged row; the "
        "row ids are in the details."),
    REASON_UNREVIEWED_EXPENSE_CAPTURES: (
        "Open each pending capture on the expense review page and confirm "
        "or correct it; the capture ids are in the details."),
    REASON_LEGACY_OUTSIDE_STATEMENT_COVERAGE: (
        "Open each legacy invoice in the Legacy invoice archive and record its "
        "payment history; the invoice ids are in the details."),
}

#: A kind the accepted readers may add later still gets its own detail shown
#: with a generic step, never a silent drop.
FALLBACK_NEXT_STEP = (
    "Open the account's coverage page to see what is open, then reconcile "
    "or backfill the named dates.")

#: The reason fields a notice must carry unchanged for the M11-004
#: resolution links. Anything the reader recorded stays addressable.
IDENTITY_KEYS = (
    "kind", "account_id", "account_name", "ownership", "scope_group",
    "start", "end", "days", "date_scope", "receipt_dates",
    "movement_ids", "capture_ids", "legacy_invoice_ids",
    "business_activity_kinds",
)

#: The reader fields that are evidence for the disclosure.
EVIDENCE_KEYS = (
    "activity_on_uncovered_dates", "movement_ids", "capture_ids",
    "legacy_invoice_ids", "business_activity_kinds",
)


STATEMENT_GAP_KINDS = (
    GAP_STALE_REVIEW, GAP_UNKNOWN_LINEAGE, GAP_BEFORE_CHECKPOINT,
    GAP_AFTER_CHECKPOINT, GAP_BEFORE_FIRST_COVERAGE, GAP_BETWEEN_COVERAGE,
    GAP_AFTER_COVERAGE, GAP_NO_COVERAGE,
)

#: Wording for a notice whose only actionable content is the record evidence
#: already shown in its disclosure. It never implies opening a link resolves it.
EVIDENCE_ONLY_NOTE = (
    "No specific review action is available for this notice. Reading the "
    "details or following an evidence link changes no coverage, posting or "
    "amount and never clears this warning."
)


def coverage_notices(report: dict, *, return_to: str = "") -> dict:
    """Restate the report's two coverage reads as notices. Presentation only;
    see the module docstring. Consumes the dicts the view already built
    (``core.report_ledger.report_shell`` output) and adds no judgment."""
    coverage = report.get("coverage") or {}
    window = report["request"]["economic_window"]
    safe_return = report_links.safe_return_value(return_to)
    notices = [_notice(reason, "window", window, safe_return)
               for reason in coverage.get("reasons", [])]
    return {
        "version": NOTICE_VERSION,
        "status_label": coverage.get("status_label"),
        "notices": notices,
        "opening": _opening(report.get("cumulative_coverage"), window,
                            safe_return),
    }


def _notice(reason: dict, scope: str, window: dict,
            return_to: str = "") -> dict:
    """One accepted coverage reason as a notice: impact, affected account,
    next step, the reader's own detail and evidence for the disclosure, and
    M11-004's read-only resolution link (or an explicit stale/evidence-only
    statement)."""
    kind = reason.get("kind")
    impact = IMPACT_BY_KIND.get(kind) or reason.get("detail") or (
        "The coverage reader reported an open item on these dates.")
    start, end = reason.get("start"), reason.get("end")
    return {
        "scope": scope,
        "kind": kind,
        "impact": impact,
        "next_step": NEXT_STEP_BY_KIND.get(kind, FALLBACK_NEXT_STEP),
        "detail": reason.get("detail", ""),
        "account_name": reason.get("account_name"),
        "account_id": reason.get("account_id"),
        "dates_readable": report_dates.range_label(start, end),
        "start": start,
        "end": end,
        "days": reason.get("days"),
        "inside_window": _overlaps(start, end, window),
        "evidence": {key: reason[key] for key in EVIDENCE_KEYS
                     if reason.get(key)},
        "identity": {key: reason[key] for key in IDENTITY_KEYS
                     if key in reason},
        "resolution": _resolution(reason, return_to),
    }


def _opening(cumulative: dict | None, window: dict,
             return_to: str = "") -> dict | None:
    """The carried-in-history section. The reader's own note and the
    checkpoint-anchor rule stay outside the disclosure so missing opening
    history never hides behind collapsed evidence."""
    if cumulative is None:
        return None
    notices = [_notice(reason, "cumulative", window, return_to)
               for reason in cumulative.get("reasons", [])]
    claims = cumulative.get("claims")
    return {
        "applies": cumulative.get("applies"),
        "status_label": cumulative.get("status_label"),
        "span": cumulative.get("scope"),
        "span_relation": _span_relation(cumulative.get("scope"), window),
        "note": cumulative.get("note"),
        "claims": claims,
        "claim_lines": _claim_lines(claims),
        "notices": notices,
    }


def _span_relation(span, window: dict) -> dict:
    """Where the carried-in span sits against the selected window, by ISO date.

    The ledger's own ``spans_selected_window`` flag answers a narrower question:
    whether the span *starts on* the window's first date. The page's claim is
    about a different thing — whether the carried-in dates reach outside the
    window the owner selected — so it is decided here by comparing the dates:

    * earliest posted event **before** the selected start → the span does reach
      dates outside the window, and the page says so;
    * **on** the selected start → the span covers the window from its first
      date; nothing sits outside it;
    * **after** the selected start → the span lies wholly inside the window:
      nothing was posted earlier than the window, so the page must not claim
      partly-outside dates;
    * no span, or any date that cannot be read as an exact ISO date → no claim
      is made at all, and the reader's own missing-history note stays what the
      owner sees.

    This is a comparison of dates the accepted reader already produced; it
    judges no coverage and resolves nothing.
    """
    relation = {"known": False, "earliest": None, "window_start": None,
                "position": "unknown", "spans_window": False,
                "starts_before_window": False, "starts_inside_window": False}
    if not isinstance(span, dict) or not isinstance(window, dict):
        return relation
    earliest_raw, span_end_raw = span.get("start"), span.get("end")
    window_start_raw, window_end_raw = window.get("start"), window.get("end")
    earliest, span_end = _iso_date(earliest_raw), _iso_date(span_end_raw)
    window_start, window_end = _iso_date(window_start_raw), _iso_date(window_end_raw)
    if None in (earliest, span_end, window_start, window_end):
        return relation
    relation.update({"known": True, "earliest": earliest_raw,
                     "window_start": window_start_raw})
    relation["spans_window"] = (earliest <= window_start
                                and span_end >= window_end)
    if earliest < window_start:
        relation["position"] = "before-window"
        relation["starts_before_window"] = True
    elif earliest == window_start:
        relation["position"] = "at-window-start"
        relation["starts_inside_window"] = True
    else:
        relation["position"] = "inside-window"
        relation["starts_inside_window"] = True
    return relation


def _resolution(reason: dict, return_to: str) -> dict:
    """Map the 003 issue identities to one existing GET review screen.

    Every link is a plain GET anchor carrying the record ids or dates the
    accepted readers already recorded and a validated local report return.
    A target is offered only when its referenced account/records still exist;
    missing and partly missing targets are stated plainly so stale notices
    never become dead or misleading links. Nothing here opens, posts,
    reconciles, applies or clears anything.
    """
    kind = reason.get("kind")
    if kind in STATEMENT_GAP_KINDS:
        return _statement_resolution(reason, return_to)
    if kind == REASON_UNRESOLVED_REGISTER_ROWS:
        return _register_resolution(reason, return_to)
    if kind == REASON_UNREVIEWED_EXPENSE_CAPTURES:
        return _expense_resolution(reason, return_to)
    if kind == REASON_LEGACY_OUTSIDE_STATEMENT_COVERAGE:
        return _legacy_resolution(reason, return_to)
    return _evidence_only(EVIDENCE_ONLY_NOTE)


def _statement_resolution(reason: dict, return_to: str) -> dict:
    account_id = _positive_id(reason.get("account_id"))
    start, end = reason.get("start"), reason.get("end")
    if account_id is None:
        return _evidence_only(
            "This coverage notice does not name one account to open. "
            + EVIDENCE_ONLY_NOTE)
    if not _exists(FinancialAccount, account_id):
        return _stale(
            "The account this notice named is no longer in the book, so no "
            "review screen can be opened for it. The coverage statement "
            "stands unchanged; nothing was resolved.")
    if not _bounded_dates(start, end):
        return _evidence_only(
            "This coverage notice does not name a bounded date range to open. "
            + EVIDENCE_ONLY_NOTE)
    primary = report_links.review_url(
        "account_reconcile", args=[account_id],
        params={"period_start": start, "period_end": end},
        return_to=return_to)
    coverage = report_links.review_url(
        "account_coverage", args=[account_id],
        params={"range_start": start, "range_end": end},
        return_to=return_to)
    return {
        "mode": "review",
        "label": "Open the reconcile page for these dates",
        "url": primary,
        "note": (
            "The period dates are prefilled only; the statement balance is "
            "still yours to type, and opening this link changes nothing."),
        "secondary": [{
            "label": "See this account's coverage evidence",
            "url": coverage,
        }],
    }


def _register_resolution(reason: dict, return_to: str) -> dict:
    account_id = _positive_id(reason.get("account_id"))
    if account_id is None:
        return _evidence_only(
            "This notice does not name one account register to open. "
            + EVIDENCE_ONLY_NOTE)
    if not _exists(FinancialAccount, account_id):
        return _stale(
            "The account this notice named is no longer in the book, so its "
            "flagged register rows cannot be opened. Nothing was resolved.")
    ids = _positive_ids(reason.get("movement_ids"))
    if not ids:
        return _evidence_only(
            "This notice does not name specific register rows to open. "
            + EVIDENCE_ONLY_NOTE)
    existing = set(StatementMovement.objects
                   .filter(account_id=account_id, pk__in=ids)
                   .values_list("pk", flat=True))
    present = [value for value in ids if value in existing]
    missing = [value for value in ids if value not in existing]
    if not present:
        return _stale(
            "None of the register rows this notice named is in the account's "
            "register now. They may have been resolved since the report was "
            "read; nothing was changed here.")
    url = report_links.review_url(
        "account_register", args=[account_id],
        params={"movement_ids": ",".join(str(value) for value in present)},
        return_to=return_to)
    return {
        "mode": "review",
        "label": f"Open the {len(present)} flagged register row(s)",
        "url": url,
        "note": _missing_note(
            "register row", missing, "The link opens the rows still present."),
        "secondary": [],
    }


def _expense_resolution(reason: dict, return_to: str) -> dict:
    ids = _positive_ids(reason.get("capture_ids"))
    if not ids:
        return _evidence_only(
            "This notice does not name specific expense captures to open. "
            + EVIDENCE_ONLY_NOTE)
    existing = set(ExpenseCapture.objects
                   .filter(pk__in=ids).values_list("pk", flat=True))
    present = [value for value in ids if value in existing]
    missing = [value for value in ids if value not in existing]
    if not present:
        return _stale(
            "None of the expense captures this notice named is recorded now. "
            "They may have been resolved or removed since the report was "
            "read; nothing was changed here.")
    url = report_links.review_url(
        "expense_capture_list",
        params={"capture_ids": ",".join(str(value) for value in present)},
        return_to=return_to)
    return {
        "mode": "review",
        "label": f"Open the {len(present)} expense capture(s) needing review",
        "url": url,
        "note": _missing_note(
            "expense capture", missing,
            "The link opens the captures still recorded."),
        "secondary": [],
    }


def _legacy_resolution(reason: dict, return_to: str) -> dict:
    ids = _positive_ids(reason.get("legacy_invoice_ids"))
    if not ids:
        return _evidence_only(
            "This notice does not name specific legacy invoices to open. "
            + EVIDENCE_ONLY_NOTE)
    existing = set(LegacyInvoice.objects
                   .filter(pk__in=ids).values_list("pk", flat=True))
    present = [value for value in ids if value in existing]
    missing = [value for value in ids if value not in existing]
    if not present:
        return _stale(
            "None of the legacy invoices this notice named is recorded now. "
            "Nothing was changed or resolved here.")
    url = report_links.review_url(
        "legacy_list",
        params={"invoice_ids": ",".join(str(value) for value in present)},
        return_to=return_to)
    return {
        "mode": "review",
        "label": f"Open the {len(present)} legacy invoice(s) needing review",
        "url": url,
        "note": _missing_note(
            "legacy invoice", missing,
            "The link opens the invoices still recorded."),
        "secondary": [],
    }


def _evidence_only(note: str) -> dict:
    return {"mode": "evidence_only", "label": "", "url": "", "note": note,
            "secondary": []}


def _stale(note: str) -> dict:
    return {"mode": "stale", "label": "", "url": "", "note": note,
            "secondary": []}


def _missing_note(noun: str, missing: list, fallback: str) -> str:
    if not missing:
        return fallback
    return (
        f"{len(missing)} named {noun}(s) ({', '.join(str(v) for v in missing)}) "
        f"no longer exist; {fallback[0].lower() + fallback[1:]}")


def _positive_id(value):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _iso_date(value):
    """The date an exact ``YYYY-MM-DD`` string names, or ``None``."""
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        return _date.fromisoformat(value)
    except ValueError:
        return None


def _bounded_dates(start, end) -> bool:
    if not (isinstance(start, str) and isinstance(end, str)):
        return False
    first, last = _iso_date(start), _iso_date(end)
    if first is None or last is None:
        return False
    return first <= last


def _positive_ids(values) -> list:
    if not isinstance(values, (list, tuple)):
        return []
    out: list = []
    seen: set = set()
    for value in values:
        number = _positive_id(value)
        if number is not None and number not in seen:
            seen.add(number)
            out.append(number)
    return out


def _exists(model, pk: int) -> bool:
    return model.objects.filter(pk=pk).exists()


def _claim_lines(claims) -> list:
    """Plain sentences from the cumulative claims dict for the owner-facing
    disclosure. Internal boolean flags such as ``judged`` stay in the context
    for audit/test use, never as raw keys or True/False text on the page."""
    if not isinstance(claims, dict):
        return []
    return [text for text in claims.values()
            if isinstance(text, str) and text.strip()]


def _overlaps(start, end, window: dict) -> bool:
    """Whether a reason's dates fall inside the selected window. Used only to
    say plainly which judgment a notice came from — never to hide a notice."""
    try:
        return (start <= window["end"] and end >= window["start"])
    except (KeyError, TypeError):
        return False
