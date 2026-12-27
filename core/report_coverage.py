"""M7-001 report coverage reader: one Partial/Complete judgment over a report
request, built from the accepted M6 coverage read model.

Controlling contracts: ``M7_001_TICKET.md`` (build the coverage reader;
financial facts stay separate from coverage; economic dates are separate from
historical knowledge), ``M7_ROADMAP.md`` §Resolve before the affected slice
starts — the accepted coverage rule: mark a business report **Partial** when
an account with known business activity has a coverage gap relevant to the
report, including a personal funding account; identify the account, dates and
reason; keep confirmed business amounts in the totals and personal balances
and personal-only activity out of business figures; a personal account with
no known business activity does not trigger the rule; other contracted
reasons for Partial, including incomplete history, still apply — plus
``M0_REPORTS.md`` (every report shows coverage status; a year-to-date view
remains partial until relevant backfill and reconciliation are complete) and
``M6_M7_HANDOFF.md`` §§3–4, 6 (the coverage read model's vocabulary, the
reconciliation flip as the authority for which closed periods need
reverifying, PeriodImpact for the affected range, and the fact that this read
does not reverify source files).

What this reader does
---------------------
For every account in the request's scope it runs the accepted
``core.statement_coverage.account_statement_coverage`` over the request's
inclusive economic window, then applies the accepted coverage rule:

* business accounts (chart-linked) and personal funding accounts (personal
  registers with recorded business activity — see ``core.report_scope``) are
  coverage-triggering: any gap the M6 read reports inside the window becomes
  a reason naming the account, the dates and the M6 read's own reason text;
* personal accounts with no known business activity are reported for
  transparency but never trigger the label;
* a gap that carries posted or recorded business activity on its uncovered
  days is flagged as such — unreviewed consequential dates are the strongest
  relevance, and the affected event identities are listed for drilldown;
* unresolved register rows awaiting a decision, expense captures awaiting
  review, and legacy invoices inside the window are additional contracted
  Partial reasons (M7_ROADMAP: "unreviewed consequential events, legacy
  receipt and pre-cutover history");
* when the request carries ``knowledge_as_of``, each reviewed period also
  reports what was known at that recorded timestamp — reconstructed only from
  saved review revisions and PeriodImpact records, each with an explicit
  support flag, and a review reason that was never saved stays unknown.

The result is a JSON-serializable dict. It reads; it never posts, merges,
reinterprets, or reverifies files. A coverage label never changes a selected
amount, and a selected amount never closes a gap.
"""

from __future__ import annotations

from datetime import date, datetime, timezone as dt_timezone
from django.db.models import Q

from django.utils import timezone as dj_timezone

from .models import (
    CLIENT_PAYMENT_RECEIVED,
    EXPENSE_REVIEW_NEEDS_REVIEW,
    JOURNAL_STATUS_POSTED,
    RECONCILIATION_NEEDS_RECHECK,
    ClientPayment,
    ExpenseCapture,
    ExpenseRefund,
    ExpenseReview,
    JournalLine,
    LegacyInvoice,
    PeriodImpact,
    StatementMovement,
    StatementReconciliationReview,
)
from .report_scope import (
    ACTIVITY_EXPENSE_CORRECTION,
    ACTIVITY_EXPENSE_FUNDING,
    ACTIVITY_PAYMENT_DESTINATION,
    ACTIVITY_REFUND_DESTINATION,
    REPORT_SCOPE_VERSION,
    corrections_for_funding_account,
)
from .statement_coverage import account_statement_coverage

REPORT_COVERAGE_VERSION = "m7-001-coverage-reader-1"

COVERAGE_COMPLETE = "complete"
COVERAGE_PARTIAL = "partial"

#: Reason kinds beyond the M6 gap kinds. The gap kinds themselves are the
#: accepted ``statement_coverage`` vocabulary and are never renamed here.
REASON_UNRESOLVED_REGISTER_ROWS = "unresolved_register_rows"
REASON_UNREVIEWED_EXPENSE_CAPTURES = "unreviewed_expense_captures"
REASON_LEGACY_OUTSIDE_STATEMENT_COVERAGE = "legacy_outside_statement_coverage"

#: What the knowledge reconstruction could stand on, per period.
KNOWLEDGE_SUPPORTED = "saved_review_and_impact_records"
KNOWLEDGE_UNKNOWN = "unknown_not_reconstructable"


class ReportCoverageError(Exception):
    """Base for every report-coverage refusal."""


class ReportCoverageInputError(ReportCoverageError):
    """The request is not a request built by ``build_report_request``."""


def report_coverage(request: dict, *, using: str = "default") -> dict:
    """Judge coverage over one report request. See the module docstring.

    Returns ``{version, request echo, coverage_status, reasons, accounts,
    claims}`` — reasons only from coverage-triggering accounts, every account
    reported with its own coverage facts so a report can show what it did and
    did not judge.
    """
    if not isinstance(request, dict) or request.get("version") != REPORT_SCOPE_VERSION:
        raise ReportCoverageInputError(
            "report_coverage consumes a request built by "
            "core.report_scope.build_report_request; a hand-assembled dict "
            "is not a report request.")
    window_start = date.fromisoformat(request["economic_window"]["start"])
    window_end = date.fromisoformat(request["economic_window"]["end"])
    knowledge_as_of = request.get("knowledge_as_of")
    knowledge_at = (datetime.fromisoformat(knowledge_as_of)
                    if knowledge_as_of else None)

    scope = request["accounts"]

    accounts_out: list = []
    reasons: list = []

    for group, row in ([("business", r) for r in scope["business"]]
                       + [("personal_funding", r) for r in scope["personal_funding"]]
                       + [("personal_excluded", r) for r in scope["personal_excluded"]]):
        coverage = account_statement_coverage(
            row["id"], range_start=window_start, range_end=window_end,
            using=using)
        triggers = group in ("business", "personal_funding")
        gaps = coverage["gaps"]
        facts = {
            "id": row["id"], "name": row["name"], "type": row["type"],
            "ownership": row["ownership"], "scope_group": group,
            "ledger_code": row.get("ledger_code"),
            "business_activity_kinds": row.get("business_activity_kinds", []),
            "activity_in_window": row.get("activity_in_window", {}),
            "triggers_coverage": triggers,
            "checkpoint_status": coverage["checkpoint_status"],
            "checkpoint_reason": coverage["checkpoint_reason"],
            "verified_ranges": coverage["verified_ranges"],
            "verified_range_overlaps": coverage["verified_range_overlaps"],
            "gaps": gaps,
            "day_summary": coverage["day_summary"],
            "reviewed_periods": [
                _period_view(period) for period in coverage["reviewed_periods"]
                if period["overlaps_requested_range"]],
            "coverage_bounds": {
                "requested_range_fully_covered":
                    coverage["claims"]["requested_range_fully_covered"],
                "earliest_verified_forward_date":
                    coverage["claims"]["earliest_verified_forward_date"],
                "latest_verified_forward_date":
                    coverage["claims"]["latest_verified_forward_date"],
                "earliest_reconstructed_date":
                    coverage["claims"]["earliest_reconstructed_date"],
                "latest_reconstructed_date":
                    coverage["claims"]["latest_reconstructed_date"],
                "checkpoint_anchor_date":
                    coverage["claims"]["checkpoint_anchor_date"],
            },
        }
        if knowledge_at is not None:
            facts["knowledge_at"] = _knowledge_at(
                row["id"], coverage, knowledge_at, using=using)
        accounts_out.append(facts)

        if not triggers:
            continue
        if gaps:
            uncovered = [(date.fromisoformat(g["start"]),
                          date.fromisoformat(g["end"])) for g in gaps]
            on_uncovered = _activity_on_uncovered_dates(
                group, row, uncovered, window_start, window_end, using=using)
            for gap in gaps:
                gap_activity = [item for item in on_uncovered
                                if gap["start"] <= item["date"] <= gap["end"]]
                reasons.append({
                    "kind": gap["kind"],
                    "account_id": row["id"], "account_name": row["name"],
                    "ownership": row["ownership"], "scope_group": group,
                    "start": gap["start"], "end": gap["end"], "days": gap["days"],
                    "detail": gap["reason"],
                    "business_activity_kinds": row.get("business_activity_kinds", []),
                    "activity_on_uncovered_dates": gap_activity,
                })
        unresolved = _unresolved_register_rows(row, window_start, window_end,
                                               using=using)
        if unresolved is not None:
            reasons.append({
                "kind": REASON_UNRESOLVED_REGISTER_ROWS,
                "account_id": row["id"], "account_name": row["name"],
                "ownership": row["ownership"], "scope_group": group,
                "start": unresolved["start"], "end": unresolved["end"],
                "days": unresolved["days"],
                "detail": (
                    f"{unresolved['count']} register row(s) on this account "
                    "inside the requested window still await an owner "
                    "decision; a row that can still change a posting keeps "
                    "the report Partial (rule 6: uncertain items stay in "
                    "Needs Review)."),
                "movement_ids": unresolved["movement_ids"],
            })

    pending = _pending_expense_captures(
        window_start, window_end,
        {row["id"] for row in scope["business"] + scope["personal_funding"]},
        using=using)
    for capture_group in pending:
        reasons.append(capture_group)

    legacy = _legacy_in_window(window_start, window_end, using=using)
    if legacy is not None:
        reasons.append(legacy)

    reasons.sort(key=lambda r: (r.get("account_id") or 0, r["start"], r["kind"]))
    status = COVERAGE_PARTIAL if reasons else COVERAGE_COMPLETE

    return {
        "version": REPORT_COVERAGE_VERSION,
        "request": {
            "mode": request["mode"],
            "economic_window": request["economic_window"],
            "timezone": request["timezone"],
            "basis": request["basis"],
            "generation_time": request["generation_time"],
            "knowledge_as_of": request["knowledge_as_of"],
            "requested_account_ids": scope["requested_ids"],
        },
        "coverage_status": status,
        "reasons": reasons,
        "accounts": accounts_out,
        "claims": {
            "coverage_status_meaning": (
                "Partial means at least one coverage-triggering account (a "
                "business account or a personal account with recorded "
                "business activity) has a gap, an unresolved consequential "
                "row, a pending review item or legacy activity inside the "
                "requested window. Complete means none was found; it is not "
                "a tax-ready or full-history claim."),
            "financial_facts_are_separate": (
                "Coverage never changes a selected journal amount and a "
                "selected amount never closes a gap; totals and coverage are "
                "reported apart (M7_001_TICKET)."),
            "personal_excluded_note": (
                "A personal account with no known business activity is "
                "reported but never triggers Partial; its personal balances "
                "and personal-only activity stay out of business figures "
                "(accepted M7-001 coverage rule, V1_PORTABILITY rule 6)."),
            "bounds_are_not_continuity": (
                "Earliest and latest coverage dates are bounds and may have "
                "gaps between them; a verified checkpoint anchor is a "
                "balance anchor and establishes no covered date by itself."),
            "source_files_reverified": False,
            "source_files_note": (
                "This read checks stored source identities only. Original "
                "file availability and hashes are checked by the M7 archive "
                "(M7-004), never implied by this reader."),
            "knowledge_as_of_note": (
                "With knowledge_as_of, each period's status-at-that-time is "
                "reconstructed only from saved review revisions and "
                    "account-linked correction records; where those records cannot date a "
                "change, the status is reported unknown, and a review reason "
                "that was never saved stays unknown. No other historical "
                "fact is reconstructed and no full reproduction is promised."),
        },
    }


# --- internals ---------------------------------------------------------------


def _period_view(period: dict) -> dict:
    """A period condensed to what a report consumer needs, keeping the M6
    read's exact status vocabulary and reason text."""
    review = period.get("latest_review") or {}
    return {
        "reconciliation_id": period["reconciliation_id"],
        "period_start": period["period_start"],
        "period_end": period["period_end"],
        "stored_status": period["stored_status"],
        "stored_status_label": period["stored_status_label"],
        "is_locked": period["is_locked"],
        "prior_review_retained": period["prior_review_retained"],
        "effective_status": period["effective_status"],
        "effective_label": period["effective_label"],
        "stale_reason": period["stale_reason"],
        "lineage_kind": period["lineage_kind"],
        "lineage_counts_today": period["lineage_counts_today"],
        "accepted_review_count": period["accepted_review_count"],
        "latest_review_id": review.get("review_id"),
        "latest_review_revision": review.get("revision"),
        "latest_review_reason": review.get("review_reason"),
    }


def _activity_on_uncovered_dates(group: str, row: dict, uncovered, window_start,
                                 window_end, using) -> list:
    """Business activity records whose economic date sits on a day the M6
    read reports as uncovered. These are the unreviewed consequential dates
    the M7 roadmap names; each item stays traceable to its source record."""
    found: list = []

    def in_gap(day: date) -> bool:
        return any(start <= day <= end for start, end in uncovered)

    if group == "business" and row.get("ledger_code"):
        lines = (JournalLine.objects.using(using)
                 .filter(entry__status=JOURNAL_STATUS_POSTED,
                         entry__economic_date__gte=window_start,
                         entry__economic_date__lte=window_end,
                         account__code=row["ledger_code"])
                 .select_related("entry"))
        seen = set()
        for line in lines:
            day = line.entry.economic_date
            if day in seen or not in_gap(day):
                continue
            seen.add(day)
            found.append({
                "kind": "journal_activity", "date": day.isoformat(),
                "entry_id": line.entry_id,
                "event_key": line.entry.event_key or None,
            })
    else:
        account_id = row["id"]
        kinds = row.get("business_activity_kinds", [])
        if ACTIVITY_EXPENSE_FUNDING in kinds:
            for review in (ExpenseReview.objects.using(using)
                           .filter(funding_account_id=account_id,
                                   business_cents__gt=0)
                           .select_related("capture")):
                day = review.capture.capture_date
                if in_gap(day):
                    found.append({"kind": ACTIVITY_EXPENSE_FUNDING,
                                  "date": day.isoformat(),
                                  "record_id": review.capture_id})
        if ACTIVITY_EXPENSE_CORRECTION in kinds:
            for correction in corrections_for_funding_account(
                    account_id, using=using, business_only=True).filter(
                        effective_date__range=(window_start, window_end)):
                if in_gap(correction.effective_date):
                    found.append({"kind": ACTIVITY_EXPENSE_CORRECTION,
                                  "date": correction.effective_date.isoformat(),
                                  "record_id": correction.pk})
        if ACTIVITY_PAYMENT_DESTINATION in kinds:
            for payment in ClientPayment.objects.using(using).filter(
                    destination_account_id=account_id,
                    status=CLIENT_PAYMENT_RECEIVED):
                if payment.received_on and in_gap(payment.received_on):
                    found.append({"kind": ACTIVITY_PAYMENT_DESTINATION,
                                  "date": payment.received_on.isoformat(),
                                  "record_id": payment.pk})
        if ACTIVITY_REFUND_DESTINATION in kinds:
            for refund in ExpenseRefund.objects.using(using).filter(
                    destination_account_id=account_id,
                    business_cents__gt=0):
                if in_gap(refund.received_on):
                    found.append({"kind": ACTIVITY_REFUND_DESTINATION,
                                  "date": refund.received_on.isoformat(),
                                  "record_id": refund.pk})
    found.sort(key=lambda item: (item["date"], item["kind"]))
    return found


def _unresolved_register_rows(row: dict, window_start: date, window_end: date,
                              using) -> dict | None:
    rows = list(StatementMovement.objects.using(using)
                .filter(account_id=row["id"],
                        statement_date__gte=window_start,
                        statement_date__lte=window_end,
                        resolution__isnull=True)
                .order_by("statement_date", "id"))
    if not rows:
        return None
    first, last = rows[0].statement_date, rows[-1].statement_date
    return {"start": first.isoformat(), "end": last.isoformat(),
            "days": (last - first).days + 1,
            "count": len(rows), "movement_ids": [row_pk.pk for row_pk in rows]}


def _pending_expense_captures(window_start: date, window_end: date,
                              scoped_account_ids, using) -> list:
    captures = list(ExpenseCapture.objects.using(using)
                    .filter(review_status=EXPENSE_REVIEW_NEEDS_REVIEW,
                            capture_date__gte=window_start,
                            capture_date__lte=window_end)
                    .select_related("funding_account")
                    .order_by("capture_date", "id"))
    if not captures:
        return []
    grouped: dict = {}
    for capture in captures:
        if capture.funding_account_id is not None \
                and capture.funding_account_id not in scoped_account_ids:
            continue
        key = capture.funding_account_id
        entry = grouped.setdefault(key, {
            "kind": REASON_UNREVIEWED_EXPENSE_CAPTURES,
            "account_id": key,
            "account_name": (capture.funding_account.name
                             if key is not None else "no funding account chosen"),
            "ownership": (capture.funding_account.ownership
                          if key is not None else None),
            "scope_group": ("business" if key is not None and
                            capture.funding_account.ownership == "business"
                            else "personal_funding" if key is not None
                            else "unassigned"),
            "start": capture.capture_date.isoformat(),
            "end": capture.capture_date.isoformat(),
            "days": 1,
            "detail": "",
            "capture_ids": [],
        })
        entry["capture_ids"].append(capture.pk)
        entry["start"] = min(entry["start"], capture.capture_date.isoformat())
        entry["end"] = max(entry["end"], capture.capture_date.isoformat())
    out: list = []
    for entry in grouped.values():
        start = date.fromisoformat(entry["start"])
        end = date.fromisoformat(entry["end"])
        entry["days"] = (end - start).days + 1
        entry["detail"] = (
            f"{len(entry['capture_ids'])} expense capture(s) inside the "
            "window are still unreviewed: they can still become postings, so "
            "the report stays Partial until the owner confirms them "
            "(rule 6).")
        out.append(entry)
    return out


def _legacy_in_window(window_start: date, window_end: date, using) -> dict | None:
    # Advances may arrive before an invoice is issued. Only dated payment
    # evidence can place missing legacy history inside or outside a window.
    legacy = list(LegacyInvoice.objects.using(using)
                  .filter(Q(reviewed_at__isnull=True) | Q(payment_history_unknown=True))
                  .order_by("id"))
    if not legacy:
        return None
    return {
        "kind": REASON_LEGACY_OUTSIDE_STATEMENT_COVERAGE,
        "account_id": None, "account_name": None, "ownership": None,
        "scope_group": "legacy",
        "start": window_start.isoformat(),
        "end": window_end.isoformat(),
        "days": (window_end - window_start).days + 1,
        "date_scope": "report_window",
        "receipt_dates": "unknown",
        "detail": (
            f"{len(legacy)} legacy invoice(s) still have unresolved review or "
            "payment history. The missing receipt dates may affect this window."),
        "legacy_invoice_ids": [invoice.pk for invoice in legacy],
    }


def _knowledge_at(account_id: int, coverage: dict, knowledge_at: datetime,
                  using) -> list:
    """Read accepted revisions and date a recheck only with linked evidence."""
    out: list = []
    for period in coverage["reviewed_periods"]:
        if not period["overlaps_requested_range"]:
            continue
        period_start = date.fromisoformat(period["period_start"])
        period_end = date.fromisoformat(period["period_end"])
        revisions = StatementReconciliationReview.objects.using(using).filter(
            reconciliation_id=period["reconciliation_id"])
        review = (revisions.filter(reviewed_at__lte=knowledge_at)
                  .order_by("-reviewed_at", "-revision").first())
        next_review = (revisions.filter(reviewed_at__gt=knowledge_at)
                       .order_by("reviewed_at", "revision").first())
        lock = _parse_iso(period["locked_at"]) if period["locked_at"] else None
        changed_after = next_review is not None or (
            lock is not None and lock > knowledge_at)
        support = KNOWLEDGE_SUPPORTED
        if lock is not None and lock <= knowledge_at:
            status_at = "locked_at_that_time"
        elif review is None:
            if next_review is None or next_review.snapshot.get("recheck"):
                # Older stored reconciliations could predate immutable review
                # revisions, including those later rechecked as revision 1.
                status_at = "unknown"
                support = KNOWLEDGE_UNKNOWN
            else:
                status_at = "not_reviewed_at_that_time"
        else:
            status_at = "reconciled_as_recorded_then"
            recheck = (next_review.snapshot.get("recheck") or {}) if next_review else {}
            if next_review is not None:
                flipped = (
                    recheck.get("prior_status") == RECONCILIATION_NEEDS_RECHECK
                    and recheck.get("prior_review_revision") == review.revision
                )
                uncertain_lineage = (
                    "current_prior_review" in recheck or "recorded_checkpoint" in recheck
                )
            else:
                flipped = (
                    period["stored_status"] == RECONCILIATION_NEEDS_RECHECK
                    and period["prior_review_retained"]
                )
                uncertain_lineage = period["effective_status"] in ("needs_recheck", "stale")

            if flipped:
                since_review = PeriodImpact.objects.using(using).filter(
                    date_from__lte=period_end, date_to__gte=period_start,
                    created_at__gte=review.reviewed_at)
                if next_review is not None:
                    since_review = since_review.filter(created_at__lte=next_review.reviewed_at)
                first_impact = _first_linked_impact(since_review, account_id, using)
                if first_impact is None:
                    status_at = "unknown"
                elif first_impact.created_at <= knowledge_at:
                    status_at = "needs_recheck_at_that_time"
                else:
                    changed_after = True
            elif uncertain_lineage:
                status_at = "unknown"

            if status_at == "unknown":
                support = KNOWLEDGE_UNKNOWN
        out.append({
            "reconciliation_id": period["reconciliation_id"],
            "period_start": period["period_start"],
            "period_end": period["period_end"],
            "status_at_knowledge": status_at,
            "today_effective_status": period["effective_status"],
            "changed_after_knowledge": changed_after,
            "support": support,
            "review_known_at_time": review is not None,
            "review_revision_known": review.revision if review else None,
            "review_reason_known_at_time": (
                review is not None and review.review_reason is not None),
            "note": (
                "Read from saved review revisions, recorded locks and "
                "account-linked impacts"
                + ("" if support == KNOWLEDGE_SUPPORTED
                   else "; no saved record dates the change this period shows "
                      "today, so its status at the requested timestamp is "
                      "unknown, never inferred")),
        })
    return out


def _first_linked_impact(impacts, account_id, using):
    # The funding register of a personal-card correction has no FA ledger code.
    # Match its immutable expense-correction posting by event and revision.
    corrections = corrections_for_funding_account(account_id, using=using)
    account_code = f"FA-{account_id}"
    for impact in impacts.order_by("created_at", "pk"):
        if account_code in (impact.account_codes or []) or corrections.filter(
            posting_record__event_key=impact.event_key,
            posting_record__revision=impact.revision,
        ).exists():
            return impact
    return None


def _parse_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if dj_timezone.is_naive(parsed):
        parsed = dj_timezone.make_aware(parsed, dt_timezone.utc)
    return parsed
