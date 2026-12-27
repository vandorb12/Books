"""M7-001 shared report request: one scope every report view must reuse.

Controlling contracts: ``M7_001_TICKET.md`` (build the shared report request:
inclusive economic dates or an as-of date, timezone, basis, included accounts
and generation time; keep financial facts separate from coverage),
``M0_REPORTS.md`` §Common controls and close behavior ("Each report has an
as-of date or inclusive start/end dates, timezone, business/personal scope,
included accounts, report basis, and coverage status. Month and year
comparisons use the same account/category filters on both periods."),
``M7_ROADMAP.md`` M7-001 (one report request; identical filters for
comparisons, drilldowns and report downloads) and DEC-ACC-001 (cash basis is
the default; an issued unpaid invoice never creates cash-basis revenue).

What this module owns
---------------------
``build_report_request`` normalizes one request into a JSON-serializable
record: one inclusive economic date window (a range, or a single as-of date),
a named timezone, the cash basis, a generation time, an optional recorded
knowledge timestamp, and the account scope split into business accounts (the
only ones with a chart link and journal lines), personal funding accounts
(personal registers the owner has shown funding business activity — they
never enter the journal themselves, but their coverage matters to a business
report), and personal accounts with no known business activity (kept out of
business figures and out of coverage triggers, per the accepted M7-001
coverage rule and ``V1_PORTABILITY.md`` rule 6).

``select_journal_lines`` is the shared financial-fact selection every M7
report reads: posted journal lines whose entry's economic date falls inside
the request's inclusive window. It is a derived read, never a second source
of truth, and it never sums personal-only activity because personal-only
activity was never journaled (M6 handoff §5). Reversal and replacement
entries stay selected as posted — a corrected event's net effect is the pair,
and the ledger never rewrites history.

Boundary: no report suite, no remembered views, no saved signoffs, no
coverage judgment here (that is ``core.report_coverage``), no writes.
"""

from __future__ import annotations

from datetime import date, datetime, timezone as dt_timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.db.models import Q
from django.utils import timezone as dj_timezone

from .models import (
    CLIENT_PAYMENT_RECEIVED,
    JOURNAL_STATUS_POSTED,
    OWNERSHIP_BUSINESS,
    ClientPayment,
    ExpenseCorrection,
    ExpenseRefund,
    ExpenseReview,
    FinancialAccount,
    JournalLine,
    LedgerAccount,
)

REPORT_SCOPE_VERSION = "m7-001-report-scope-1"

#: Cash is the accepted default basis (DEC-ACC-001). A management-basis
#: presentation is a report built on the same cash book (M7-002), not a
#: different selection basis here.
REPORT_BASIS_CASH = "cash"
REPORT_BASES = (REPORT_BASIS_CASH,)

REPORT_MODE_RANGE = "range"
REPORT_MODE_AS_OF = "as_of"

#: The kinds of known business activity that make a personal register a
#: personal funding account for coverage purposes (M7_ROADMAP accepted
#: coverage rule: a personal funding account's relevant gap marks the report
#: Partial; a personal account with no known business activity does not).
ACTIVITY_EXPENSE_FUNDING = "expense_funding"
ACTIVITY_EXPENSE_CORRECTION = "expense_correction"
ACTIVITY_PAYMENT_DESTINATION = "payment_destination"
ACTIVITY_REFUND_DESTINATION = "refund_destination"


class ReportScopeError(Exception):
    """Base for every shared-report-scope refusal."""


class ReportScopeInputError(ReportScopeError):
    """The request is malformed: overlapping modes, unordered dates, an
    unknown timezone, a basis outside the accepted contract, or a naive
    timestamp presented as a recorded instant. Nothing is guessed at."""


class ReportScopeAccountMissing(ReportScopeError):
    """A requested account id does not name a tracked account: a report
    scope names real tracked accounts or defaults to all of them, never an
    assumed one."""


def build_report_request(*, start_date=None, end_date=None, as_of=None,
                         basis: str = REPORT_BASIS_CASH,
                         timezone_name: str | None = None,
                         account_ids=None,
                         generation_time=None,
                         knowledge_as_of=None,
                         using: str = "default") -> dict:
    """Build one normalized report request.

    Exactly one date shape is accepted: ``as_of`` alone (a single inclusive
    economic date), or both ``start_date`` and ``end_date`` (an inclusive
    economic date range). A range is inclusive on both ends; comparison
    periods built from the same call reuse these exact filters.

    ``timezone_name`` is an IANA zone name (default: the app's configured
    timezone); it labels the request so a date boundary means the same thing
    in every view and download. ``generation_time`` is when the report is
    generated (a naive datetime is read in the request timezone; an aware one
    is converted). ``knowledge_as_of`` optionally pins the recorded timestamp
    whose saved knowledge the reader may reconstruct; it must not be later
    than the generation time.

    By default the scope includes every tracked account. An explicit
    ``account_ids`` list may omit personal registers without known business
    activity in the window. The whole-business journal selection requires
    coverage of every business account and every relevant funding account.
    """
    start_date = _require_date(start_date, "start_date", allow_none=True)
    end_date = _require_date(end_date, "end_date", allow_none=True)
    as_of = _require_date(as_of, "as_of", allow_none=True)

    if as_of is not None and (start_date is not None or end_date is not None):
        raise ReportScopeInputError(
            "as_of and start_date/end_date are alternatives: a report selects "
            "one inclusive economic window, not two overlapping shapes.")
    if as_of is not None:
        mode = REPORT_MODE_AS_OF
        window_start = window_end = as_of
    else:
        if start_date is None or end_date is None:
            raise ReportScopeInputError(
                "a report range needs both start_date and end_date (inclusive "
                "on both ends), or supply as_of for a single economic date.")
        mode = REPORT_MODE_RANGE
        window_start, window_end = start_date, end_date
    if window_end < window_start:
        raise ReportScopeInputError(
            f"end_date {window_end.isoformat()} falls before start_date "
            f"{window_start.isoformat()}: an economic report window is "
            "inclusive and ordered.")

    if basis != REPORT_BASIS_CASH:
        raise ReportScopeInputError(
            f"report basis {basis!r} is not accepted: cash is the contracted "
            "basis (DEC-ACC-001); other presentations are reports built on "
            "this same cash selection, not a different selection basis.")

    tz_name = timezone_name if timezone_name is not None else settings.TIME_ZONE
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ReportScopeInputError(
            f"unknown timezone {tz_name!r}: a report request names a real "
            "zone so every viewer and export reads the same date boundary.") from None

    generated = _normalize_instant(generation_time, tz, "generation_time") \
        or dj_timezone.now()
    knowledge = _normalize_instant(knowledge_as_of, tz, "knowledge_as_of",
                                   allow_none=True)
    if knowledge is not None and knowledge > generated:
        raise ReportScopeInputError(
            "knowledge_as_of is later than the generation time: a report may "
            "reconstruct what was known at a recorded earlier timestamp, "
            "never at a future one.")

    scope = _account_scope(account_ids, window_start, window_end, using=using)

    return {
        "version": REPORT_SCOPE_VERSION,
        "mode": mode,
        "economic_window": {
            "start": window_start.isoformat(),
            "end": window_end.isoformat(),
            "days": (window_end - window_start).days + 1,
        },
        "timezone": tz_name,
        "basis": basis,
        "generation_time": generated.isoformat(),
        "knowledge_as_of": knowledge.isoformat() if knowledge else None,
        "accounts": scope,
        "claims": {
            "financial_facts_are_separate": (
                "This request selects journal facts; coverage is judged by "
                "core.report_coverage over this same window. A coverage label "
                "never changes a selected amount, and selected amounts never "
                "close a coverage gap."),
            "economic_window_is_inclusive": (
                "start and end are inclusive economic dates. An as-of report "
                "selects exactly one economic date."),
            "knowledge_as_of_note": (
                "knowledge_as_of separates what the economic window selects "
                "from what was known at one recorded timestamp; without it "
                "the request reads today's effective facts only."),
        },
    }


def select_journal_lines(request: dict, *, using: str = "default"):
    """The shared financial-fact selection: posted journal lines whose entry
    economic date lies inside the request's inclusive window.

    Every M7 report view (P&L, trial balance, ledger, position, cash
    movement) must build from exactly this selection so a total, its
    drilldown and its export can never disagree. Reversal and replacement
    entries stay posted and stay selected: a corrected event's effect is its
    whole linked chain, never a silent overwrite. Personal-only activity is
    absent by construction: personal registers have no chart link and no
    journal lines (M6 handoff §5).
    """
    _require_request(request)
    window_start = date.fromisoformat(request["economic_window"]["start"])
    window_end = date.fromisoformat(request["economic_window"]["end"])
    return (JournalLine.objects.using(using)
            .filter(entry__status=JOURNAL_STATUS_POSTED,
                    entry__economic_date__gte=window_start,
                    entry__economic_date__lte=window_end)
            .order_by("entry__economic_date", "entry__id", "id"))


# --- internals ---------------------------------------------------------------


def _require_request(request):
    if not isinstance(request, dict) or request.get("version") != REPORT_SCOPE_VERSION:
        raise ReportScopeInputError(
            "the coverage and fact readers consume a request built by "
            "build_report_request; a hand-assembled dict is not a request.")


def _require_date(value, label: str, *, allow_none: bool = False):
    if value is None and allow_none:
        return None
    if type(value) is not date:
        raise ReportScopeInputError(
            f"{label} must be a date"
            + (" (a naive datetime is not accepted here: an economic date is "
               "a calendar day; pass its time separately)."
               if isinstance(value, datetime) else "."))
    return value


def _normalize_instant(value, tz, label: str, *, allow_none: bool = False):
    """A recorded instant, normalized to UTC.

    None is allowed only when the caller says so. A naive datetime is read
    in the request's timezone (it was written against that wall clock); an
    aware one is converted. A bare date is accepted as the final instant of
    that calendar day in the request timezone, so "as of 2026-05-01" means
    everything recorded through that day.
    """
    if value is None:
        if allow_none:
            return None
        return None
    if type(value) is date:
        naive = datetime(value.year, value.month, value.day, 23, 59, 59, 999999)
        return dj_timezone.make_aware(naive, tz).astimezone(dt_timezone.utc)
    if not isinstance(value, datetime):
        raise ReportScopeInputError(
            f"{label} must be a datetime (or a date meaning the end of that "
            "day in the request timezone).")
    if dj_timezone.is_naive(value):
        return dj_timezone.make_aware(value, tz).astimezone(dt_timezone.utc)
    return value.astimezone(dt_timezone.utc)


def _account_scope(account_ids, window_start: date, window_end: date,
                   *, using: str) -> dict:
    """Split the requested (or all) tracked accounts into the three scopes a
    business report must keep distinct: chart-linked business accounts,
    personal funding accounts with known business activity, and personal
    accounts with none."""
    accounts = list(FinancialAccount.objects.using(using).order_by("pk"))
    requested_ids = None
    if account_ids is not None:
        if isinstance(account_ids, (str, bytes)) or not hasattr(account_ids, "__iter__"):
            raise ReportScopeInputError(
                "account_ids must be a collection of tracked account ids.")
        ids = []
        for raw in account_ids:
            if isinstance(raw, bool) or not isinstance(raw, (int, str)):
                raise ReportScopeInputError(
                    f"invalid account id {raw!r}: an account is named by its "
                    "integer id.")
            try:
                ids.append(int(raw))
            except (TypeError, ValueError) as exc:
                raise ReportScopeInputError(
                    f"invalid account id {raw!r}: {exc}") from exc
        if len(set(ids)) != len(ids):
            raise ReportScopeInputError(
                "account_ids repeats an account: a scope lists each included "
                "account once.")
        missing = set(ids) - {account.pk for account in accounts}
        if missing:
            raise ReportScopeAccountMissing(
                f"No tracked accounts with IDs {sorted(missing)}.")
        requested_ids = ids

    business, funding, excluded = [], [], []
    for account in accounts:
        if account.ownership == OWNERSHIP_BUSINESS:
            link = LedgerAccount.objects.using(using).filter(
                code=f"FA-{account.pk}").first()
            business.append({
                "id": account.pk, "name": account.name,
                "type": account.account_type, "ownership": account.ownership,
                "currency": account.currency, "is_active": account.is_active,
                "ledger_code": link.code if link is not None else None,
                "ledger_label": link.label if link is not None else None,
            })
            continue
        activity = activity_in_window(account.pk, window_start, window_end, using=using)
        entry = {
            "id": account.pk, "name": account.name,
            "type": account.account_type, "ownership": account.ownership,
            "currency": account.currency, "is_active": account.is_active,
            "ledger_code": None,
            "business_activity_kinds": list(activity),
            "activity_in_window": activity,
        }
        (funding if activity else excluded).append(entry)
    if requested_ids is not None:
        omitted = {row["id"] for row in business + funding} - set(requested_ids)
        if omitted:
            raise ReportScopeInputError(
                f"Whole-business reports require coverage for account IDs {sorted(omitted)}.")
        excluded = [row for row in excluded if row["id"] in requested_ids]
    return {
        "requested_ids": requested_ids,
        "business": business,
        "personal_funding": funding,
        "personal_excluded": excluded,
        "scope_note": (
            "Business figures are journaled business activity only. Personal "
            "funding accounts keep their full register for reconciliation but "
            "never contribute personal-only activity or personal balances to "
            "business figures; they are judged for coverage because the owner "
            "has shown them funding business activity. Personal accounts with "
            "no known business activity are reported for transparency and "
            "never trigger a coverage label (M7_ROADMAP accepted rule)."),
    }


def corrections_for_funding_account(account_id, *, using, business_only=False):
    """Find corrections through both the replaced and replacement funding."""
    reviews = ExpenseReview.objects.using(using).filter(funding_account_id=account_id)
    corrections = ExpenseCorrection.objects.using(using)
    replacements = corrections.filter(funding_account_id=account_id)
    if business_only:
        reviews = reviews.filter(business_cents__gt=0)
        replacements = replacements.filter(business_cents__gt=0)
    return corrections.filter(
        Q(pk__in=replacements.values("pk"))
        | Q(target_posting_id__in=reviews.values("posting_record_id"))
        | Q(target_posting_id__in=replacements.values("posting_record_id"))
    )


def activity_in_window(account_id, window_start: date, window_end: date, *, using) -> dict:
    """Find the recorded business activities that make a personal register relevant."""
    window = (window_start, window_end)
    sources = {
        ACTIVITY_EXPENSE_FUNDING: ExpenseReview.objects.using(using).filter(
            funding_account_id=account_id, business_cents__gt=0, capture__capture_date__range=window),
        ACTIVITY_EXPENSE_CORRECTION: corrections_for_funding_account(
            account_id, using=using, business_only=True).filter(effective_date__range=window),
        ACTIVITY_PAYMENT_DESTINATION: ClientPayment.objects.using(using).filter(
            destination_account_id=account_id, status=CLIENT_PAYMENT_RECEIVED, received_on__range=window),
        ACTIVITY_REFUND_DESTINATION: ExpenseRefund.objects.using(using).filter(
            destination_account_id=account_id, business_cents__gt=0, received_on__range=window),
    }
    return {kind: True for kind, records in sources.items() if records.exists()}
