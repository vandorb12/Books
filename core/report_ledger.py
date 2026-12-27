"""M7-002 business ledger reports: trial balance, account activity, cash-basis
P&L, management financial position and business cash movement.

Controlling contracts: ``M7_002_TICKET.md`` (trial balance and account activity
first, then P&L, financial position and cash movement; posted lines and exact
cents; totals linked to journal entries; reversed entries preserved),
``M0_ACCOUNTING_CONTRACT.md`` §Report contracts to test (the contracted report
shapes and the correction rules), ``M0_REPORTS.md`` (the standard suite; "Each
report shows its date range, basis, included accounts, and
history/reconciliation coverage"; a displayed total drills to entries and then
original evidence), and ``M7_ROADMAP.md`` M7-002 (trial balance and general
ledger as the check on the other three; opening balances, date boundaries,
balanced reversals, period movement versus ending balance; card settlement,
reserve transfers and owner flows shown separately from operating cash;
personally funded business activity and books with no tracked business cash
account).

What this module owns
---------------------
One shared read of the posted business journal over the M7-001 request window
(``core.report_scope``), then five derived views over that same read:

* ``ledger_trial_balance`` — per-account opening balances (posted lines with an
  economic date before the window), period movement (exactly the shared
  selection) and ending balances, proving debits equal credits at each level;
* ``account_activity`` — the general ledger for one account: the carried-in
  balance, every posted line in chronological order with a running balance,
  entry links, source references and reversal/replacement lineage;
* ``profit_and_loss`` — the cash-basis P&L over income and expense accounts
  only, naming each excluded group (transfers, card settlement, owner
  contribution/draw, opening/bridge entries, client credits) with its amount;
* ``financial_position`` — business assets, business card liabilities, client
  credits and owner equity including cumulative current earnings, as of the
  window end, balancing from journal lines and excluding personal balances;
* ``cash_movement`` — beginning and ending balances of the tracked business
  cash accounts with movement allocated in exact cents into operating
  receipts/payments, owner flows, transfers and settlement, plus the
  supplemental list of personally funded/received business events; a book with
  no tracked business cash says so instead of showing a zero-flow statement.
  One cash line that funded more than one thing (a receipt carrying service
  revenue and a client credit, or its linked reversal) is split by the exact
  counterpart amounts, never classified whole by whichever counterpart appears
  first; a split the entry's own lines cannot substantiate is held as
  unclassified instead of being guessed.

Every report carries the same request echo (inclusive economic window or as-of
date, timezone, cash basis, generation time, account scope) and two coverage
judgments (``M0_REPORTS.md``: "Each report shows its date range, basis,
included accounts, and history/reconciliation coverage. A 2026 year-to-date or
full-year view remains marked partial until relevant backfill and
reconciliation are complete"):

* the **selected-window** coverage — the M7-001 reader's judgment over the
  window this report's period movement reads;
* the **cumulative-history** coverage — the same reader over the span from the
  earliest posted business event through the as-of date, which is what a
  trial-balance opening band, an ending balance, an account's carried-in
  balance and a financial-position statement are actually built from.

The two are shown apart because they answer different questions: an as-of date
whose window is covered can still rest on carried-in balances drawn from
unreviewed earlier business activity or personal funding, and a reviewed
opening checkpoint anchors a balance on one date without proving any date
before it (``DECISIONS.md`` DEC-M6-ANCHOR-001). Financial facts and coverage
stay apart: a Partial label never changes an amount (``M7_001_TICKET.md``).

Boundary: derived reads only. Nothing here posts, corrects, confirms, merges,
archives or ages; there is no operational aging or close/signoff view (M7-003)
and no export package (M7-004). Money is integer minor units throughout; no
binary float is produced or persisted.
"""

from __future__ import annotations

from datetime import date, datetime

from django.db.models import Min

from . import ledger_cutover as cv
from .models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_SAVINGS,
    JOURNAL_DIRECTION_CREDIT,
    JOURNAL_DIRECTION_DEBIT,
    JOURNAL_STATUS_POSTED,
    LEDGER_CATEGORY_ASSET,
    LEDGER_CATEGORY_EQUITY,
    LEDGER_CATEGORY_EXPENSE,
    LEDGER_CATEGORY_INCOME,
    LEDGER_CATEGORY_LIABILITY,
    LEDGER_ROLE_ASSET_CASH,
    LEDGER_ROLE_EQUITY_CONTRIBUTION,
    LEDGER_ROLE_EQUITY_DRAW,
    LEDGER_ROLE_EQUITY_OPENING,
    LEDGER_ROLE_LIABILITY_CARD,
    LEDGER_ROLE_LIABILITY_CLIENT_CREDIT,
    ClientPayment,
    ExpenseCapture,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    PostingRecord,
)
from .report_coverage import (
    COVERAGE_COMPLETE,
    COVERAGE_PARTIAL,
    REPORT_COVERAGE_VERSION,
    report_coverage,
)
from .report_scope import (
    REPORT_SCOPE_VERSION, ReportScopeError, build_report_request,
    select_journal_lines,
)

REPORT_LEDGER_VERSION = "m7-002-ledger-reports-1"

#: The two coverage scopes a ledger report must keep apart. The window scope
#: judges the dates the report's period movement reads; the cumulative scope
#: judges every date from the earliest posted business event through the
#: as-of date, which is what carried-in balances and cumulative positions rest
#: on (M0_REPORTS: a year-to-date view stays partial until relevant backfill
#: and reconciliation are complete).
COVERAGE_SCOPE_WINDOW = "selected_window"
COVERAGE_SCOPE_CUMULATIVE = "cumulative_history"

#: A tracked business cash account is a business-owned checking or savings
#: register with a chart link (M0_ACCOUNTING_CONTRACT: cash movement reconciles
#: "included business cash accounts").
TRACKED_CASH_TYPES = (ACCOUNT_TYPE_CHECKING, ACCOUNT_TYPE_SAVINGS)

#: Cash-movement buckets (M0_ACCOUNTING_CONTRACT "Cash movement": operating
#: receipts/payments, owner flows and transfers identified separately; a
#: reserve transfer changes cash location, not total cash or profit).
BUCKET_OPENING = "opening_or_bridge"
BUCKET_OPERATING_RECEIPT = "operating_receipt"
BUCKET_OPERATING_PAYMENT = "operating_payment"
BUCKET_CARD_SETTLEMENT = "card_settlement"
BUCKET_INTERNAL_TRANSFER = "internal_transfer"
BUCKET_OWNER_FLOW = "owner_flow"
BUCKET_CLIENT_CREDIT = "client_credit"
BUCKET_UNCLASSIFIED = "unclassified_needs_review"
BUCKET_ORDER = (BUCKET_OPERATING_RECEIPT, BUCKET_OPERATING_PAYMENT,
                BUCKET_OWNER_FLOW, BUCKET_INTERNAL_TRANSFER,
                BUCKET_CARD_SETTLEMENT, BUCKET_CLIENT_CREDIT,
                BUCKET_OPENING, BUCKET_UNCLASSIFIED)
BUCKET_LABELS = {
    BUCKET_OPERATING_RECEIPT: "operating receipt",
    BUCKET_OPERATING_PAYMENT: "operating payment",
    BUCKET_OWNER_FLOW: "owner flow",
    BUCKET_INTERNAL_TRANSFER: "transfer between tracked business accounts",
    BUCKET_CARD_SETTLEMENT: "business card settlement",
    BUCKET_CLIENT_CREDIT: "client credit movement",
    BUCKET_OPENING: "opening or bridge position (balance-only)",
    BUCKET_UNCLASSIFIED: "unclassified — needs owner review",
}

#: Supplemental business events that never moved a tracked business cash
#: account (M7_ROADMAP M7-002: "Cover personally funded business activity").
FUNDED_EXPENSE = "personally_funded_expense"
FUNDED_CARD_SETTLEMENT = "personally_funded_card_settlement"
RECEIVED_PAYMENT = "personally_received_business_payment"
CARD_CHARGE = "business_card_charge_no_cash_movement"
OTHER_NO_CASH = "business_event_without_business_cash_movement"
SUPPLEMENTAL_LABELS = {
    FUNDED_EXPENSE: "business expense paid with personal funds",
    FUNDED_CARD_SETTLEMENT: "business card paid from a personal account",
    RECEIVED_PAYMENT: "business payment received into a personal account",
    CARD_CHARGE: "business card charge (expense at charge; settlement later)",
    OTHER_NO_CASH: "business event with no tracked business cash movement",
}

ENTRY_TYPE_LABELS = {
    "normal": "Posting",
    "correction": "Correction",
    "reversal": "Reversal",
    "opening": "Opening position",
    "bridge": "Opening bridge",
}


class ReportLedgerError(Exception):
    """Base for every ledger-report refusal."""


class ReportLedgerInputError(ReportLedgerError):
    """The request is not a request built by ``build_report_request``, its
    coverage was not produced by ``report_coverage``, or the report names an
    account that does not exist in the chart. Nothing is guessed at."""


class ReportLedgerAccountMissing(ReportLedgerInputError):
    """No chart account carries that code."""


# --- shared read of the posted journal ----------------------------------------


def _require_request(request):
    if not isinstance(request, dict) or request.get("version") != REPORT_SCOPE_VERSION:
        raise ReportLedgerInputError(
            "the ledger reports consume a request built by "
            "core.report_scope.build_report_request; a hand-assembled dict is "
            "not a report request.")
    try:
        start = date.fromisoformat(request["economic_window"]["start"])
        end = date.fromisoformat(request["economic_window"]["end"])
    except (KeyError, TypeError, ValueError):
        raise ReportLedgerInputError(
            "the report request carries no readable inclusive economic window.") \
            from None
    return start, end


def _resolve_coverage(request: dict, coverage, using: str) -> dict:
    """Coverage is the M7-001 reader's judgment over the same request. A caller
    that already computed it (a view showing several reports at once) may pass
    it in; a hand-written label, or a judgment taken over a different window,
    is refused rather than trusted."""
    if coverage is None:
        return report_coverage(request, using=using)
    if not isinstance(coverage, dict) or coverage.get("version") != REPORT_COVERAGE_VERSION:
        raise ReportLedgerInputError(
            "a report may only carry coverage produced by "
            "core.report_coverage.report_coverage over the same request.")
    carried = coverage.get("request") or {}
    if (carried.get("mode") != request["mode"]
            or carried.get("economic_window") != request["economic_window"]):
        raise ReportLedgerInputError(
            "the coverage carried by this report was judged over a different "
            "window or mode than the report's own facts: a report may not "
            "borrow another report's coverage label.")
    return coverage


def _coverage_view(coverage: dict) -> dict:
    """The coverage facts a report shows: status, every reason, and a condensed
    per-account row. Condensing never renames a reason or drops one."""
    status = coverage["coverage_status"]
    label = {COVERAGE_COMPLETE: "Complete", COVERAGE_PARTIAL: "Partial"}.get(status, status)
    return {
        "status": status,
        "status_label": label,
        "reasons": coverage["reasons"],
        "accounts": [{
            "id": row["id"], "name": row["name"], "type": row["type"],
            "ownership": row["ownership"], "scope_group": row["scope_group"],
            "ledger_code": row["ledger_code"],
            "triggers_coverage": row["triggers_coverage"],
            "checkpoint_status": row["checkpoint_status"],
            "gap_count": len(row["gaps"]),
            "gaps": row["gaps"],
            "reviewed_periods": row["reviewed_periods"],
            "coverage_bounds": row["coverage_bounds"],
        } for row in coverage["accounts"]],
        "claims": coverage["claims"],
    }


def _earliest_business_history(request: dict, *, using: str) -> date | None:
    """The earliest economic date a posted business *event* carries on or
    before this report's as-of date, or ``None`` when the book holds none.

    Balance-only opening and bridge entries are skipped on purpose: a reviewed
    opening checkpoint is a balance anchor that establishes no covered date and
    no economic event of its own (DEC-M6-ANCHOR-001), so it neither begins the
    cumulative history a carried-in balance rests on nor proves any of it.
    Entries dated after the as-of date are outside a cumulative position.
    """
    _, end = _require_request(request)
    balance_only_ids = list(cv.balance_only_lineage(using=using))
    return (JournalEntry.objects.using(using)
            .filter(status=JOURNAL_STATUS_POSTED, economic_date__lte=end)
            .exclude(pk__in=balance_only_ids)
            .aggregate(first=Min("economic_date"))["first"])


def cumulative_coverage(request: dict, *, using: str = "default") -> dict:
    """Coverage over the whole span the report's carried-in balances read.

    The window coverage answers "is this window reconciled?". This answers the
    question a trial-balance opening band, an ending balance, an account's
    carried-in balance or a financial position actually depends on: is every
    date from the earliest posted business event through the as-of date
    covered? It runs the accepted M7-001 reader over that span, so the reason
    vocabulary, the account judgments and the personal-funding rule are the
    same reader's, never a second opinion invented here.
    """
    start, end = _require_request(request)
    earliest = _earliest_business_history(request, using=using)
    if earliest is None:
        return {
            "applies": False,
            "scope": None,
            "status": None,
            "status_label": "No cumulative history",
            "reasons": [],
            "accounts": [],
            "note": ("No business event has been posted on or before "
                     f"{end.isoformat()}. Opening positions may still carry "
                     "balances. Their prior history has not been established "
                     "by this coverage check."),
            "claims": _cumulative_claims(end, judged=False),
        }
    try:
        cumulative_request = build_report_request(
            start_date=earliest, end_date=end,
            basis=request["basis"], timezone_name=request["timezone"],
            account_ids=request["accounts"]["requested_ids"],
            generation_time=datetime.fromisoformat(request["generation_time"]),
            knowledge_as_of=(datetime.fromisoformat(request["knowledge_as_of"])
                             if request.get("knowledge_as_of") else None),
            using=using)
    except ReportScopeError as exc:
        return {
            "applies": False,
            "scope": None,
            "status": None,
            "status_label": "Cumulative coverage unavailable",
            "reasons": [],
            "accounts": [],
            "note": (f"The cumulative span {earliest.isoformat()} through "
                     f"{end.isoformat()} cannot be judged with this request's "
                     f"account scope: {exc} A report reports the missing "
                     "judgment instead of showing only the friendlier window "
                     "label."),
            "claims": _cumulative_claims(end, judged=False),
        }
    view = _coverage_view(report_coverage(cumulative_request, using=using))
    view.update({
        "applies": True,
        "scope": {
            "kind": COVERAGE_SCOPE_CUMULATIVE,
            "start": earliest.isoformat(),
            "end": end.isoformat(),
            "days": (end - earliest).days + 1,
            "spans_selected_window": (earliest == start),
        },
        "claims": _cumulative_claims(end, judged=True),
    })
    return view


def _cumulative_claims(end: date, *, judged: bool) -> dict:
    """What the cumulative scope does and does not claim, stated outright."""
    return {
        "what_this_scope_judges": (
            "Every date from the earliest posted business event through "
            f"{end.isoformat()} — the span a carried-in balance, an opening "
            "band, an ending balance and a financial position are built from, "
            "not just the dates inside the selected window."),
        "checkpoint_is_not_history": (
            "A reviewed opening checkpoint anchors a balance on its closing "
            "date. It establishes no covered date before it, so a Complete "
            "window label never proves the earlier history the carried-in "
            "figures rest on."),
        "window_label_is_not_cumulative": (
            "The two labels answer different questions and are never merged: "
            "a Complete window with a Partial cumulative span is an honest "
            "report of a covered window over uncovered earlier activity."),
        "judged": judged,
        "financial_facts_are_separate": (
            "This judgment never changes a posted amount, and a posted amount "
            "never closes a gap."),
    }


def report_shell(kind: str, request: dict, coverage: dict,
                 cumulative: dict | None = None) -> dict:
    """Every report shows the same scope and both coverage scopes (M0_REPORTS:
    date range, basis, included accounts, coverage status)."""
    scope = request["accounts"]
    return {
        "version": REPORT_LEDGER_VERSION,
        "kind": kind,
        "request": {
            "mode": request["mode"],
            "economic_window": request["economic_window"],
            "timezone": request["timezone"],
            "basis": request["basis"],
            "generation_time": request["generation_time"],
            "knowledge_as_of": request["knowledge_as_of"],
            "requested_account_ids": scope["requested_ids"],
            "business_accounts": [
                {"id": row["id"], "name": row["name"], "type": row["type"],
                 "ledger_code": row["ledger_code"]} for row in scope["business"]],
            "personal_funding_accounts": [
                {"id": row["id"], "name": row["name"], "type": row["type"],
                 "business_activity_kinds": row["business_activity_kinds"]}
                for row in scope["personal_funding"]],
            "personal_excluded_accounts": [
                {"id": row["id"], "name": row["name"], "type": row["type"]}
                for row in scope["personal_excluded"]],
            "scope_note": scope["scope_note"],
        },
        "coverage": _coverage_view(coverage),
        "cumulative_coverage": cumulative,
        "coverage_scopes": {
            "window": {"kind": COVERAGE_SCOPE_WINDOW,
                       **request["economic_window"]},
            "cumulative": (cumulative or {}).get("scope"),
        },
    }


def _natural_is_debit(category: str) -> bool:
    """Assets and expenses normally carry a debit balance; liabilities, equity
    and income a credit balance. This only chooses the display direction; the
    journal lines themselves are never reinterpreted."""
    return category in (LEDGER_CATEGORY_ASSET, LEDGER_CATEGORY_EXPENSE)


def _entry_type_label(entry: dict) -> str:
    label = ENTRY_TYPE_LABELS.get(entry["entry_type"], entry["entry_type"])
    if entry["balance_only"] and entry["entry_type"] not in ("opening", "bridge"):
        root = ENTRY_TYPE_LABELS.get(entry["balance_only_root_type"],
                                     "balance-only checkpoint")
        return f"{label} of the {root.lower()}"
    return label


def _source_links(entry: dict, *, using: str) -> list:
    """The original records an entry was posted from, named for drilldown.

    Only a recognized reference kind naming a record that still exists is
    resolved; anything else is shown as its recorded reference, never as an
    invented fact. The entry and its references are only read."""
    links: list = []
    for ref in entry["source_refs"] or []:
        if not isinstance(ref, dict) or not ref.get("kind"):
            continue
        kind = str(ref["kind"])
        value = str(ref.get("ref", ""))
        item = {"kind": kind, "ref": value, "label": f"{kind} {value}",
                "account_name": None, "record_id": None}
        try:
            numeric = int(value)
        except (TypeError, ValueError):
            numeric = None
        if kind == "expense_capture" and numeric is not None:
            capture = (ExpenseCapture.objects.using(using)
                       .filter(pk=numeric).select_related("funding_account").first())
            if capture is not None:
                item["record_id"] = capture.pk
                item["label"] = (f"expense capture #{capture.pk} "
                                 f"({capture.vendor or capture.capture_date})")
                if capture.funding_account_id is not None:
                    item["account_name"] = capture.funding_account.name
        elif kind == "m3_receipt" and numeric is not None:
            payment = (ClientPayment.objects.using(using)
                       .filter(pk=numeric).select_related("destination_account").first())
            if payment is not None:
                item["record_id"] = payment.pk
                item["label"] = f"client payment #{payment.pk} ({payment.request_id})"
                if payment.destination_account_id is not None:
                    item["account_name"] = payment.destination_account.name
        links.append(item)
    return links


def _ledger_facts(request: dict, *, using: str) -> dict:
    """One read of the posted business journal feeding every ledger report.

    Two date bands are read deliberately (``M7_PROGRESS.md``: M7-002 consumes
    the shared window for period movement and must also include prior posted
    lines when deriving as-of balances):

    * the period band is exactly ``core.report_scope.select_journal_lines`` —
      posted lines whose entry economic date lies inside the inclusive window;
    * the carried-in band adds the posted lines dated before the window, which
      is what an opening balance is made of (reviewed opening checkpoints,
      balance-only bridges, and any reviewed earlier activity).

    Reversal and replacement entries stay in the read as posted: a corrected
    event's effect is its whole linked chain and nothing here rewrites history
    (M0_ACCOUNTING_CONTRACT §Corrections). Personal-only activity is absent by
    construction: personal registers have no chart link and no journal lines
    (M6_M7_HANDOFF §5).
    """
    start, end = _require_request(request)
    period_lines = list(select_journal_lines(request, using=using)
                        .select_related("entry", "account"))
    carried_lines = list(JournalLine.objects.using(using)
                         .filter(entry__status=JOURNAL_STATUS_POSTED,
                                 entry__economic_date__lt=start)
                         .select_related("entry", "account")
                         .order_by("entry__economic_date", "entry__id", "id"))
    lineage = cv.balance_only_lineage(using=using)

    accounts: dict = {}
    entries: dict = {}
    for line in carried_lines + period_lines:
        entry, account = line.entry, line.account
        in_period = entry.economic_date >= start
        signed = (line.amount_cents if line.direction == JOURNAL_DIRECTION_DEBIT
                  else -line.amount_cents)
        account_row = accounts.get(account.code)
        if account_row is None:
            account_row = accounts[account.code] = {
                "code": account.code, "label": account.label,
                "category": account.category, "role": account.role,
                "currency": account.currency,
                "source_account_id": account.source_account_id,
                "opening_debit_cents": 0, "opening_credit_cents": 0,
                "period_debit_cents": 0, "period_credit_cents": 0,
                "entry_ids": [], "opening_entry_ids": [], "period_entry_ids": [],
                "balance_only_entry_ids": [],
            }
        if line.direction == JOURNAL_DIRECTION_DEBIT:
            if in_period:
                account_row["period_debit_cents"] += line.amount_cents
            else:
                account_row["opening_debit_cents"] += line.amount_cents
        else:
            if in_period:
                account_row["period_credit_cents"] += line.amount_cents
            else:
                account_row["opening_credit_cents"] += line.amount_cents
        if entry.pk not in account_row["entry_ids"]:
            account_row["entry_ids"].append(entry.pk)
        band_ids = (account_row["period_entry_ids"] if in_period
                    else account_row["opening_entry_ids"])
        if entry.pk not in band_ids:
            band_ids.append(entry.pk)
        if entry.pk in lineage:
            if entry.pk not in account_row["balance_only_entry_ids"]:
                account_row["balance_only_entry_ids"].append(entry.pk)

        entry_row = entries.get(entry.pk)
        if entry_row is None:
            balance_only = lineage.get(entry.pk)
            entry_row = entries[entry.pk] = {
                "entry_id": entry.pk,
                "entry_type": entry.entry_type,
                "status": entry.status,
                "economic_date": entry.economic_date,
                "recorded_at": entry.recorded_at,
                "actor": entry.actor,
                "reason": entry.reason,
                "currency": entry.currency,
                "event_key": entry.event_key or None,
                "in_period": in_period,
                "balance_only": balance_only is not None,
                "balance_only_root_type": (balance_only or {}).get("root_type"),
                "reverses_id": entry.reverses_id,
                "replaces_id": entry.replaces_id,
                "reversed_by_ids": [],
                "replaced_by_ids": [],
                "revision": None,
                "source_refs": list(entry.source_refs or []),
                "lines": [],
            }
        entry_row["lines"].append({
            "line_id": line.pk,
            "code": account.code, "label": account.label,
            "category": account.category, "role": account.role,
            "source_account_id": account.source_account_id,
            "direction": line.direction,
            "amount_cents": line.amount_cents,
            "signed_cents": signed,
            "memo": line.memo,
            "in_period": in_period,
        })

    # Correction lineage and posting revision, read once for the whole set.
    entry_ids = list(entries)
    if entry_ids:
        related = (JournalEntry.objects.using(using)
                   .filter(pk__in=entry_ids)
                   .prefetch_related("reversed_by", "replaced_by"))
        for entry in related:
            row = entries.get(entry.pk)
            if row is None:
                continue
            row["reversed_by_ids"] = [e.pk for e in entry.reversed_by.all()]
            row["replaced_by_ids"] = [e.pk for e in entry.replaced_by.all()]
        revisions = (PostingRecord.objects.using(using)
                     .filter(entry_id__in=entry_ids)
                     .values_list("entry_id", "revision"))
        for entry_id, revision in revisions:
            if entry_id in entries:
                entries[entry_id]["revision"] = revision

    for account_row in accounts.values():
        account_row["opening_net_cents"] = (account_row["opening_debit_cents"]
                                            - account_row["opening_credit_cents"])
        account_row["period_net_cents"] = (account_row["period_debit_cents"]
                                           - account_row["period_credit_cents"])
        account_row["ending_net_cents"] = (account_row["opening_net_cents"]
                                           + account_row["period_net_cents"])
        # Cumulative debit/credit columns: an entry's lines all share its economic
        # date, so every posted entry lands wholly in one band and the cumulative
        # totals are the two bands added together.
        account_row["ending_debit_cents"] = (account_row["opening_debit_cents"]
                                             + account_row["period_debit_cents"])
        account_row["ending_credit_cents"] = (account_row["opening_credit_cents"]
                                              + account_row["period_credit_cents"])
        natural_debit = _natural_is_debit(account_row["category"])
        for band in ("opening", "period", "ending"):
            net = account_row[f"{band}_net_cents"]
            account_row[f"{band}_balance_cents"] = (net if natural_debit else -net)
            account_row[f"{band}_debit_balance_cents"] = net if net > 0 else 0
            account_row[f"{band}_credit_balance_cents"] = -net if net < 0 else 0

    return {
        "window_start": start,
        "window_end": end,
        "accounts": accounts,
        "entries": entries,
        "period_line_count": len(period_lines),
        "carried_line_count": len(carried_lines),
    }


def _totals(accounts: dict, band: str) -> dict:
    """Debit/credit control totals for one band, and whether they balance."""
    debit = sum(row[f"{band}_debit_cents"] for row in accounts.values())
    credit = sum(row[f"{band}_credit_cents"] for row in accounts.values())
    debit_balances = sum(row[f"{band}_debit_balance_cents"] for row in accounts.values())
    credit_balances = sum(row[f"{band}_credit_balance_cents"] for row in accounts.values())
    return {
        "debit_cents": debit,
        "credit_cents": credit,
        "balanced": debit == credit,
        "debit_balance_total_cents": debit_balances,
        "credit_balance_total_cents": credit_balances,
        "balances_balanced": debit_balances == credit_balances,
    }


# --- trial balance -------------------------------------------------------------


def ledger_trial_balance(request: dict, *, coverage: dict | None = None,
                         using: str = "default") -> dict:
    """Trial balance over one report request (M0_ACCOUNTING_CONTRACT: "Use all
    active business journal entries, including visible reversal/replacement
    history. Each entry proves debits equal credits").

    Three bands per account, in this order: the opening balance carried in from
    posted lines dated before the window, the period movement (the shared
    selection), and the ending balance. Opening and movement are never merged
    into one unexplained figure, and a balance-only opening/bridge chain is
    named apart from operating movement. Totals link to the entry ids that
    produced them."""
    facts = _ledger_facts(request, using=using)
    coverage = _resolve_coverage(request, coverage, using)
    report = report_shell("trial_balance", request, coverage,
                          cumulative_coverage(request, using=using))

    rows = []
    for code in sorted(facts["accounts"]):
        row = facts["accounts"][code]
        rows.append({
            "code": row["code"], "label": row["label"],
            "category": row["category"], "role": row["role"],
            "source_account_id": row["source_account_id"],
            "currency": row["currency"],
            "opening_debit_cents": row["opening_debit_cents"],
            "opening_credit_cents": row["opening_credit_cents"],
            "opening_balance_cents": row["opening_balance_cents"],
            "period_debit_cents": row["period_debit_cents"],
            "period_credit_cents": row["period_credit_cents"],
            "period_movement_cents": row["period_net_cents"],
            # The same movement expressed in the account's normal balance
            # direction, so ending = opening + this figure for every account.
            "movement_balance_cents": (row["ending_balance_cents"]
                                       - row["opening_balance_cents"]),
            "ending_debit_cents": row["ending_debit_cents"],
            "ending_credit_cents": row["ending_credit_cents"],
            "ending_balance_cents": row["ending_balance_cents"],
            "debit_balance_cents": row["ending_debit_balance_cents"],
            "credit_balance_cents": row["ending_credit_balance_cents"],
            "entry_ids": row["entry_ids"],
            "opening_entry_ids": row["opening_entry_ids"],
            "period_entry_ids": row["period_entry_ids"],
            "balance_only_entry_ids": row["balance_only_entry_ids"],
        })

    report.update({
        "accounts": rows,
        "opening_totals": _totals(facts["accounts"], "opening"),
        "period_totals": _totals(facts["accounts"], "period"),
        "ending_totals": _totals(facts["accounts"], "ending"),
        "entry_count": len(facts["entries"]),
        "balance_only_entry_ids": sorted(
            entry_id for entry_id, row in facts["entries"].items()
            if row["balance_only"]),
        "reversal_entry_ids": sorted(
            entry_id for entry_id, row in facts["entries"].items()
            if row["entry_type"] == "reversal"),
        "correction_entry_ids": sorted(
            entry_id for entry_id, row in facts["entries"].items()
            if row["entry_type"] == "correction"),
        "carried_line_count": facts["carried_line_count"],
        "period_line_count": facts["period_line_count"],
        "claims": {
            "opening_balance_meaning": (
                "An opening balance is the net of posted lines dated before the "
                "window — reviewed opening checkpoints, their bridges and any "
                "reviewed earlier activity. It is not an assumed starting figure."),
            "period_movement_is_the_shared_selection": (
                "Period movement is exactly core.report_scope.select_journal_lines "
                "over this window, so this table, its drilldown and its export "
                "cannot disagree."),
            "ending_equals_opening_plus_movement": (
                "ending balance = opening balance + the movement in the "
                "account's own normal balance direction, for every account, "
                "proved by the balanced control totals."),
            "corrections_remain_visible": (
                "Reversal and replacement entries stay posted and counted; a "
                "corrected event's net effect is the whole linked chain."),
            "opening_band_is_judged_cumulatively": (
                "The opening band is made of posted lines dated before the "
                "window, so the cumulative coverage scope — earliest posted "
                "business event through this window end — is what says whether "
                "those carried-in figures rest on reviewed history. A Complete "
                "window label over a later window does not prove them."),
            "coverage_is_separate": (
                "The coverage label never changes an amount in this table."),
        },
    })
    return report


# --- general ledger / account activity ----------------------------------------


def account_activity(request: dict, ledger_code: str, *,
                     coverage: dict | None = None,
                     using: str = "default") -> dict:
    """Account transactions (general ledger) for one chart account.

    The carried-in balance, then every posted line in chronological order with
    a running balance, each linked to its journal entry; source references and
    the reversal/replacement lineage are shown for every line, so a reopened
    period reads as its whole history rather than as a restated number
    (M0_ACCOUNTING_CONTRACT §Corrections and closed periods)."""
    facts = _ledger_facts(request, using=using)
    coverage = _resolve_coverage(request, coverage, using)
    account_row = facts["accounts"].get(ledger_code)
    if account_row is None:
        # A code with no posted line yet may still be a real chart account; a
        # code that names nothing at all is refused rather than shown empty on
        # a guess.
        chart_account = LedgerAccount.objects.using(using).filter(
            code=ledger_code).first()
        if chart_account is None:
            raise ReportLedgerAccountMissing(
                f"No ledger account with code {ledger_code!r}: an account detail "
                "report names a real chart account.")
        account_row = {
            "code": chart_account.code, "label": chart_account.label,
            "category": chart_account.category, "role": chart_account.role,
            "currency": chart_account.currency,
            "source_account_id": chart_account.source_account_id,
            "opening_debit_cents": 0, "opening_credit_cents": 0,
            "period_debit_cents": 0, "period_credit_cents": 0,
            "ending_debit_cents": 0, "ending_credit_cents": 0,
            "opening_net_cents": 0, "period_net_cents": 0, "ending_net_cents": 0,
            "entry_ids": [], "opening_entry_ids": [], "period_entry_ids": [],
            "balance_only_entry_ids": [],
        }
        for band in ("opening", "period", "ending"):
            account_row[f"{band}_balance_cents"] = 0
            account_row[f"{band}_debit_balance_cents"] = 0
            account_row[f"{band}_credit_balance_cents"] = 0

    report = report_shell("account_activity", request, coverage,
                          cumulative_coverage(request, using=using))
    natural_debit = _natural_is_debit(account_row["category"])
    running = account_row["opening_net_cents"] if natural_debit else -account_row["opening_net_cents"]
    lines = []
    for entry_id in sorted(facts["entries"],
                           key=lambda pk: (facts["entries"][pk]["economic_date"], pk)):
        entry = facts["entries"][entry_id]
        for line in entry["lines"]:
            if line["code"] != account_row["code"]:
                continue
            step = line["amount_cents"] if (
                (line["direction"] == JOURNAL_DIRECTION_DEBIT) == natural_debit
            ) else -line["amount_cents"]
            if line["in_period"]:
                running += step
                lines.append({
                    "line_id": line["line_id"],
                    "entry_id": entry["entry_id"],
                    "economic_date": entry["economic_date"],
                    "recorded_at": entry["recorded_at"],
                    "entry_type": entry["entry_type"],
                    "type_label": _entry_type_label(entry),
                    "balance_only": entry["balance_only"],
                    "actor": entry["actor"],
                    "reason": entry["reason"],
                    "event_key": entry["event_key"],
                    "revision": entry["revision"],
                    "direction": line["direction"],
                    "amount_cents": line["amount_cents"],
                    "movement_cents": step,
                    "memo": line["memo"],
                    "running_balance_cents": running,
                    "reverses_id": entry["reverses_id"],
                    "replaces_id": entry["replaces_id"],
                    "reversed_by_ids": entry["reversed_by_ids"],
                    "replaced_by_ids": entry["replaced_by_ids"],
                    "source_links": _source_links(entry, using=using),
                })

    report.update({
        "account": {
            "code": account_row["code"], "label": account_row["label"],
            "category": account_row["category"], "role": account_row["role"],
            "currency": account_row["currency"],
            "source_account_id": account_row["source_account_id"],
        },
        "beginning_balance_cents": account_row["opening_balance_cents"],
        "beginning_entry_ids": list(account_row["opening_entry_ids"]),
        "movement_debit_cents": account_row["period_debit_cents"],
        "movement_credit_cents": account_row["period_credit_cents"],
        "movement_net_cents": account_row["period_net_cents"],
        "movement_balance_cents": (account_row["ending_balance_cents"]
                                   - account_row["opening_balance_cents"]),
        "ending_balance_cents": account_row["ending_balance_cents"],
        "lines": lines,
        "balance_only_entry_ids": account_row["balance_only_entry_ids"],
        "claims": {
            "balance_direction": (
                "Balances are shown in the account's normal direction "
                f"({'debit' if natural_debit else 'credit'}); the posted lines "
                "themselves are never reinterpreted."),
            "carried_in_balance": (
                "The beginning balance is the net of every posted line dated "
                "before the window, including the reviewed opening checkpoint "
                "and any balance-only bridge."),
            "carried_in_balance_is_judged_cumulatively": (
                "This ledger runs forward from that carried-in balance, so the "
                "cumulative coverage scope — earliest posted business event "
                "through this window end — is what says whether the history "
                "behind it is reviewed. A checkpoint standing at the anchor "
                "date says nothing about the dates before it."),
            "running_balance_is_derived": (
                "Each running balance is the beginning balance plus the posted "
                "lines read in order; it is a display aid, not a stored figure."),
            "reopened_periods_remain_visible": (
                "A reversal and its replacement both remain listed with their "
                "links, so a corrected period shows the chain, not a silent "
                "overwrite."),
        },
    })
    return report


# --- cash-basis profit and loss ----------------------------------------------


def _income_expense_rows(facts: dict, band: str) -> tuple:
    """Per-account income and expense totals for one band ("period" or
    "ending"). Income is net credit-minus-debit; expense net debit-minus-credit,
    so a linked refund (a credit on the expense account) reduces it exactly."""
    income: dict = {}
    expense: dict = {}
    for code, row in facts["accounts"].items():
        if row["category"] == LEDGER_CATEGORY_INCOME:
            bucket = income
        elif row["category"] == LEDGER_CATEGORY_EXPENSE:
            bucket = expense
        else:
            continue
        debit = row[f"{band}_debit_cents"]
        credit = row[f"{band}_credit_cents"]
        net = credit - debit if bucket is income else debit - credit
        band_ids = row["period_entry_ids"] if band == "period" else row["entry_ids"]
        bucket[code] = {
            "code": code, "label": row["label"], "role": row["role"],
            "debit_cents": debit, "credit_cents": credit, "net_cents": net,
            "entry_ids": list(band_ids),
        }
    return ([income[code] for code in sorted(income)],
            [expense[code] for code in sorted(expense)])


def profit_and_loss(request: dict, *, coverage: dict | None = None,
                    using: str = "default") -> dict:
    """Cash-basis P&L (M0_ACCOUNTING_CONTRACT §Cash-basis P&L): confirmed
    service receipts, client reimbursement receipts and business interest by
    event date, less confirmed business expenses by payment/card-charge date
    and linked expense refunds.

    Transfers, card principal settlement, owner contribution/draw, personal-only
    register activity, opening/bridge entries and unapplied client credits are
    excluded — and each excluded group is named with its amount, so the
    exclusion is auditable rather than invisible. Uncollected invoices never
    appear here: an issued unpaid invoice is an operational receivable
    (M0_ACCOUNTING_CONTRACT 5), reported by the operational views in M7-003."""
    facts = _ledger_facts(request, using=using)
    coverage = _resolve_coverage(request, coverage, using)
    report = report_shell("profit_and_loss", request, coverage,
                          cumulative_coverage(request, using=using))

    income_rows, expense_rows = _income_expense_rows(facts, "period")
    income_total = sum(row["net_cents"] for row in income_rows)
    expense_total = sum(row["net_cents"] for row in expense_rows)

    # Monthly results over the same window and the same account/category
    # filters (M0_REPORTS: monthly and year-to-date results; comparisons reuse
    # the identical filters).
    monthly: dict = {}
    for entry in facts["entries"].values():
        if not entry["in_period"]:
            continue
        key = entry["economic_date"].strftime("%Y-%m")
        month = monthly.setdefault(key, {"month": key, "income_cents": 0,
                                         "expense_cents": 0, "entry_ids": []})
        month["entry_ids"].append(entry["entry_id"])
        for line in entry["lines"]:
            if line["category"] == LEDGER_CATEGORY_INCOME:
                month["income_cents"] += (line["amount_cents"]
                                          if line["direction"] == JOURNAL_DIRECTION_CREDIT
                                          else -line["amount_cents"])
            elif line["category"] == LEDGER_CATEGORY_EXPENSE:
                month["expense_cents"] += (line["amount_cents"]
                                           if line["direction"] == JOURNAL_DIRECTION_DEBIT
                                           else -line["amount_cents"])
    months = []
    for key in sorted(monthly):
        row = monthly[key]
        row["net_cents"] = row["income_cents"] - row["expense_cents"]
        row["entry_ids"] = sorted(set(row["entry_ids"]))
        months.append(row)

    excluded = []
    for code, row in sorted(facts["accounts"].items()):
        if row["category"] in (LEDGER_CATEGORY_INCOME, LEDGER_CATEGORY_EXPENSE):
            continue
        reason = None
        if row["role"] == LEDGER_ROLE_EQUITY_CONTRIBUTION:
            reason = ("owner funding of business activity: equity, never income "
                      "(M0_ACCOUNTING_CONTRACT 4).")
        elif row["role"] == LEDGER_ROLE_EQUITY_DRAW:
            reason = ("owner use of business funds: equity, never an operating "
                      "expense.")
        elif row["role"] == LEDGER_ROLE_EQUITY_OPENING:
            reason = ("opening/bridge balance-only position: a starting balance "
                      "anchor, never a period result.")
        elif row["role"] == LEDGER_ROLE_LIABILITY_CLIENT_CREDIT:
            reason = ("unapplied client credits are a liability, not revenue "
                      "already earned.")
        elif row["category"] in (LEDGER_CATEGORY_ASSET, LEDGER_CATEGORY_LIABILITY):
            reason = ("movement in a tracked business account or business card "
                      "liability: transfers and card settlement are neither "
                      "income nor expense (rule 3).")
        if reason is None:
            continue
        movement = row["period_debit_cents"] + row["period_credit_cents"]
        cumulative = row["ending_debit_cents"] + row["ending_credit_cents"]
        if movement == 0 and cumulative == 0:
            continue
        excluded.append({
            "code": code, "label": row["label"], "role": row["role"],
            "category": row["category"],
            "period_debit_cents": row["period_debit_cents"],
            "period_credit_cents": row["period_credit_cents"],
            "cumulative_debit_cents": row["ending_debit_cents"],
            "cumulative_credit_cents": row["ending_credit_cents"],
            "entry_ids": row["period_entry_ids"],
            "reason": reason,
        })

    balance_only_ids = sorted(pk for pk, row in facts["entries"].items()
                              if row["balance_only"] and row["in_period"])

    report.update({
        "income": income_rows,
        "expense": expense_rows,
        "income_total_cents": income_total,
        "expense_total_cents": expense_total,
        "net_income_cents": income_total - expense_total,
        "monthly": months,
        "excluded": excluded,
        "balance_only_entry_ids": balance_only_ids,
        "claims": {
            "cash_basis_timing": (
                "Income is recognized at the confirmed receipt date; a business "
                "card charge is a paid expenditure at the charge date and its "
                "settlement only reduces the liability, so it is never counted "
                "twice (M0_ACCOUNTING_CONTRACT)."),
            "personal_only_activity_is_absent": (
                "A wholly personal register row was never journaled, so it "
                "cannot enter these totals; the business part of a mixed row "
                "does, with its owner-funding side shown in the excluded "
                "section."),
            "uncollected_invoices_are_not_revenue": (
                "An issued but unpaid invoice stays in the operational "
                "receivables view; it creates no cash-basis revenue here."),
            "not_tax_ready": (
                "This is a management cash-basis result. No tax deductibility "
                "or filing treatment is inferred from a category label "
                "(M0_ACCOUNTING_CONTRACT)."),
            "which_coverage_applies_here": (
                "The income and expense totals are period results, so the "
                "selected-window scope is what judges them. The cumulative "
                "columns of the excluded section carry positions through the "
                "window end, and the cumulative-history scope is what judges "
                "those; the two labels are shown apart."),
            "coverage_is_separate": (
                "Coverage and unreconciled periods are shown with the report "
                "and never change a confirmed amount."),
        },
    })
    return report


# --- management financial position -------------------------------------------


def financial_position(request: dict, *, coverage: dict | None = None,
                       using: str = "default") -> dict:
    """Business financial position as of the window end (M0_ACCOUNTING_CONTRACT
    §Business financial position): business ledger assets, business card
    liabilities, client credits, owner equity/draw/contribution and cumulative
    current earnings in equity.

    Full personal-account balances are excluded: a personal register is not a
    business asset or liability, and the business side of a personal-account
    transaction settles against Owner Contribution or Owner Draw. The statement
    balances from journal lines and is labeled a management view until qualified
    review settles the tax/cash-basis presentation."""
    facts = _ledger_facts(request, using=using)
    coverage = _resolve_coverage(request, coverage, using)
    report = report_shell("financial_position", request, coverage,
                          cumulative_coverage(request, using=using))

    def section(category: str) -> list:
        rows = []
        for code, row in sorted(facts["accounts"].items()):
            if row["category"] != category:
                continue
            if row["ending_debit_cents"] == 0 and row["ending_credit_cents"] == 0:
                continue  # an account with no cumulative position is not a line
            rows.append({
                "code": row["code"], "label": row["label"], "role": row["role"],
                "source_account_id": row["source_account_id"],
                "debit_cents": row["ending_debit_cents"],
                "credit_cents": row["ending_credit_cents"],
                "balance_cents": row["ending_balance_cents"],
                "entry_ids": row["entry_ids"],
            })
        return rows

    assets = section(LEDGER_CATEGORY_ASSET)
    liabilities = section(LEDGER_CATEGORY_LIABILITY)
    equity_accounts = section(LEDGER_CATEGORY_EQUITY)

    # Cumulative current earnings: every income and expense line through the
    # as-of date (opening band + period band), because earnings accumulate.
    income_rows, expense_rows = _income_expense_rows(facts, "ending")
    earnings_cents = (sum(row["net_cents"] for row in income_rows)
                      - sum(row["net_cents"] for row in expense_rows))

    assets_total = sum(row["balance_cents"] for row in assets)
    liabilities_total = sum(row["balance_cents"] for row in liabilities)
    equity_accounts_total = sum(row["balance_cents"] for row in equity_accounts)
    equity_total = equity_accounts_total + earnings_cents

    personal_accounts = ([
        {"id": row["id"], "name": row["name"], "type": row["type"],
         "scope_group": "personal_funding",
         "business_activity_kinds": row["business_activity_kinds"]}
        for row in request["accounts"]["personal_funding"]]
        + [
            {"id": row["id"], "name": row["name"], "type": row["type"],
             "scope_group": "personal_excluded",
             "business_activity_kinds": row["business_activity_kinds"]}
            for row in request["accounts"]["personal_excluded"]])

    report.update({
        "as_of": facts["window_end"],
        "assets": assets,
        "liabilities": liabilities,
        "equity_accounts": equity_accounts,
        "current_earnings_cents": earnings_cents,
        "assets_total_cents": assets_total,
        "liabilities_total_cents": liabilities_total,
        "equity_total_cents": equity_total,
        "liabilities_plus_equity_cents": liabilities_total + equity_total,
        "balanced": assets_total == liabilities_total + equity_total,
        "income_accounts": income_rows,
        "expense_accounts": expense_rows,
        "excluded_personal_accounts": personal_accounts,
        "claims": {
            "management_view": (
                "A management financial-position view derived from the cash "
                "book, labeled as such until qualified review settles the "
                "tax/cash-basis presentation (M0_ACCOUNTING_CONTRACT)."),
            "personal_balances_excluded": (
                "A personal checking or card balance is never a business asset "
                "or liability here; only the journaled business side of a "
                "personal-account transaction appears, under Owner "
                "Contribution or Owner Draw."),
            "receivable_is_not_an_asset": (
                "Accounts Receivable is a reference account in this chart and "
                "is not a posting account in the cash-basis ledger, so an "
                "unpaid invoice never appears as a business asset."),
            "card_liability_is_shown": (
                "The business card liability appears here even though the P&L "
                "recognizes the charge at charge date; settlement reduces the "
                "liability, not the expense."),
            "balances_are_through_the_as_of_date": (
                "Every amount is the cumulative net of posted lines with an "
                "economic date on or before the as-of date, including the "
                "reviewed opening position."),
            "a_position_is_only_as_covered_as_its_history": (
                "Because every figure here is cumulative, the cumulative "
                "coverage scope — earliest posted business event through the "
                "as-of date — is the honest coverage statement for this "
                "statement. A verified opening checkpoint carries a balance "
                "into the as-of date without covering the history that "
                "produced it, so a Complete window label alone never makes "
                "this statement a full-history claim."),
        },
    })
    return report


# --- business cash movement ---------------------------------------------------


def _is_cash_line(line: dict) -> bool:
    """A journal line on a chart account linked to a real tracked business cash
    account. Chart-only reference accounts are never cash."""
    return (line["category"] == LEDGER_CATEGORY_ASSET
            and line["role"] == LEDGER_ROLE_ASSET_CASH
            and line["source_account_id"] is not None)


def _counterpart_bucket(line: dict, *, is_reversal: bool = False) -> str | None:
    """The cash-movement kind a non-cash counterpart line stands for, or
    ``None`` when its chart row names no contracted kind.

    Income names a cash-basis receipt movement — and its linked reversal lands
    as a negative in that same line instead of pretending to be a payment;
    expense names a payment movement, and a linked refund lands as a negative
    payment. Card settlement reversals retain their settlement category.
    Other card-liability credits remain unclassified. Client credits, owner
    contribution/draw and the opening/bridge role name their own kinds.
    """
    if line["category"] == LEDGER_CATEGORY_INCOME:
        return BUCKET_OPERATING_RECEIPT
    if line["category"] == LEDGER_CATEGORY_EXPENSE:
        return BUCKET_OPERATING_PAYMENT
    if line["role"] == LEDGER_ROLE_LIABILITY_CARD:
        return (BUCKET_CARD_SETTLEMENT
                if line["direction"] == JOURNAL_DIRECTION_DEBIT or is_reversal
                else None)
    if line["role"] == LEDGER_ROLE_LIABILITY_CLIENT_CREDIT:
        return BUCKET_CLIENT_CREDIT
    if line["category"] == LEDGER_CATEGORY_EQUITY:
        if line["role"] == LEDGER_ROLE_EQUITY_OPENING:
            return BUCKET_OPENING
        if line["role"] in (LEDGER_ROLE_EQUITY_CONTRIBUTION, LEDGER_ROLE_EQUITY_DRAW):
            return BUCKET_OWNER_FLOW
    return None


def _cash_line_allocations(entry: dict) -> dict:
    """Exact cents of each cash line that belong to each movement bucket.

    Returns ``{line_id: [(bucket, signed_cents), ...]}``, and every line's
    allocations sum exactly to that line's signed amount, so a bucket total can
    never disagree with the account's posted movement (M0_ACCOUNTING_CONTRACT
    §Cash movement: operating receipts/payments, owner flows and transfers
    identified separately; a reserve transfer changes cash location, not total
    cash).

    The split is read from the entry's own lines. A counterpart on the opposite
    side of the entry from a cash line is the reason that cash moved, and it
    contributes its exact amount to its own bucket: a $500 receipt reviewed as
    $400 service revenue and $100 client credit allocates $400 to operating
    receipts and $100 to client-credit movement, and its linked reversal
    allocates -$400 and -$100 back. Counterparts are matched largest first, and
    a match is accepted only when the entry forces it — one candidate cash line,
    or exactly one candidate whose remaining amount equals the counterpart.
    Where two cash lines could each have funded a counterpart, or where the
    counterparts cannot be matched exactly, the movement is held as
    ``unclassified_needs_review``: the report names the entry for owner review
    instead of classifying the whole line by whichever counterpart it reached
    first.
    """
    cash_lines = [line for line in entry["lines"] if _is_cash_line(line)]
    if not cash_lines:
        return {}
    if entry["balance_only"]:
        return {line["line_id"]: [(BUCKET_OPENING, line["signed_cents"])]
                for line in cash_lines}
    unclassified = {line["line_id"]: [(BUCKET_UNCLASSIFIED, line["signed_cents"])]
                    for line in cash_lines}
    counterparts = [line for line in entry["lines"] if not _is_cash_line(line)]
    if not counterparts:
        # Only tracked cash registers moved: a transfer between them. A lone
        # cash line with nothing else in the entry names no movement this read
        # can substantiate.
        if len(cash_lines) > 1:
            return {line["line_id"]: [(BUCKET_INTERNAL_TRANSFER, line["signed_cents"])]
                    for line in cash_lines}
        return unclassified
    buckets: dict = {}
    for counterpart in counterparts:
        bucket = _counterpart_bucket(counterpart, is_reversal=bool(entry["reverses_id"]))
        if bucket is None:
            return unclassified
        buckets[counterpart["line_id"]] = bucket

    remaining = {line["line_id"]: line["amount_cents"] for line in cash_lines}
    allocated: dict = {line["line_id"]: [] for line in cash_lines}
    for counterpart in sorted(counterparts,
                              key=lambda row: (-row["amount_cents"], row["line_id"])):
        # A credit counterpart (revenue recognized, a contribution, a client
        # credit or advance recognized) is matched by cash coming in; a debit
        # counterpart (an expense paid, a draw, a card settled, a credit
        # applied or refunded) by cash going out.
        incoming = counterpart["direction"] == JOURNAL_DIRECTION_CREDIT
        candidates = [line for line in cash_lines
                      if (line["direction"] == JOURNAL_DIRECTION_DEBIT) == incoming
                      and remaining[line["line_id"]] >= counterpart["amount_cents"]]
        exact = [line for line in candidates
                 if remaining[line["line_id"]] == counterpart["amount_cents"]]
        if len(exact) == 1:
            chosen = exact[0]
        elif len(candidates) == 1:
            chosen = candidates[0]
        else:
            return unclassified
        remaining[chosen["line_id"]] -= counterpart["amount_cents"]
        allocated[chosen["line_id"]].append((
            buckets[counterpart["line_id"]],
            counterpart["amount_cents"]
            if chosen["direction"] == JOURNAL_DIRECTION_DEBIT
            else -counterpart["amount_cents"]))

    # Whatever the counterparts did not account for can only be movement
    # between tracked cash accounts. If those remainders do not net to zero
    # inside this entry, that reading is not forced either, and the remainder
    # is held for review rather than called a transfer.
    leftovers = [(line, remaining[line["line_id"]]
                  if line["direction"] == JOURNAL_DIRECTION_DEBIT
                  else -remaining[line["line_id"]])
                 for line in cash_lines if remaining[line["line_id"]]]
    if leftovers:
        if len(leftovers) > 1 and sum(signed for _, signed in leftovers) == 0:
            for line, signed in leftovers:
                allocated[line["line_id"]].append((BUCKET_INTERNAL_TRANSFER, signed))
        else:
            for line, signed in leftovers:
                allocated[line["line_id"]].append((BUCKET_UNCLASSIFIED, signed))
    return {line["line_id"]: (allocated[line["line_id"]]
                              or [(BUCKET_UNCLASSIFIED, line["signed_cents"])])
            for line in cash_lines}


def _supplemental_event(entry: dict, using: str) -> dict | None:
    """A business event that never moved a tracked business cash account.

    Personal-card charges and personally received customer payments affect P&L
    and equity but not business cash account movement, so they are listed
    separately with the source account named from the entry's own recorded
    source reference (M0_ACCOUNTING_CONTRACT §Cash movement)."""
    if entry["balance_only"]:
        return None
    if any(_is_cash_line(line) for line in entry["lines"]):
        return None
    categories = {line["category"] for line in entry["lines"]}
    roles = {line["role"] for line in entry["lines"]}
    if LEDGER_ROLE_EQUITY_CONTRIBUTION in roles and LEDGER_CATEGORY_EXPENSE in categories:
        kind = FUNDED_EXPENSE
    elif LEDGER_ROLE_EQUITY_CONTRIBUTION in roles and LEDGER_ROLE_LIABILITY_CARD in roles:
        kind = FUNDED_CARD_SETTLEMENT
    elif LEDGER_ROLE_EQUITY_DRAW in roles and LEDGER_CATEGORY_INCOME in categories:
        kind = RECEIVED_PAYMENT
    elif LEDGER_ROLE_LIABILITY_CARD in roles and LEDGER_CATEGORY_EXPENSE in categories:
        kind = CARD_CHARGE
    else:
        kind = OTHER_NO_CASH

    def signed(*, category=None, role=None) -> int:
        """Debit-minus-credit over the matching lines of this entry."""
        return sum(line["signed_cents"] for line in entry["lines"]
                   if (category is None or line["category"] == category)
                   and (role is None or line["role"] == role))

    if kind in (FUNDED_EXPENSE, CARD_CHARGE):
        # The expense effect of this entry: a reversal of a personally funded
        # charge carries a negative effect, so the chain sums to the corrected
        # amount rather than counting the original twice.
        amount = signed(category=LEDGER_CATEGORY_EXPENSE)
    elif kind == RECEIVED_PAYMENT:
        amount = -signed(category=LEDGER_CATEGORY_INCOME)
    elif kind == FUNDED_CARD_SETTLEMENT:
        amount = signed(role=LEDGER_ROLE_LIABILITY_CARD)
    else:
        amount = sum(line["amount_cents"] for line in entry["lines"]
                     if line["direction"] == JOURNAL_DIRECTION_DEBIT)

    source_accounts = []
    for link in _source_links(entry, using=using):
        if link["account_name"] and link["account_name"] not in source_accounts:
            source_accounts.append(link["account_name"])
    return {
        "kind": kind,
        "label": SUPPLEMENTAL_LABELS[kind],
        "entry_id": entry["entry_id"],
        "economic_date": entry["economic_date"],
        "event_key": entry["event_key"],
        "amount_cents": amount,
        "accounts": [{"code": line["code"], "label": line["label"],
                      "direction": line["direction"],
                      "amount_cents": line["amount_cents"]}
                     for line in entry["lines"]],
        "source_accounts": source_accounts,
        "source_links": _source_links(entry, using=using),
        "reversed_by_ids": entry["reversed_by_ids"],
        "reason": entry["reason"],
    }


def cash_movement(request: dict, *, coverage: dict | None = None,
                  using: str = "default") -> dict:
    """Business cash movement over one report request (M0_ACCOUNTING_CONTRACT
    §Cash movement): reconcile the beginning and ending balances of the included
    business cash accounts from ledger movements, identify operating
    receipts/payments, owner flows and transfers separately, and supplement
    with personally funded/received business events. Each cash line is allocated
    in exact cents across the counterpart kinds its own entry names, and a split
    the entry cannot substantiate is held as unclassified. The beginning balance
    is a carried-in cumulative figure, so this report shows the cumulative
    coverage scope beside the window scope.

    When no business cash account is tracked the report says so plainly instead
    of presenting a misleading zero-flow statement, and the supplemental list
    carries the business activity that did happen."""
    facts = _ledger_facts(request, using=using)
    coverage = _resolve_coverage(request, coverage, using)
    report = report_shell("cash_movement", request, coverage,
                          cumulative_coverage(request, using=using))

    tracked = [{"id": row["id"], "name": row["name"], "type": row["type"],
                "ledger_code": row["ledger_code"]}
               for row in request["accounts"]["business"]
               if row["type"] in TRACKED_CASH_TYPES and row["ledger_code"]]
    tracked_codes = {row["ledger_code"] for row in tracked}

    # One allocation per posted entry, shared by every tracked account this
    # entry touched, so the same cents cannot be counted twice.
    allocations = {entry["entry_id"]: _cash_line_allocations(entry)
                   for entry in facts["entries"].values() if entry["in_period"]}

    accounts: list = []
    bucket_totals: dict = {bucket: 0 for bucket in BUCKET_ORDER}
    unclassified_entry_ids: list = []
    for code in sorted(tracked_codes):
        row = facts["accounts"].get(code)
        entry_ids: dict = {bucket: [] for bucket in BUCKET_ORDER}
        lines_by_bucket: dict = {bucket: 0 for bucket in BUCKET_ORDER}
        if row is not None:
            for entry in facts["entries"].values():
                if not entry["in_period"]:
                    continue
                for line in entry["lines"]:
                    if line["code"] != code or not _is_cash_line(line):
                        continue
                    for bucket, signed in allocations[entry["entry_id"]].get(
                            line["line_id"], []):
                        if signed == 0:
                            continue
                        lines_by_bucket[bucket] += signed
                        bucket_totals[bucket] += signed
                        if entry["entry_id"] not in entry_ids[bucket]:
                            entry_ids[bucket].append(entry["entry_id"])
                        if bucket == BUCKET_UNCLASSIFIED and entry["entry_id"] \
                                not in unclassified_entry_ids:
                            unclassified_entry_ids.append(entry["entry_id"])
        beginning = row["opening_balance_cents"] if row else 0
        movement = sum(lines_by_bucket.values())
        ending = row["ending_balance_cents"] if row else 0
        accounts.append({
            "code": code,
            "name": next(t["name"] for t in tracked if t["ledger_code"] == code),
            "source_account_id": next(t["id"] for t in tracked
                                      if t["ledger_code"] == code),
            "account_type": next(t["type"] for t in tracked
                                 if t["ledger_code"] == code),
            "beginning_balance_cents": beginning,
            "buckets": [{"bucket": bucket, "label": BUCKET_LABELS[bucket],
                         "movement_cents": lines_by_bucket[bucket],
                         "entry_ids": entry_ids[bucket]}
                        for bucket in BUCKET_ORDER if lines_by_bucket[bucket]],
            "movement_cents": movement,
            "ending_balance_cents": ending,
            "reconciles": beginning + movement == ending,
            "has_posted_activity": row is not None,
        })

    supplemental = sorted(
        (event for entry in facts["entries"].values() if entry["in_period"]
         for event in [_supplemental_event(entry, using)] if event is not None),
        key=lambda event: (event["economic_date"], event["entry_id"]))
    card_only = [event for event in supplemental if event["kind"] == CARD_CHARGE]
    personal_events = [event for event in supplemental if event["kind"] != CARD_CHARGE]

    internal_net = bucket_totals[BUCKET_INTERNAL_TRANSFER]
    report.update({
        "business_cash_tracked": bool(tracked),
        "tracked_cash_accounts": tracked,
        "accounts": accounts,
        "bucket_totals": [{"bucket": bucket, "label": BUCKET_LABELS[bucket],
                          "movement_cents": bucket_totals[bucket]}
                         for bucket in BUCKET_ORDER],
        "total_beginning_cents": (sum(row["beginning_balance_cents"] for row in accounts)
                                  if tracked else None),
        "total_movement_cents": (sum(row["movement_cents"] for row in accounts)
                                 if tracked else None),
        "total_ending_cents": (sum(row["ending_balance_cents"] for row in accounts)
                               if tracked else None),
        "internal_transfer_net_cents": internal_net,
        "personally_funded_events": personal_events,
        "business_card_charge_events": card_only,
        "unclassified_entry_ids": unclassified_entry_ids,
        "statement": (
            "No business cash account is tracked in this scope. Business "
            "activity here was funded or received personally and through the "
            "business card liability; it appears in the P&L and equity views "
            "and in the supplemental list below, never as business cash."
            if not tracked else
            "Business cash accounts are reconciled from posted ledger "
            "movements: beginning balance plus each classified movement equals "
            "the ending balance for every account."
            if accounts else
            "No business cash account in this scope has posted activity yet."),
        "claims": {
            "cash_location_versus_profit": (
                "A transfer between tracked business accounts (including a "
                "tax-reserve transfer) changes cash location, not total cash "
                "or profit: its signed movements net to zero across accounts "
                f"(this report's internal-transfer net is {internal_net} cents)."),
            "mixed_cash_lines_are_allocated_in_exact_cents": (
                "One cash line that funded more than one thing is split by the "
                "entry's own counterpart amounts: a receipt reviewed as service "
                "revenue plus a client credit appears in both categories at "
                "those exact cents, and its linked reversal takes the same "
                "cents back out of the same categories. One entry can therefore "
                "appear in more than one bucket, and each account's buckets "
                "still sum to that account's posted movement."),
            "unsubstantiated_splits_are_held_not_guessed": (
                "Where the entry's own lines do not force an exact split — two "
                "cash accounts that could each have funded a counterpart, or "
                "counterparts that cannot be matched to the cash they would be "
                "charged with — the movement is reported as unclassified and "
                "the entry is named for owner review, never classified by "
                "whichever counterpart was read first."),
            "card_settlement_is_not_an_expense": (
                "Paying the business card reduces the card liability and the "
                "paying cash account; the expense was recognized at charge "
                "date and is never counted again."),
            "owner_flows_are_separate": (
                "Owner contributions, draws and personally received business "
                "payments are shown apart from operating cash movement."),
            "personally_funded_events_do_not_move_business_cash": (
                "A business expense paid on a personal card or a business "
                "payment received into a personal account affects P&L and "
                "equity, and its funding account is named from the posting's "
                "own source reference."),
            "no_zero_flow_claim": (
                "When no business cash account is tracked this report says so "
                "rather than presenting a zero-flow statement "
                "(M0_ACCOUNTING_CONTRACT)."),
            "coverage_is_separate": (
                "Coverage never changes a movement amount, and a movement "
                "never closes a coverage gap."),
        },
    })
    return report
