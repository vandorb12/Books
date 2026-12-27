"""M7-003 owner-only durable month review: close readiness, Mark month
reviewed, and derived Needs Recheck.

Controlling contracts: ``M7_003_TICKET.md`` (owner-only Mark month reviewed
with immutable successive decisions; revalidate readiness on submit; derive
Needs Recheck from relevant later corrections or backfill), ``M7_ROADMAP.md``
§Resolve before the affected slice starts — the accepted month-end signoff:
show close readiness and the existing blockers from the M0 reports contract;
when ready, offer Mark month reviewed; retain the reviewer, time, reviewed
month and supporting facts including disclosed follow-up; unpaid invoices,
unbilled work and missing optional receipts remain follow-up items; a later
correction or backfill that affects the reviewed month changes its effective
status to Needs Recheck, preserving the prior signoff and showing the reason;
reviewing again appends a new signoff; the action records the review without
posting or formally locking the month — plus ``M0_REPORTS.md`` §Common
controls and close behavior (the close rule and the blocker/follow-up split)
and ``M0_ACCOUNTING_CONTRACT.md`` §Corrections and closed periods (a closed
period never silently mutates; a material correction surfaces as Needs
Recheck).

What this module owns
---------------------
``month_close_readiness`` classifies one inclusive economic window (a month,
or any window a report asks about) into the two groups M0_REPORTS names:

* **close blockers** — what prevents calling the period reconciled: every
  coverage reason the accepted M7-001 reader reports for a coverage-triggering
  account (an uncovered date range, a stored Needs-Recheck or stale-lineage
  period, an unresolved register row awaiting a decision, an unreviewed
  expense capture, legacy activity with unresolved history in the window),
  plus a defensive exactness check of recorded mixed allocations;
* **disclosed follow-ups** — what stays visible but does not block close
  (owner-accepted, M0_REPORTS and the M7-001 coverage rule): unbilled work,
  unpaid invoices, invoices awaiting submission, missing *optional* receipts,
  pending payment notices, Needs-Review receipts and unexplained fund
  remainders, proposed refund intents, receipts not yet ledger-reviewed,
  legacy archives outside the window that still need reconstruction, personal
  registers with no known business activity that are not reviewed here, and
  formally locked periods (the lock policy itself remains OPEN, M4-PERIOD-001).

``mark_month_reviewed`` is the only write path. It revalidates readiness at
submit (a review is never granted from a stale preview), refuses while a
blocker stands, and appends one immutable ``MonthReview`` revision per month.
An exact retry of the same request returns the recorded review; a changed
payload under the same request id is refused. Competing signoffs are resolved
atomically the way every other reviewed command in this app resolves them
(``core.db_conflicts``): SQLite either refuses the stale write or refuses the
claimed ``(month_start, revision)`` uniqueness, and the loser is refused with
nothing partially written — never a second row for the same revision and never
an overwrite of a prior decision.

``month_review_status`` derives the month's *effective* review state from the
signoffs plus the durable facts later changes left behind, reading only:

* ``PeriodImpact`` rows (the append-only correction-impact record) created
  after the signoff whose affected range overlaps the month;
* the reconciliation flip facts — the M6-005 handoff names the stored flip
  (status Needs Recheck with the prior review retained) as the authority for
  which closed periods need reverifying, and a stored Reconciled period whose
  accepted lineage no longer re-resolves today is reported stale;
* newly posted business activity (economic date inside the month, recorded
  after the signoff, not a balance-only opening/bridge) — the backfill case;
* newly imported register rows inside the month that still await a decision.

A Needs Recheck month keeps every prior signoff inspectable; reviewing again
— after the underlying gap or flip is resolved through the accepted review
services — appends the next revision.

Boundary: this module writes ``MonthReview`` rows and nothing else — no
journal entry or line, no posting record, no PeriodImpact, no reconciliation
status change, no lock or unlock (formal lock policy remains OPEN). Reports
are derived views; the month's stored signoffs are decisions, not sources of
financial truth. Money is integer cents throughout.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import uuid

from django.db import IntegrityError, OperationalError, transaction
from django.utils import timezone

from . import ledger_cutover as cv
from .report_operations import build_receivables_as_of
from .db_conflicts import is_serialization_conflict
from .models import (
    CLIENT_PAYMENT_PENDING,
    CLIENT_PAYMENT_RECEIVED,
    FUND_PURPOSE_NEEDS_REVIEW,
    JOURNAL_STATUS_POSTED,
    MonthReview,
    RECONCILIATION_LOCKED,
    RECONCILIATION_NEEDS_RECHECK,
    RECONCILIATION_RECONCILED,
    REFUND_INTENT_PROPOSED,
    ClientFundClassification,
    ClientPayment,
    ExpenseCapture,
    ExpenseCorrection,
    ExpenseReview,
    HistoricalBatchItem,
    HistoricalExpenseBatchItem,
    JournalEntry,
    MileageTrip,
    PeriodImpact,
    PostingRecord,
    ReceiptComponentReview,
    RefundIntent,
    ReimbursablePurchase,
    StatementImportRow,
    StatementMovement,
    StatementReconciliation,
    month_end_for,
)
from .report_coverage import (
    REASON_LEGACY_OUTSIDE_STATEMENT_COVERAGE,
    REASON_UNRESOLVED_REGISTER_ROWS,
    REASON_UNREVIEWED_EXPENSE_CAPTURES,
    report_coverage,
)
from .report_scope import build_report_request
from .statement_reconciliation_status import (
    EFFECTIVE_STALE,
    effective_status_for_period,
)

MONTH_REVIEW_VERSION = "m7-003-month-review-2"

#: Derived effective states of a month's review. They are read-time
#: derivations over the immutable signoffs plus the durable change records;
#: they are never stored on the signoff rows themselves.
REVIEW_NOT_REVIEWED = "not_reviewed"
REVIEW_CURRENT = "reviewed_current"
REVIEW_NEEDS_RECHECK = "needs_recheck"

REVIEW_STATUS_LABELS = {
    REVIEW_NOT_REVIEWED: "Not reviewed",
    REVIEW_CURRENT: "Reviewed — current against today's facts",
    REVIEW_NEEDS_RECHECK: "Needs Recheck — prior review retained",
}

#: Why a Needs Recheck was derived. Each names the durable record that says
#: so, exactly as M6_M7_HANDOFF §4 requires: the flip facts are the authority
#: for which closed periods need reverifying; PeriodImpact names the affected
#: range and event; posted activity and new register rows name backfill and
#: newly imported consequential rows.
IMPACT_CORRECTION = "correction_impact"
IMPACT_RECONCILIATION_FLIP = "reconciliation_flip"
IMPACT_RECONCILIATION_STALE = "reconciliation_stale_lineage"
IMPACT_NEW_ACTIVITY = "newly_recorded_activity"
IMPACT_BACKFILL_ITEM = "backfilled_source"
IMPACT_NEW_REGISTER_ROW = "newly_imported_register_row"

#: Follow-up kinds that M0_REPORTS and the accepted M7-001 rule keep visible
#: but never close-blocking.
FOLLOWUP_UNPAID_INVOICES = "unpaid_invoices"
FOLLOWUP_AWAITING_SUBMISSION = "invoices_awaiting_submission"
FOLLOWUP_UNBILLED_WORK = "unbilled_work"
FOLLOWUP_MISSING_OPTIONAL_RECEIPTS = "missing_optional_receipts"
FOLLOWUP_PENDING_NOTICES = "pending_payment_notices"
FOLLOWUP_NEEDS_REVIEW_RECEIPTS = "receipts_needing_review"
FOLLOWUP_UNEXPLAINED_FUNDS = "unexplained_fund_remainders"
FOLLOWUP_REFUND_INTENTS = "proposed_refund_intents"
FOLLOWUP_UNREVIEWED_RECEIPT_POSTINGS = "receipts_awaiting_ledger_review"
FOLLOWUP_LEGACY_RECONSTRUCTION = "legacy_reconstruction_gaps"
FOLLOWUP_PERSONAL_UNREVIEWED = "personal_registers_not_reviewed"
FOLLOWUP_LOCKED_PERIODS = "formally_locked_periods"

#: How many times a signoff command re-reads the committed state before it
#: gives up on a genuine serialization race (the accepted M4 pattern: bounded
#: retries, then a named conflict with nothing written).
MAX_SIGNOFF_ATTEMPTS = 6

_MONTH_UNIQUE_COLUMNS = ("ledger_month_review.month_start",
                         "ledger_month_review.revision")
_MONTH_REQUEST_UNIQUE_COLUMN = "ledger_month_review.request_id"


class MonthReviewError(Exception):
    """Base for every month-review refusal."""


class MonthReviewInputError(MonthReviewError):
    """The request is malformed: a date that is not the first day of a month,
    a missing reviewer or reason, a non-UUID request id, or a digest that is
    not a SHA-256 hex. Nothing is guessed at."""


class MonthReviewBlocked(MonthReviewError):
    """A close blocker stands: the month cannot be marked reviewed until the
    named blocker is resolved through its accepted review service."""


class MonthReviewStale(MonthReviewError):
    """The close facts changed between the readiness preview and the submit;
    the recorded readiness no longer matches what the owner previewed."""


class MonthReviewReplayConflict(MonthReviewError):
    """The same request id was replayed with a changed payload. The recorded
    review stands unchanged."""


class MonthReviewConflict(MonthReviewError):
    """A competing signoff claimed this month first. Nothing was appended."""


# --- month shape ---------------------------------------------------------------


def month_bounds(month_first: datetime.date) -> tuple[datetime.date, datetime.date]:
    """The inclusive (first day, last day) pair of one calendar month."""
    if type(month_first) is not datetime.date:
        raise MonthReviewInputError(
            "a month review is keyed on the first day of a calendar month "
            "(a date, not a datetime).")
    if month_first.day != 1:
        raise MonthReviewInputError(
            f"{month_first.isoformat()} is not the first day of a month: a "
            "month review names one whole calendar month.")
    return month_first, month_end_for(month_first)


def _require_uuid(value, label: str) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        raise MonthReviewInputError(
            f"{label} must be a UUID so a retried request can be recognised "
            "as the same request.") from None


def _require_sha256(value, label: str) -> str:
    if (isinstance(value, str) and len(value) == 64
            and all(c in "0123456789abcdef" for c in value)):
        return value
    raise MonthReviewInputError(
        f"{label} must be the SHA-256 hex digest of the readiness facts the "
        "owner previewed.")


def _canonical_sha256(payload) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"),
                   default=str).encode("utf-8")).hexdigest()


# --- close readiness -------------------------------------------------------------


def month_close_readiness(month_first: datetime.date, *,
                          using: str = "default") -> dict:
    """Classify one calendar month into close blockers and disclosed
    follow-ups, on top of the accepted M7-001 coverage reader.

    The blocker/follow-up split is exactly the owner-accepted M0_REPORTS close
    rule: Reconciled-ready needs every tracked statement covered, every
    imported row decided, allocations exactly balanced, and no unresolved
    candidate that could change a posting; unbilled work, unpaid invoices and
    missing optional receipts remain visible follow-up but never block.
    """
    start, end = month_bounds(month_first)
    request = build_report_request(start_date=start, end_date=end, using=using)
    coverage = report_coverage(request, using=using)
    return _readiness_from_coverage(request, start, end, coverage, using=using)


def window_close_readiness(request: dict, *, using: str = "default") -> dict:
    """The same close classification over any report request window. The
    operational close-exception report and the month review share exactly this
    one classification over the shared request, so the page a close blocker
    names and the signoff a blocker refuses can never disagree."""
    if not isinstance(request, dict) or "economic_window" not in request:
        raise MonthReviewInputError(
            "window close readiness consumes a request built by "
            "core.report_scope.build_report_request.")
    start = datetime.date.fromisoformat(request["economic_window"]["start"])
    end = datetime.date.fromisoformat(request["economic_window"]["end"])
    coverage = report_coverage(request, using=using)
    return _readiness_from_coverage(request, start, end, coverage, using=using)


def _readiness_from_coverage(request: dict, start: datetime.date,
                             end: datetime.date, coverage: dict,
                             *, using: str) -> dict:
    blockers: list = []
    followups: list = []

    # 1. Every coverage reason the accepted reader reports is a close blocker:
    #    each one is an uncovered date, an undecided register row, an
    #    unreviewed capture or unresolved legacy history on an account this
    #    period must cover (M0_REPORTS: "all imported rows affecting that
    #    period are matched/classified ... no unresolved duplicate or transfer
    #    candidate could change a posting").
    for reason in coverage["reasons"]:
        blocker = {
            "source": "coverage",
            "kind": reason["kind"],
            "account_id": reason.get("account_id"),
            "account_name": reason.get("account_name"),
            "scope_group": reason.get("scope_group"),
            "start": reason["start"], "end": reason["end"],
            "days": reason["days"],
            "detail": reason["detail"],
        }
        for key in ("movement_ids", "capture_ids", "legacy_invoice_ids",
                    "activity_on_uncovered_dates"):
            if reason.get(key):
                blocker[key] = reason[key]
        if reason["kind"] == REASON_UNRESOLVED_REGISTER_ROWS:
            blocker["candidate_counts"] = _candidate_counts(
                blocker.get("movement_ids") or [], using=using)
        blockers.append(blocker)

    # The business-report coverage rule excludes personal-only accounts.
    # Month-end close separately requires every imported row in the period
    # to be resolved, including rows on those accounts.
    unresolved_personal = (StatementMovement.objects.using(using)
                           .filter(statement_date__gte=start,
                                   statement_date__lte=end,
                                   resolution__isnull=True,
                                   account_id__in=[
                                       account["id"] for account in coverage["accounts"]
                                       if not account["triggers_coverage"]])
                           .select_related("account")
                           .order_by("account_id", "statement_date", "id"))
    for movement in unresolved_personal:
        blockers.append({
            "source": "register",
            "kind": REASON_UNRESOLVED_REGISTER_ROWS,
            "account_id": movement.account_id,
            "account_name": movement.account.name,
            "start": movement.statement_date.isoformat(),
            "end": movement.statement_date.isoformat(),
            "days": 1,
            "movement_ids": [movement.pk],
            "detail": "This imported row still requires a match or classification.",
        })

    unregistered = (StatementImportRow.objects.using(using)
                    .filter(statement_date__gte=start, statement_date__lte=end)
                    .exclude(movement__isnull=False)
                    .exclude(movement_source__isnull=False)
                    .select_related("statement_import__profile__account")
                    .order_by("statement_import_id", "ordinal"))
    for row in unregistered:
        account = row.statement_import.profile.account
        blockers.append({
            "source": "statement_import",
            "kind": "unregistered_statement_rows",
            "account_id": account.pk,
            "account_name": account.name,
            "start": row.statement_date.isoformat(),
            "end": row.statement_date.isoformat(),
            "days": 1,
            "statement_row_ids": [row.pk],
            "detail": "This imported statement row is not registered or linked to a movement.",
        })

    # 2. Defensive exactness of recorded mixed allocations (M0_REPORTS:
    #    "business/mixed allocations balance exactly"). The accepted posting
    #    services already enforce this at the cent; a violation here means
    #    stored data the services never produced and must block close.
    for row in _split_imbalances(start, end, using=using):
        blockers.append({"source": "allocation", **row})

    # 3. Disclosed follow-ups — visible, never blocking (owner-accepted).
    followups.extend(_operational_followups(start, end, using=using))

    # 4. Personal registers with no known business activity: the accepted
    #    M7-001 rule keeps them out of blockers; their unreviewed month is
    #    still reported honestly.
    for account in coverage["accounts"]:
        if account["triggers_coverage"] or not account["gaps"]:
            continue
        followups.append({
            "kind": FOLLOWUP_PERSONAL_UNREVIEWED,
            "account_id": account["id"], "account_name": account["name"],
            "gaps": account["gaps"],
            "detail": (
                f"{account['name']} is a personal register with no business "
                "activity recorded in this window; its month is not reviewed "
                "here. Per the accepted coverage rule it never blocks a "
                "business close, and its personal balance stays out of "
                "business figures."),
        })

    # 5. Formally locked periods overlapping the window: a lock is a stored
    #    accepted status, not a gap; the OPEN lock policy (M4-PERIOD-001)
    #    keeps it a disclosed status fact, never a signoff blocker here.
    locked = (StatementReconciliation.objects.using(using)
              .filter(status=RECONCILIATION_LOCKED,
                      period_start__lte=end, period_end__gte=start)
              .select_related("account").order_by("account_id", "period_start"))
    for period in locked:
        followups.append({
            "kind": FOLLOWUP_LOCKED_PERIODS,
            "account_id": period.account_id, "account_name": period.account.name,
            "reconciliation_id": period.pk,
            "start": period.period_start.isoformat(),
            "end": period.period_end.isoformat(),
            "detail": ("This period is formally locked; corrections against it "
                       "are blocked pending an explicit reviewed resolution. "
                       "The lock/unlock policy remains an open decision "
                       "(M4-PERIOD-001)."),
        })

    reconciliation = [{
        "id": account["id"], "name": account["name"],
        "scope_group": account["scope_group"],
        "ledger_code": account["ledger_code"],
        "triggers_coverage": account["triggers_coverage"],
        "checkpoint_status": account["checkpoint_status"],
        "gap_count": len(account["gaps"]),
        "reviewed_periods": [
            {"reconciliation_id": period["reconciliation_id"],
             "period_start": period["period_start"],
             "period_end": period["period_end"],
             "stored_status": period["stored_status"],
             "effective_status": period["effective_status"],
             "stale_reason": period["stale_reason"],
             "latest_review_revision": period["latest_review_revision"]}
            for period in account["reviewed_periods"]],
    } for account in coverage["accounts"]]

    digest_payload = {
        "version": MONTH_REVIEW_VERSION,
        "window": request["economic_window"],
        "coverage_status": coverage["coverage_status"],
        "blockers": blockers,
        "followups": followups,
        "reconciliation": reconciliation,
    }

    return {
        "version": MONTH_REVIEW_VERSION,
        "window": request["economic_window"],
        "timezone": request["timezone"],
        "basis": request["basis"],
        "generation_time": request["generation_time"],
        "coverage_status": coverage["coverage_status"],
        "coverage_reasons": coverage["reasons"],
        "blockers": blockers,
        "followups": followups,
        "reconciliation": reconciliation,
        "ready": not blockers,
        "readiness_digest": _canonical_sha256(digest_payload),
        "claims": {
            "blocker_meaning": (
                "A close blocker is a fact the accepted close rule says must "
                "be resolved before the period can be called reconciled: an "
                "uncovered date, an undecided register row, an unreviewed "
                "capture, unresolved legacy history, or an allocation that "
                "does not balance to the cent."),
            "followup_meaning": (
                "A disclosed follow-up stays visible without blocking close "
                "(owner-accepted, M0_REPORTS): unbilled work, unpaid "
                "invoices, and missing optional receipts are follow-up "
                "items, not reconciliation failures."),
            "review_is_not_a_lock": (
                "Marking a month reviewed records the owner's operational "
                "review decision. It posts nothing and does not formally "
                "lock the month; the formal lock policy remains OPEN."),
            "not_tax_certification": (
                "This is an operational close review, not a legal or tax "
                "certification (M0_REPORTS)."),
        },
    }


def _candidate_counts(movement_ids: list, *, using: str) -> dict:
    """How many existing-event candidates each undecided register row still
    has open (M0_REPORTS: "no unresolved duplicate or transfer candidate
    could change a posting"). The candidate finder is read-only."""
    from .statement_match_candidates import find_existing_candidates

    counts: dict = {}
    for movement_id in movement_ids:
        try:
            counts[str(movement_id)] = len(
                find_existing_candidates(movement_id))
        except Exception:
            # A movement whose candidates cannot be enumerated still awaits a
            # decision; the row itself already blocks. Report the failure
            # honestly instead of guessing a count.
            counts[str(movement_id)] = None
    return counts


def _split_imbalances(start: datetime.date, end: datetime.date,
                      *, using: str) -> list:
    """Recorded mixed allocations whose parts do not add to the whole."""
    out: list = []
    reviews = (ExpenseReview.objects.using(using)
               .filter(capture__capture_date__gte=start,
                       capture__capture_date__lte=end))
    for review in reviews:
        if (int(review.business_cents or 0) + int(review.personal_cents or 0)
                != int(review.capture_amount_cents)):
            out.append({
                "kind": "allocation_imbalance",
                "detail": (
                    f"Expense review #{review.pk} records "
                    f"{review.business_cents} + {review.personal_cents} cents "
                    f"against a captured {review.capture_amount_cents} cents; "
                    "a mixed allocation must balance exactly."),
                "record_id": review.pk,
            })
    corrections = ExpenseCorrection.objects.using(using).filter(
        effective_date__gte=start, effective_date__lte=end)
    for correction in corrections:
        if (int(correction.business_cents or 0)
                + int(correction.personal_cents or 0)
                != int(correction.amount_cents)):
            out.append({
                "kind": "allocation_imbalance",
                "detail": (
                    f"Expense correction #{correction.pk} records "
                    f"{correction.business_cents} + {correction.personal_cents} "
                    f"cents against a movement of {correction.amount_cents} "
                    "cents; a corrected split must balance exactly."),
                "record_id": correction.pk,
            })
    return out


def _operational_followups(start: datetime.date, end: datetime.date,
                           *, using: str) -> list:
    """The follow-up sections M0_REPORTS keeps visible: billing support and
    Needs Review items. Every row reuses the accepted derived projections —
    this never recalculates receivables a second way."""
    from .funds import payment_funds_summary

    followups: list = []
    today = timezone.localdate()
    as_of = min(today, end)

    # Unpaid invoices and unbilled work — the attention counts the accepted
    # receivables projection already derives.
    book = build_receivables_as_of(as_of, using=using)
    attention = book["attention"]
    gaps = [row for row in book["disclosures"] if row["kind"].startswith("undated_")]
    if gaps:
        followups.append({
            "kind": "undated_receivables", "count": len(gaps),
            "detail": f"Missing dates affect {len(gaps)} receivables records. "
                      "Check the history disclosures in Receivables aging.",
        })
    if attention["open_count"] or attention["outstanding_cents"]:
        followups.append({
            "kind": FOLLOWUP_UNPAID_INVOICES,
            "count": attention["open_count"],
            "outstanding_cents": attention["outstanding_cents"],
            "overdue_count": attention["overdue_count"],
            "invoices": [
                {"invoice_id": row["invoice"].pk,
                 "number": row["invoice"].number,
                 "client": row["invoice"].client.name,
                 "due_date": (row["due_date"].isoformat()
                              if row["due_date"] else None),
                 "balance_cents": row["balance_cents"],
                 "is_overdue": row["is_overdue"]}
                for row in book["open_submitted"]],
            "detail": ("Issued invoices with an outstanding balance as of "
                       f"{as_of.isoformat()}. An unpaid invoice is a follow-up "
                       "item, never a close blocker (M0_REPORTS), and never "
                       "cash-basis revenue (M0_ACCOUNTING_CONTRACT 5)."),
        })
    if attention["awaiting_count"]:
        followups.append({
            "kind": FOLLOWUP_AWAITING_SUBMISSION,
            "count": attention["awaiting_count"],
            "invoices": [
                {"invoice_id": row["invoice"].pk,
                 "number": row["invoice"].number,
                 "client": row["invoice"].client.name}
                for row in book["awaiting_submission"]],
            "detail": (f"As of {as_of.isoformat()}, these invoices awaited submission. They stay "
                       "in Awaiting submission even when their accepted due "
                       "date has passed (DEC-M3-QUEUE-001)."),
        })
    if attention["unbilled_count"]:
        weeks = _unbilled_weeks()
        followups.append({
            "kind": FOLLOWUP_UNBILLED_WORK,
            "count": attention["unbilled_count"],
            "work_week_ids": [week.pk for week in weeks],
            "detail": ("Current work queue (all dates): confirmed positive-hour weeks are not allocated "
                       "to an invoice. Unbilled work is a follow-up item, "
                       "never a close blocker (M0_REPORTS)."),
        })

    # Missing optional receipts (optional per M2/M5: a purchase without one
    # is a checklist item, not a failure). A capture backfilled from a client
    # purchase shares that purchase's identity, so its receipt counts too.
    pending_capture_ids = []
    for capture in (ExpenseCapture.objects.using(using)
                    .filter(capture_date__gte=start, capture_date__lte=end)
                    .exclude(receipts__is_current=True)
                    .select_related("linked_purchase")):
        if (capture.linked_purchase_id is not None
                and capture.linked_purchase.current_receipt is not None):
            continue
        pending_capture_ids.append(capture.pk)
    purchases_without = [
        purchase.pk for purchase in
        ReimbursablePurchase.objects.using(using)
        .filter(purchase_date__gte=start, purchase_date__lte=end)
        if purchase.current_receipt is None]
    unbilled_trip_ids = list(
        MileageTrip.objects.using(using)
        .filter(trip_date__gte=start, trip_date__lte=end,
                allocations__isnull=True)
        .values_list("pk", flat=True))
    if pending_capture_ids or purchases_without or unbilled_trip_ids:
        followups.append({
            "kind": FOLLOWUP_MISSING_OPTIONAL_RECEIPTS,
            "expense_capture_ids": pending_capture_ids,
            "purchase_ids": purchases_without,
            "mileage_trip_ids": unbilled_trip_ids,
            "detail": ("Expenses, client purchases or trips in this window "
                       "have no receipt on file. Receipts are optional "
                       "evidence (M2/M5): missing ones are follow-up items "
                       "for the billing checklist, never close blockers."),
        })

    # Needs Review visibility: pending notices, flagged receipts, unexplained
    # remainders, proposed refund intents, receipts not yet ledger-reviewed.
    pending_notices = ClientPayment.objects.using(using).filter(
        status=CLIENT_PAYMENT_PENDING,
        notice_date__gte=start, notice_date__lte=end)
    if pending_notices.exists():
        followups.append({
            "kind": FOLLOWUP_PENDING_NOTICES,
            "payment_ids": [p.pk for p in pending_notices],
            "detail": ("A payment notice is recorded but the money is not "
                       "confirmed received; pending evidence funds nothing "
                       "(DEC-M3-EVIDENCE-001) and stays a follow-up item."),
        })
    flagged = ClientPayment.objects.using(using).filter(
        status=CLIENT_PAYMENT_RECEIVED, needs_review=True,
        received_on__gte=start, received_on__lte=end)
    if flagged.exists():
        followups.append({
            "kind": FOLLOWUP_NEEDS_REVIEW_RECEIPTS,
            "payment_ids": [p.pk for p in flagged],
            "detail": ("A received receipt is flagged Needs Review; an "
                       "uncertain receipt never acquires a guessed income "
                       "category (M0_ACCOUNTING_CONTRACT)."),
        })
    unexplained = []
    for classification in ClientFundClassification.objects.using(using).filter(
            purpose=FUND_PURPOSE_NEEDS_REVIEW,
            payment__received_on__gte=start,
            payment__received_on__lte=end).select_related("payment"):
        summary = payment_funds_summary(classification.payment)
        if summary["available_cents"] or summary["reserved_cents"]:
            unexplained.append(classification.payment_id)
    if unexplained:
        followups.append({
            "kind": FOLLOWUP_UNEXPLAINED_FUNDS,
            "payment_ids": unexplained,
            "detail": ("A receipt's remainder still has no reviewed business "
                       "purpose; it stays in Needs Review until the owner "
                       "classifies it."),
        })
    intents = RefundIntent.objects.using(using).filter(
        status=REFUND_INTENT_PROPOSED, created_at__date__gte=start,
        created_at__date__lte=end)
    if intents.exists():
        followups.append({
            "kind": FOLLOWUP_REFUND_INTENTS,
            "intent_ids": [i.pk for i in intents],
            "detail": ("A refund intent reserves funds but moves none; it "
                       "stays visible until confirmed or cancelled."),
        })
    unreviewed_receipts = []
    for payment in ClientPayment.objects.using(using).filter(
            status=CLIENT_PAYMENT_RECEIVED,
            received_on__gte=start, received_on__lte=end):
        if (ReceiptComponentReview.objects.using(using)
                .filter(payment=payment).exists()):
            continue
        if (PostingRecord.objects.using(using)
                .filter(event_key=f"evt-receipt-{payment.pk}").exists()):
            continue
        unreviewed_receipts.append(payment.pk)
    if unreviewed_receipts:
        followups.append({
            "kind": FOLLOWUP_UNREVIEWED_RECEIPT_POSTINGS,
            "payment_ids": unreviewed_receipts,
            "detail": ("A confirmed receipt has no ledger review recorded "
                       "yet, so its cash-basis income effect is not posted. "
                       "The receipt review queue is where the owner decides "
                       "it (M4-003 C1a)."),
        })

    # Legacy archives that still need reconstruction, outside the coverage
    # reader's in-window reason.
    legacy_gap_rows = [row for row in book["legacy_reconstruction"]]
    if legacy_gap_rows:
        followups.append({
            "kind": FOLLOWUP_LEGACY_RECONSTRUCTION,
            "legacy_invoice_ids": [row["legacy"].pk for row in legacy_gap_rows],
            "detail": ("Reviewed legacy archives still carry an unknown "
                       "balance, an externally settled reconstruction gap, or "
                       "an unreviewed baseline. They stay outside ordinary "
                       "paid/unpaid totals until reconstructed (M3-005)."),
        })

    return followups


def _unbilled_weeks():
    """Confirmed positive-hour weeks not allocated and not legacy-covered —
    the same selection the accepted unbilled queue and M3 attention count
    use (``core.receivables.unbilled_work_count``)."""
    from .receivables import unallocated_weeks
    return [week for week in unallocated_weeks() if week.effective_hours > 0]


# --- signoff history and derived review status ------------------------------------


def _signoffs(month_first: datetime.date, *, using: str) -> list:
    return list(MonthReview.objects.using(using)
                .filter(month_start=month_first).order_by("revision"))


def _signoff_row(review: MonthReview) -> dict:
    """One immutable signoff exactly as recorded — every revision stays
    inspectable, and a Needs Recheck never hides an earlier decision."""
    return {
        "review_id": str(review.review_id),
        "request_id": str(review.request_id),
        "revision": review.revision,
        "month_start": review.month_start.isoformat(),
        "month_end": review.month_end.isoformat(),
        "reviewer": review.reviewer,
        "reviewed_at": review.reviewed_at.isoformat(),
        "review_reason": review.review_reason,
        "preview_digest": review.preview_digest,
        "followups_disclosed": review.followups_disclosed,
        "recorded_at": review.created_at.isoformat(),
    }


def _derive_review_status(start: datetime.date, end: datetime.date,
                          latest: MonthReview, *, using: str) -> dict:
    """Derive the month's effective state against one signoff. Reads only.

    M6_M7_HANDOFF §4: the reconciliation flip facts are the authority for
    *which closed periods* need reverifying; ``PeriodImpact`` names the
    affected event and date range; newly posted activity and newly imported
    rows name backfill and newly consequential register rows. A change is
    relevant only when it was recorded after the signoff and touches this
    month's economic dates.
    """
    after = latest.reviewed_at
    reasons: list = []

    for impact in (PeriodImpact.objects.using(using)
                   .filter(created_at__gt=after,
                           date_from__lte=end, date_to__gte=start)
                   .order_by("created_at", "id")):
        reasons.append({
            "kind": IMPACT_CORRECTION,
            "impact_id": impact.pk,
            "event_key": impact.event_key,
            "revision": impact.revision,
            "strategy": impact.strategy,
            "actor": impact.actor,
            "reason": impact.reason,
            "date_from": impact.date_from.isoformat(),
            "date_to": impact.date_to.isoformat(),
            "account_codes": list(impact.account_codes or []),
            "detail": (
                f"A later correction of event {impact.event_key} "
                f"(revision {impact.revision}, {impact.strategy}) affected "
                f"{impact.date_from.isoformat()}..{impact.date_to.isoformat()},"
                " overlapping this month."),
        })

    periods = (StatementReconciliation.objects.using(using)
               .filter(period_start__lte=end, period_end__gte=start)
               .select_related("account").order_by("account_id", "period_start"))
    for period in periods:
        if period.status == RECONCILIATION_NEEDS_RECHECK:
            if period.updated_at > after:
                reasons.append({
                    "kind": IMPACT_RECONCILIATION_FLIP,
                    "reconciliation_id": period.pk,
                    "account_id": period.account_id,
                    "account_name": period.account.name,
                    "period_start": period.period_start.isoformat(),
                    "period_end": period.period_end.isoformat(),
                    "prior_review_retained": bool(period.prior_review) or (
                        period.reconciliation_reviews.exists()),
                    "detail": (
                        f"{period.account.name}'s period "
                        f"{period.period_start.isoformat()}.."
                        f"{period.period_end.isoformat()} was moved to Needs "
                        "Recheck after this signoff, with the prior review "
                        "retained. The flip fact is the authority for which "
                        "closed periods need reverifying (M6_M7_HANDOFF)."),
                })
            continue
        if period.status != RECONCILIATION_RECONCILED:
            continue
        root_state = cv.current_checkpoint_state(period.account, using=using)
        effective = effective_status_for_period(
            period, root_state=root_state, using=using)
        if effective["effective_status"] == EFFECTIVE_STALE:
            reasons.append({
                "kind": IMPACT_RECONCILIATION_STALE,
                "reconciliation_id": period.pk,
                "account_id": period.account_id,
                "account_name": period.account.name,
                "period_start": period.period_start.isoformat(),
                "period_end": period.period_end.isoformat(),
                "stale_reason": effective["stale_reason"],
                "detail": (
                    f"{period.account.name}'s reviewed period "
                    f"{period.period_start.isoformat()}.."
                    f"{period.period_end.isoformat()} no longer re-resolves "
                    "against the account's current verified checkpoint: "
                    + (effective["stale_reason"] or "its lineage is stale.")),
            })

    balance_only = set(cv.balance_only_lineage(using=using))
    new_activity = (JournalEntry.objects.using(using)
                    .filter(status=JOURNAL_STATUS_POSTED,
                            economic_date__gte=start, economic_date__lte=end,
                            recorded_at__gt=after)
                    .order_by("economic_date", "id"))
    for entry in new_activity:
        if entry.pk in balance_only:
            # A balance-only opening/bridge entry re-anchors a balance on one
            # date; it is reviewed through the cutover services, and its
            # lineage change already surfaces as a reconciliation reason.
            continue
        reasons.append({
            "kind": IMPACT_NEW_ACTIVITY,
            "entry_id": entry.pk,
            "economic_date": entry.economic_date.isoformat(),
            "entry_type": entry.entry_type,
            "event_key": entry.event_key or None,
            "detail": (
                f"Journal entry #{entry.pk} dated "
                f"{entry.economic_date.isoformat()} inside this month was "
                "recorded after the signoff: newly backfilled or newly "
                "reviewed activity the prior decision never saw."),
        })

    for item_model, label in ((HistoricalBatchItem, "backfilled receipt"),
                              (HistoricalExpenseBatchItem,
                               "backfilled expense source")):
        rows = item_model.objects.using(using).filter(
            economic_date__gte=start, economic_date__lte=end,
            created_at__gt=after)
        for item in rows:
            reasons.append({
                "kind": IMPACT_BACKFILL_ITEM,
                "item_id": item.pk,
                "economic_date": item.economic_date.isoformat(),
                "detail": (
                    f"A {label} (record #{item.pk}) dated "
                    f"{item.economic_date.isoformat()} inside this month was "
                    "backfilled after the signoff."),
            })

    resolved_ids = (StatementMovement.objects.using(using)
                    .filter(resolution__isnull=False)
                    .values_list("pk", flat=True))
    new_rows = (StatementMovement.objects.using(using)
                .filter(statement_date__gte=start, statement_date__lte=end,
                        created_at__gt=after)
                .exclude(pk__in=list(resolved_ids))
                .select_related("account").order_by("statement_date", "id"))
    for movement in new_rows:
        reasons.append({
            "kind": IMPACT_NEW_REGISTER_ROW,
            "movement_id": movement.pk,
            "account_id": movement.account_id,
            "account_name": movement.account.name,
            "statement_date": movement.statement_date.isoformat(),
            "detail": (
                f"A register row on {movement.account.name} dated "
                f"{movement.statement_date.isoformat()} inside this month was "
                "imported after the signoff and still awaits a decision."),
        })

    new_staged_rows = (StatementImportRow.objects.using(using)
                       .filter(statement_date__gte=start, statement_date__lte=end,
                               statement_import__created_at__gt=after)
                       .exclude(movement__isnull=False)
                       .exclude(movement_source__isnull=False)
                       .select_related("statement_import__profile__account"))
    for row in new_staged_rows:
        reasons.append({
            "kind": IMPACT_NEW_REGISTER_ROW,
            "statement_row_id": row.pk,
            "account_id": row.statement_import.profile.account_id,
            "statement_date": row.statement_date.isoformat(),
            "detail": "A newly imported statement row awaits registration or duplicate review.",
        })

    if reasons:
        return {"status": REVIEW_NEEDS_RECHECK,
                "status_label": REVIEW_STATUS_LABELS[REVIEW_NEEDS_RECHECK],
                "reasons": reasons}
    return {"status": REVIEW_CURRENT,
            "status_label": REVIEW_STATUS_LABELS[REVIEW_CURRENT],
            "reasons": []}


def month_review_status(month_first: datetime.date, *,
                        using: str = "default") -> dict:
    """One month's effective review state: every signoff revision plus the
    derived Needs Recheck reasons against the latest one. Reads only; a
    Needs Recheck never edits, hides or removes a prior signoff."""
    start, end = month_bounds(month_first)
    signoffs = _signoffs(start, using=using)
    if not signoffs:
        return {
            "version": MONTH_REVIEW_VERSION,
            "month": {"start": start.isoformat(), "end": end.isoformat()},
            "status": REVIEW_NOT_REVIEWED,
            "status_label": REVIEW_STATUS_LABELS[REVIEW_NOT_REVIEWED],
            "latest_signoff": None,
            "signoffs": [],
            "needs_recheck_reasons": [],
            "claims": {
                "meaning": ("The owner has not marked this month reviewed. "
                            "Readiness below says what would block or disclose "
                            "at signoff."),
            },
        }
    latest = signoffs[-1]
    derived = _derive_review_status(start, end, latest, using=using)
    return {
        "version": MONTH_REVIEW_VERSION,
        "month": {"start": start.isoformat(), "end": end.isoformat()},
        "status": derived["status"],
        "status_label": derived["status_label"],
        "latest_signoff": _signoff_row(latest),
        "signoffs": [_signoff_row(review) for review in signoffs],
        "needs_recheck_reasons": derived["reasons"],
        "claims": {
            "meaning": (
                "Needs Recheck is derived, not stored on the decision: it "
                "means a later correction, backfill, reconciliation flip or "
                "stale lineage touched this month after the latest signoff. "
                "Every prior signoff stays inspectable, and reviewing again "
                "appends the next revision."),
            "prior_reviews_retained": True,
        },
    }


def month_review_view(month_first: datetime.date, *,
                      using: str = "default") -> dict:
    """Everything one owner page shows for one month: the readiness
    classification (with its blockers and disclosed follow-ups), the derived
    review status, and the full immutable signoff history."""
    readiness = month_close_readiness(month_first, using=using)
    review = month_review_status(month_first, using=using)
    readiness["review"] = review
    return readiness


# --- the signoff command -----------------------------------------------------------


def _request_fingerprint(request_id: uuid.UUID, month_start: datetime.date,
                         reviewer: str, reason: str,
                         expected_digest: str) -> str:
    return _canonical_sha256({
        "request_id": str(request_id),
        "month_start": month_start.isoformat(),
        "reviewer": reviewer,
        "review_reason": reason,
        "expected_digest": expected_digest,
    })


def mark_month_reviewed(month_first: datetime.date, *, reviewer: str,
                        reason: str, expected_digest: str, request_id,
                        using: str = "default") -> dict:
    """Mark one month reviewed — the only write path in this module.

    The submit revalidates everything the preview read (M7_ROADMAP: "Revalidate
    readiness on submit"): a close blocker present now refuses even if the
    preview was clean, and a readiness digest that no longer matches what the
    owner previewed is refused as stale instead of trusting the old preview.
    On success it appends the month's next immutable ``MonthReview`` revision
    inside one transaction:

    * an exact retry (same request id, same facts) returns the recorded review;
    * a changed payload under the same request id is refused;
    * a competing signoff is refused atomically — SQLite either refuses this
      transaction's stale snapshot or refuses the claimed ``(month_start,
      revision)`` uniqueness, and after bounded re-reads the loser reports
      ``MonthReviewConflict`` with nothing partially written;
    * a month already reviewed current against these same readiness facts is
      refused as a duplicate competing decision; a month in Needs Recheck is
      exactly the case where appending the next revision is correct.

    Nothing outside ``MonthReview`` is written: no journal entry or line, no
    posting record, no PeriodImpact, no reconciliation status change, no lock.
    """
    start, end = month_bounds(month_first)
    request_id = _require_uuid(request_id, "request_id")
    expected_digest = _require_sha256(expected_digest, "expected_digest")
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise MonthReviewInputError(
            "A month review records who reviewed it: the reviewer name is "
            "required.")
    if not isinstance(reason, str) or not reason.strip():
        raise MonthReviewInputError(
            "A month review records the owner's confirmation words for this "
            "decision.")
    reviewer = reviewer.strip()
    reason = reason.strip()

    fingerprint = _request_fingerprint(request_id, start, reviewer, reason,
                                       expected_digest)
    replayed = _replayed_signoff(request_id, fingerprint, using=using)
    if replayed is not None:
        return replayed

    attempt = 1
    while True:
        try:
            with transaction.atomic(using=using):
                return _signoff_once(
                    start, end, reviewer=reviewer, reason=reason,
                    expected_digest=expected_digest, request_id=request_id,
                    fingerprint=fingerprint, using=using)
        except IntegrityError as exc:
            text = _error_text(exc)
            if _MONTH_REQUEST_UNIQUE_COLUMN in text and "unique" in text:
                # A concurrent replay of this same request won the race; the
                # recorded review is the answer, unless the payload differs.
                recorded = _replayed_signoff(request_id, fingerprint,
                                             using=using)
                if recorded is not None:
                    return recorded
                raise MonthReviewReplayConflict(
                    f"Signoff request {request_id} was already recorded with "
                    "different facts. The recorded decision stands unchanged; "
                    "preview again if new facts are intended.") from exc
            if "unique" in text and all(c in text for c in _MONTH_UNIQUE_COLUMNS):
                # Another signoff claimed this month's next revision while
                # this command was deciding. Re-read the committed state; the
                # re-validation below reproduces the idempotent repeat or
                # refuses with a named conflict.
                pass
            else:
                raise
        except OperationalError as exc:
            if not is_serialization_conflict(exc):
                raise
        if attempt >= MAX_SIGNOFF_ATTEMPTS:
            raise MonthReviewConflict(
                f"The review of {start.strftime('%B %Y')} could not claim the "
                "next signoff revision: competing reviewed commands kept "
                "claiming it. Nothing was appended; re-read the current "
                "review state and preview again.")
        attempt += 1


def _replayed_signoff(request_id: uuid.UUID, fingerprint: str,
                      *, using: str) -> dict | None:
    review = (MonthReview.objects.using(using)
              .filter(request_id=request_id).first())
    if review is None:
        return None
    if review.request_fingerprint != fingerprint:
        raise MonthReviewReplayConflict(
            f"Signoff request {request_id} was already recorded with "
            "different facts. The recorded decision stands unchanged; use a "
            "fresh preview and request to review new facts.")
    return {
        "review": review,
        "replayed": True,
        "readiness": None,
        "review_status": month_review_status(review.month_start, using=using),
    }


def _signoff_once(start: datetime.date, end: datetime.date, *, reviewer: str,
                  reason: str, expected_digest: str, request_id: uuid.UUID,
                  fingerprint: str, using: str) -> dict:
    # Revalidate readiness at submit — never from the preview's snapshot.
    readiness = month_close_readiness(start, using=using)
    if readiness["blockers"]:
        names = "; ".join(
            f"{block['kind']}"
            + (f" ({block['account_name']})" if block.get("account_name")
               else "")
            for block in readiness["blockers"])
        raise MonthReviewBlocked(
            f"{start.strftime('%B %Y')} cannot be marked reviewed: close "
            f"blockers stand — {names}. Resolve each through its accepted "
            "review service, then preview and sign off again. Nothing was "
            "recorded.")
    if readiness["readiness_digest"] != expected_digest:
        raise MonthReviewStale(
            f"The close facts for {start.strftime('%B %Y')} changed since this "
            "readiness was previewed. The signoff was refused against the "
            "stale preview; nothing was recorded. Re-preview the current "
            "readiness and confirm again.")

    latest = (MonthReview.objects.using(using)
              .filter(month_start=start).order_by("-revision").first())
    if latest is not None:
        derived = _derive_review_status(start, end, latest, using=using)
        if (derived["status"] == REVIEW_CURRENT
                and latest.preview_digest == expected_digest):
            raise MonthReviewConflict(
                f"{start.strftime('%B %Y')} already stands reviewed against "
                f"these same readiness facts (revision {latest.revision}). A "
                "competing or duplicate signoff adds no decision and was "
                "refused; nothing was appended.")

    review = MonthReview(
        request_id=request_id,
        month_start=start,
        month_end=end,
        revision=(latest.revision if latest is not None else 0) + 1,
        reviewer=reviewer,
        reviewed_at=timezone.now(),
        review_reason=reason,
        readiness_snapshot={
            "version": readiness["version"],
            "window": readiness["window"],
            "coverage_status": readiness["coverage_status"],
            "blockers": readiness["blockers"],
            "reconciliation": readiness["reconciliation"],
            "claims": readiness["claims"],
        },
        followups_disclosed=readiness["followups"],
        preview_digest=expected_digest,
        request_fingerprint=fingerprint,
    )
    review.full_clean(validate_unique=False)
    review.save(using=using)
    return {
        "review": review,
        "replayed": False,
        "readiness": readiness,
        "review_status": month_review_status(start, using=using),
    }


def _error_text(exc: Exception) -> str:
    chain, seen, current = [], set(), exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        current = (getattr(current, "__cause__", None)
                   or getattr(current, "__context__", None))
    return " ".join(str(part) for part in chain).lower()
