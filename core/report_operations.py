"""M7-003 operational report read models: who paid, what was spent, what is
still outstanding, what a close review still owes, and the preparer packet.

Controlling contracts: ``M7_003_TICKET.md`` (client/vendor/category detail,
receivables aging, reimbursements, reconciliation and close exceptions, and
the preparer packet), ``M0_REPORTS.md`` (the operational sections and the
close rule), ``M0_ACCOUNTING_CONTRACT.md`` §Report contracts (cash-basis
income from receipts only; an issued-but-unpaid invoice is an operational
receivable, never revenue; the operational receivables aging view), and the
fact provenances named in ``M6_M7_HANDOFF.md`` and ``M3_M4_HANDOFF.md``.

What this module reuses — and never recomputes
----------------------------------------------
* every monetary selection is ``core.report_scope.select_journal_lines`` —
  the same posted-line selection every M7-002 ledger report reads, so an
  operational total and its ledger twin can never disagree;
* the accepted ``core.receivables`` current-state projection supplies the
  client-detail billed-but-unpaid echo, the unbilled-work attention count and
  the whole status/aging vocabulary — payment status stays derived from
  applied payments, never a paid flag (M0 rule 7), a finalized-but-unsubmitted
  invoice is never "overdue" (DEC-M3-QUEUE-001), and legacy externally settled
  archives stay outside ordinary paid/unpaid totals (M3-005);
* the contracted **as-of** receivables aging view is reconstructed here from
  each record's own dated evidence (application effective dates, recorded
  reversals, issuance/submission/retraction/supersession timestamps), because
  ``core.receivables`` deliberately answers what is outstanding *now*: a
  later-dated application, submission or retraction must not rewrite an
  earlier as-of balance (M0_ACCOUNTING_CONTRACT §Report contracts, "As-of
  invoice balance equals finalized total less applied payments and credits,
  adjusted by explicit correction/void actions"). Facts the record genuinely
  cannot date are disclosed rather than assumed;
* reimbursement recovery is ``core.expense_reimbursements.get_purchase_recovery``;
* close blockers and disclosed follow-ups are exactly
  ``core.month_review.window_close_readiness`` — the same classification a
  signoff is refused or confirmed against, so the page a blocker names and
  the signoff it blocks can never disagree;
* scope and coverage echo is ``core.report_ledger.report_shell``.

Boundary: read-only derived views. Nothing here posts, confirms, corrects,
ages or archives anything; money is exact integer cents; cash-basis income
and operational receivables are reported side by side but never merged
(rule 1); personal-only activity is absent by construction.
"""

from __future__ import annotations

import datetime

from django.utils import timezone

from . import receivables as recv
from .expense_reimbursements import get_purchase_recovery
from .models import (
    APPLICATION_REVERSED,
    CLIENT_PAYMENT_PENDING,
    CLIENT_PAYMENT_REVERSED,
    EXPENSE_REVIEW_NEEDS_REVIEW,
    INVOICE_STATUS_DRAFT,
    INVOICE_STATUS_FINALIZED,
    INVOICE_STATUS_SUBMITTED,
    INVOICE_STATUS_VOID,
    LEDGER_CATEGORY_EXPENSE,
    LEDGER_CATEGORY_INCOME,
    LEDGER_ROLE_EQUITY_CONTRIBUTION,
    LEDGER_ROLE_EQUITY_DRAW,
    JOURNAL_DIRECTION_CREDIT,
    JOURNAL_DIRECTION_DEBIT,
    ClientPayment,
    ExpenseCapture,
    ExpenseReview,
    Invoice,
    LegacyInvoice,
    MileageTrip,
    PaymentApplication,
    ReimbursablePurchase,
)

from .receivables import (
    AGING_BUCKETS,
    AGING_CURRENT,
    AGING_LABELS,
    LEGACY_STATUS_LABELS,
    PAYMENT_STATUS_LABELS,
    PAYMENT_STATUS_PAID,
    PAYMENT_STATUS_PARTIAL,
    PAYMENT_STATUS_UNPAID,
)
from .report_ledger import (
    cumulative_coverage,
    profit_and_loss,
    report_shell,
)
from .report_coverage import report_coverage
from .report_scope import select_journal_lines

REPORT_OPERATIONS_VERSION = "m7-003-operational-reads-1"


class ReportOperationsInputError(Exception):
    """The request is not a request built by ``build_report_request``."""


def _window(request: dict) -> tuple[datetime.date, datetime.date]:
    if not isinstance(request, dict) or "economic_window" not in request:
        raise ReportOperationsInputError(
            "operational reports consume a request built by "
            "core.report_scope.build_report_request.")
    window = request["economic_window"]
    return (datetime.date.fromisoformat(window["start"]),
            datetime.date.fromisoformat(window["end"]))


def _signed(line, *, income: bool) -> int:
    """Net cents in the account's own natural direction for one posted line:
    income counts credit-positive, expense counts debit-positive, so a linked
    refund (a credit on an expense account) reduces the total exactly."""
    debit = (line.amount_cents
             if line.direction == JOURNAL_DIRECTION_DEBIT else 0)
    credit = (line.amount_cents
              if line.direction == JOURNAL_DIRECTION_CREDIT else 0)
    return (credit - debit) if income else (debit - credit)


# --- client detail ------------------------------------------------------------


def client_income_detail(request: dict, *, coverage: dict | None = None,
                         using: str = "default") -> dict:
    """Cash-basis income attributed to clients, with the operational billed-
    but-unpaid view kept explicitly separate beside it (rule 1).

    Attribution reads each posted income line's recorded source references:
    a receipt posting names its ``m3_receipt`` payment, and the payment names
    its client. Income with no client-bearing reference (e.g. interest) is
    reported as unattributed rather than guessed onto a client. Reversal and
    replacement chains stay in the selection, so a corrected receipt nets to
    its reviewed whole, never a silent overwrite.
    """
    start, end = _window(request)
    coverage = coverage or report_coverage(request, using=using)
    clients: dict = {}
    unattributed: dict = {}
    for line in (select_journal_lines(request, using=using)
                 .select_related("entry", "account")):
        account = line.account
        if account.category != LEDGER_CATEGORY_INCOME:
            continue
        entry = line.entry
        payment_ids = [int(ref["ref"]) for ref in (entry.source_refs or [])
                       if isinstance(ref, dict) and ref.get("kind") == "m3_receipt"
                       and str(ref.get("ref", "")).isdigit()]
        signed = _signed(line, income=True)
        # Multiple evidence references do not multiply one journal line.
        # Where the references name different clients, attribution is unknown.
        matching = list(ClientPayment.objects.using(using)
                        .filter(pk__in=payment_ids).select_related("client"))
        client_ids = {payment.client_id for payment in matching}
        payment_ids = [payment.pk for payment in matching]
        keys = [matching[0].pk] if len(client_ids) == 1 else [None]
        for payment_id in keys:
            payment = None
            if payment_id is not None:
                payment = (ClientPayment.objects.using(using)
                           .filter(pk=payment_id)
                           .select_related("client").first())
            if payment is None:
                # No client-bearing reference (or the named receipt no longer
                # exists): reported as unattributed, never guessed onto a
                # client.
                bucket = unattributed
                client_name = None
            else:
                bucket = clients
                client_name = payment.client.name
            client_key = payment.client_id if payment is not None else None
            row = bucket.setdefault(client_key, {
                "client": client_name, "income_cents": 0,
                "by_code": {}, "entry_ids": [], "receipt_ids": [],
            })
            row["income_cents"] += signed
            code_row = row["by_code"].setdefault(
                account.code, {"code": account.code, "label": account.label,
                               "net_cents": 0})
            code_row["net_cents"] += signed
            row["entry_ids"].append(entry.pk)
            if payment_id is not None:
                row["receipt_ids"].extend(payment_ids)

    # Keep the client detail and the aging report on the same economic date.
    book = build_receivables_as_of(end, using=using)
    billed_open: dict = {}
    for projection in book["open_submitted"]:
        client = projection["invoice"].client
        row = billed_open.setdefault(client.pk, {
            "client": client.name, "invoice_count": 0, "balance_cents": 0,
            "overdue_cents": 0})
        row["invoice_count"] += 1
        row["balance_cents"] += projection["balance_cents"]
        if projection["is_overdue"]:
            row["overdue_cents"] += projection["balance_cents"]

    ordered = sorted(clients.values(), key=lambda row: (row["client"], row["entry_ids"]))
    for row in ordered:
        row["entry_ids"] = sorted(set(row["entry_ids"]))
        row["receipt_ids"] = sorted(set(row["receipt_ids"]))
    total = sum(row["income_cents"] for row in ordered)
    unattributed_total = sum(row["income_cents"]
                             for row in unattributed.values())
    return {
        "version": REPORT_OPERATIONS_VERSION,
        **report_shell("client_income", request, coverage),
        "clients": ordered,
        "unattributed": list(unattributed.values()),
        "income_total_cents": total + unattributed_total,
        "billed_open": sorted(billed_open.values(), key=lambda row: row["client"]),
        "billed_open_total_cents": sum(row["balance_cents"]
                                       for row in billed_open.values()),
        "receivables_disclosures": book["disclosures"],
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "claims": {
            "cash_basis_income": (
                "Income here is posted cash-basis receipts attributed through "
                "their recorded source links, over the same selection every "
                "ledger report reads (M0_ACCOUNTING_CONTRACT)."),
            "receivables_are_not_revenue": (
                "Billed-but-unpaid amounts are the operational receivables "
                "view: an issued invoice never creates cash-basis revenue "
                "until money is received (rule 1)."),
        },
    }


# --- expense category / vendor detail ----------------------------------------


def expense_category_detail(request: dict, *, coverage: dict | None = None,
                            using: str = "default") -> dict:
    """Expense totals per ledger category account, split by the vendor each
    posted expense names through its recorded ``expense_capture`` source
    reference. Unreviewed captures in the window are disclosed separately —
    they are close blockers with no posted total, never invented amounts."""
    start, end = _window(request)
    coverage = coverage or report_coverage(request, using=using)
    captures = {
        capture.pk: capture
        for capture in ExpenseCapture.objects.using(using)
    }
    categories: dict = {}
    for line in (select_journal_lines(request, using=using)
                 .select_related("entry", "account")):
        account = line.account
        if account.category != LEDGER_CATEGORY_EXPENSE:
            continue
        entry = line.entry
        capture_ids = [int(ref["ref"]) for ref in (entry.source_refs or [])
                       if isinstance(ref, dict)
                       and ref.get("kind") == "expense_capture"
                       and str(ref.get("ref", "")).isdigit()]
        capture = None
        for capture_id in capture_ids:
            capture = captures.get(capture_id)
            if capture is not None:
                break
        vendor = ((capture.vendor or capture.description or
                   f"capture #{capture.pk}") if capture is not None
                  else "No vendor named by the posting")
        signed = _signed(line, income=False)
        category = categories.setdefault(account.code, {
            "code": account.code, "label": account.label,
            "net_cents": 0, "entry_ids": [], "vendors": {},
        })
        category["net_cents"] += signed
        category["entry_ids"].append(entry.pk)
        vendor_row = category["vendors"].setdefault(vendor, {
            "vendor": vendor, "net_cents": 0, "entry_ids": [],
            "capture_ids": []})
        vendor_row["net_cents"] += signed
        vendor_row["entry_ids"].append(entry.pk)
        if capture is not None:
            vendor_row["capture_ids"].append(capture.pk)

    category_rows = []
    for code in sorted(categories):
        row = categories[code]
        vendors = [row["vendors"][key] for key in sorted(row["vendors"])]
        for vendor_row in vendors:
            vendor_row["entry_ids"] = sorted(set(vendor_row["entry_ids"]))
            vendor_row["capture_ids"] = sorted(set(vendor_row["capture_ids"]))
        category_rows.append({
            "code": row["code"], "label": row["label"],
            "net_cents": row["net_cents"],
            "entry_ids": sorted(set(row["entry_ids"])),
            "vendors": vendors,
        })

    pending_captures = list(
        ExpenseCapture.objects.using(using)
        .filter(capture_date__gte=start, capture_date__lte=end,
                review_status=EXPENSE_REVIEW_NEEDS_REVIEW)
        .select_related("funding_account")
        .order_by("capture_date", "id"))
    pending_rows = [{
        "capture_id": capture.pk,
        "capture_date": capture.capture_date.isoformat(),
        "vendor": capture.vendor or capture.description,
        "amount_cents": capture.amount_cents,
        "funding_account": (capture.funding_account.name
                            if capture.funding_account_id else None),
    } for capture in pending_captures]

    reviewed_in_window = (ExpenseReview.objects.using(using)
                          .filter(capture__capture_date__gte=start,
                                  capture__capture_date__lte=end)
                          .select_related("capture"))
    reviewed_capture_ids = {review.capture_id for review in reviewed_in_window}
    return {
        "version": REPORT_OPERATIONS_VERSION,
        **report_shell("expense_category", request, coverage),
        "categories": category_rows,
        "expense_total_cents": sum(row["net_cents"] for row in category_rows),
        "pending_captures": pending_rows,
        "reviewed_capture_count": len(reviewed_capture_ids),
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "claims": {
            "posted_totals": (
                "Category and vendor totals come from the same posted-line "
                "selection every ledger report reads, including correction "
                "chains; a vendor is named only from a recorded capture "
                "reference, never guessed."),
            "pending_captures_are_not_expense": (
                "An unreviewed capture is disclosed as a close blocker with "
                "no posted amount: it enters expense totals only after the "
                "owner's review posts it (rule 6)."),
        },
    }


# --- as-of receivables reconstruction -----------------------------------------
#
# M7-003 independent review (2026-12-04). ``M0_ACCOUNTING_CONTRACT.md``
# §Report contracts defines the aging view as an as-of reading: "As-of invoice
# balance equals finalized total less applied payments and credits, adjusted by
# explicit correction/void actions." ``core.receivables`` answers a different,
# equally contracted question — what is outstanding **now**, from every
# currently-applied application and the invoice's current lifecycle state — and
# it stays exactly as it is for the Receivables page, the client-detail echo
# and the month close follow-ups. This report instead reconstructs the record as
# it stood at the as-of date, from the dated evidence the records actually hold:
#
#   application   ``PaymentApplication.effective_date``, plus the recorded
#                 application/receipt reversal dates, plus the funding
#                 receipt's own ``received_on`` (then ``confirmed_at``, then
#                 ``recorded_at``)
#   issuance      ``Invoice.finalized_at`` — the number/PDF/frozen-snapshot action
#   submission    ``Invoice.submission_date``
#   retraction    ``Invoice.retracted_at`` — the owner-recorded external date
#   supersession  the linked replacement's ``created_at`` — the action that
#                 recorded the supersession
#   void          no action records a void date; ``Invoice.updated_at`` is only
#                 the last save, so it bounds the void from above only
#
# Consequences, each tested in ``core/tests_m7_003.py``:
# * a later-dated fact never reaches back: a June application cannot reduce a
#   May balance, and a submission or retraction recorded after the as-of date
#   cannot make an invoice submitted-or-retracted at that date;
# * an earlier-dated fact is not erased by a later recording: a backfilled
#   application restores the past it names (and the affected month surfaces as
#   Needs Recheck through ``core.month_review``, which stays a current-state
#   read);
# * a reversal only reaches from its own recorded date forward;
# * anything the record genuinely cannot date is disclosed in
#   ``unsupported_history`` with the reason, and is excluded from the as-of
#   totals instead of being assumed in either direction.

STATE_NOT_ISSUED = "not_issued"
STATE_AWAITING = "awaiting_submission"
STATE_SUBMITTED = "submitted"
STATE_HISTORICAL = "historical"
STATE_UNDATED = "undated"

ISSUED_AFTER_AS_OF = "issued_after_as_of"
SUBMITTED_AFTER_AS_OF = "submitted_after_as_of"
UNDATED_VOID = "undated_void"
UNDATED_FINALIZATION = "undated_finalization"
UNDATED_APPLICATION_REVERSAL = "undated_application_reversal"
UNDATED_RECEIPT_REVERSAL = "undated_receipt_reversal"
UNDATED_RECEIPT_DATE = "undated_receipt_date"
FUNDING_RECORDED_LATER = "funding_recorded_after_application"
ARCHIVE_REVIEWED_AFTER_AS_OF = "archive_reviewed_after_as_of"

UNSUPPORTED_HISTORY_LABELS = {
    ISSUED_AFTER_AS_OF: "Issued after the as-of date",
    SUBMITTED_AFTER_AS_OF: "Submitted after the as-of date",
    UNDATED_VOID: "Void with no recorded date",
    UNDATED_FINALIZATION: "Finalized with no recorded finalization date",
    UNDATED_APPLICATION_REVERSAL: "Application reversal with no recorded date",
    UNDATED_RECEIPT_REVERSAL: "Receipt reversal with no recorded date",
    UNDATED_RECEIPT_DATE: "Receipt with no recorded receipt date",
    FUNDING_RECORDED_LATER: "Application funded by money recorded later",
    ARCHIVE_REVIEWED_AFTER_AS_OF: "Legacy archive reviewed after the as-of date",
}


def _civil_date(moment) -> datetime.date | None:
    """The civil date a recorded timestamp names, in the configured zone.

    A naive stored instant is read in the configured zone, never reinterpreted;
    a plain date is already a civil date. ``None`` stays ``None``: a missing
    date is reported as missing, never invented.
    """
    if moment is None:
        return None
    if isinstance(moment, datetime.datetime):
        if timezone.is_naive(moment):
            moment = timezone.make_aware(moment, timezone.get_current_timezone())
        return timezone.localtime(moment).date()
    if isinstance(moment, datetime.date):
        return moment
    return None


def _disclose(rows: list, kind: str, reference: str, *, detail: str,
              invoice_id: int | None = None, legacy_id: int | None = None,
              evidence_date=None) -> None:
    """One disclosed fact the as-of reading cannot use, with its reason."""
    rows.append({
        "kind": kind,
        "kind_label": UNSUPPORTED_HISTORY_LABELS[kind],
        "reference": reference,
        "detail": detail,
        "invoice_id": invoice_id,
        "legacy_id": legacy_id,
        "evidence_date": (evidence_date.isoformat()
                          if evidence_date is not None else None),
    })


def _invoice_reference(invoice: Invoice) -> str:
    return invoice.number or f"invoice #{invoice.pk}"


def _application_facts(*, using: str = "default") -> dict:
    """Every recorded application, grouped by the target it names.

    Both invoice targets and reviewed legacy archives share one application
    table (M3-005 common target), so the same dated reading is applied to both.
    """
    grouped: dict = {}
    for row in (PaymentApplication.objects.using(using)
                .select_related("payment", "invoice", "legacy_invoice")):
        key = (("invoice", row.invoice_id) if row.invoice_id
               else ("legacy", row.legacy_invoice_id))
        grouped.setdefault(key, []).append(row)
    return grouped


def _applied_cents_as_of(rows: list, as_of: datetime.date, disclosures: list,
                         *, reference: str, invoice_id: int | None = None,
                         legacy_id: int | None = None) -> dict:
    """One target's applied cents at one civil date, from recorded dates only.

    An application reduces the as-of balance when all three of its own recorded
    dates say so: its effective date has arrived, it was still applied then (a
    reversal recorded later does not reach back before it was made), and the
    receipt funding it had been received by then (a pending notice is never
    money — DEC-M3-EVIDENCE-001). Applications dated after the as-of date are
    reported apart as ``later_cents``/``later_count``: they are real facts, they
    simply do not belong to this reading.
    """
    applied = 0
    later_cents = 0
    later_count = 0
    for row in rows:
        amount = int(row.amount_cents)
        if row.effective_date is not None and row.effective_date > as_of:
            later_cents += amount
            later_count += 1
            continue

        payment = row.payment
        if payment.status == CLIENT_PAYMENT_PENDING:
            continue  # a notice alone never makes the money received
        if row.status == APPLICATION_REVERSED:
            reversed_on = _civil_date(row.reversed_at)
            if reversed_on is None:
                _disclose(disclosures, UNDATED_APPLICATION_REVERSAL, reference,
                          invoice_id=invoice_id, legacy_id=legacy_id, detail=(
                              f"Application #{row.pk} is recorded as reversed with "
                              f"no reversal date, so whether it still stood on "
                              f"{as_of.isoformat()} cannot be established."))
                continue
            if reversed_on <= as_of:
                continue  # the reversal had already happened by that date
        if payment.status == CLIENT_PAYMENT_REVERSED:
            receipt_reversed_on = _civil_date(payment.reversed_at)
            if receipt_reversed_on is None:
                _disclose(disclosures, UNDATED_RECEIPT_REVERSAL, reference,
                          invoice_id=invoice_id, legacy_id=legacy_id, detail=(
                              f"Receipt #{payment.pk} is recorded as reversed with "
                              f"no reversal date, so whether its money stood on "
                              f"{as_of.isoformat()} cannot be established."))
                continue
            if receipt_reversed_on <= as_of:
                continue  # the funding itself was reversed by that date

        funding_on = payment.received_on
        if funding_on is None:
            # No economic receipt date exists; the only date the record holds is
            # when the fact was written down. That is disclosed, not presented
            # as the money's arrival date.
            funding_on = (_civil_date(payment.confirmed_at)
                          or _civil_date(payment.recorded_at))
            _disclose(disclosures, UNDATED_RECEIPT_DATE, reference,
                      invoice_id=invoice_id, legacy_id=legacy_id,
                      evidence_date=funding_on, detail=(
                          f"Receipt #{payment.pk} has no owner-confirmed receipt "
                          f"date; its application is placed by the time it was "
                          f"recorded "
                          f"({funding_on.isoformat() if funding_on else 'unknown'}) "
                          "and not by an economic arrival date."))
        if funding_on is not None and funding_on > as_of:
            _disclose(disclosures, FUNDING_RECORDED_LATER, reference,
                      invoice_id=invoice_id, legacy_id=legacy_id,
                      evidence_date=funding_on, detail=(
                          f"Application #{row.pk} is effective "
                          f"{row.effective_date.isoformat()} but its funding receipt "
                          f"#{payment.pk} is dated {funding_on.isoformat()}: the "
                          "record cannot place this money on the as-of date."))
            continue
        applied += amount
    return {"applied_cents": applied, "later_cents": later_cents,
            "later_count": later_count}


def _invoice_state_as_of(invoice: Invoice, as_of: datetime.date,
                         disclosures: list) -> dict:
    """One invoice's lifecycle state at one civil date, dated evidence only.

    Returns ``{"state", "kind", "awaiting_reason"}``:

    * ``not_issued`` — the record shows the invoice was created or finalized
      only after the as-of date, so it was not a receivable then;
    * ``awaiting_submission`` — finalized by then, not yet submitted by then,
      which DEC-M3-QUEUE-001 never ages;
    * ``submitted`` — a submitted, not-yet-retracted, not-yet-replaced
      receivable at that date;
    * ``historical`` — retracted, replaced or voided **by** that date;
    * ``undated`` — the record cannot establish which of these held then, which
      is disclosed rather than guessed.
    """
    created_on = _civil_date(invoice.created_at)
    finalized_on = _civil_date(invoice.finalized_at)
    submitted_on = _civil_date(invoice.submission_date)
    retracted_on = _civil_date(invoice.retracted_at)
    last_saved_on = _civil_date(invoice.updated_at)
    superseded_on = (_civil_date(invoice.superseded_by.created_at)
                     if invoice.superseded_by_id is not None else None)
    reference = _invoice_reference(invoice)
    result: dict = {"state": None, "kind": None, "awaiting_reason": None}

    if invoice.status == INVOICE_STATUS_DRAFT:
        # A draft is a building record: never a receivable at any date. A
        # replacement draft that already existed then stays visible as history.
        if invoice.replacement_for_id and (created_on is None
                                           or created_on <= as_of):
            result["state"] = STATE_HISTORICAL
            result["kind"] = "Replacement draft in progress"
        else:
            result["state"] = STATE_NOT_ISSUED
        return result

    if invoice.status == INVOICE_STATUS_VOID:
        if finalized_on is not None and finalized_on > as_of:
            # Not even finalized yet then: a draft, never a receivable.
            result["state"] = STATE_NOT_ISSUED
            return result
        if finalized_on is None:
            if invoice.number is None and not invoice.pdf_versions.exists():
                # No number and no PDF version: this record was never issued at
                # all, so it was not a receivable at any date and nothing needs
                # to be decided about the void.
                result["state"] = STATE_NOT_ISSUED
                return result
            _disclose(disclosures, UNDATED_VOID, reference, invoice_id=invoice.pk,
                      detail=(f"{reference} is void but records neither a "
                              f"finalization date nor a void date, so its status "
                              f"on {as_of.isoformat()} cannot be established."))
            result["state"] = STATE_UNDATED
            return result
        if last_saved_on is not None and last_saved_on <= as_of:
            # The void action wrote this row, so its save bounds the void from
            # above: a last save on or before the as-of date establishes it.
            result["state"] = STATE_HISTORICAL
            result["kind"] = "Void"
            return result
        _disclose(disclosures, UNDATED_VOID, reference, invoice_id=invoice.pk,
                  evidence_date=last_saved_on,
                  detail=(f"{reference} was finalized by {finalized_on.isoformat()} "
                          f"and is void now, but no action records when it was "
                          f"voided; {as_of.isoformat()} cannot be decided either "
                          "way, so it is excluded from this as-of reading."))
        result["state"] = STATE_UNDATED
        return result

    # Supersession and retraction are dated actions: each leaves active A/R
    # only from its own recorded date. Supersession keeps the accepted
    # precedence (M3 historical kinds), and the record of the linking action is
    # the replacement's own creation instant.
    if superseded_on is not None and superseded_on <= as_of:
        result["state"] = STATE_HISTORICAL
        result["kind"] = "Replaced (historical)"
        return result
    if retracted_on is not None and retracted_on <= as_of:
        result["state"] = STATE_HISTORICAL
        result["kind"] = "Retracted (awaiting replacement)"
        return result

    if finalized_on is None:
        _disclose(disclosures, UNDATED_FINALIZATION, reference,
                  invoice_id=invoice.pk,
                  detail=(f"{reference} is {invoice.status} but records no "
                          f"finalization date, so it cannot be placed on "
                          f"{as_of.isoformat()}."))
        result["state"] = STATE_UNDATED
        return result
    if finalized_on > as_of:
        _disclose(disclosures, ISSUED_AFTER_AS_OF, reference,
                  invoice_id=invoice.pk, evidence_date=finalized_on,
                  detail=(f"{reference} was finalized on "
                          f"{finalized_on.isoformat()}, after the as-of date: it "
                          "was not a receivable then and is never aged at it."))
        result["state"] = STATE_NOT_ISSUED
        return result

    if submitted_on is not None and submitted_on <= as_of:
        result["state"] = STATE_SUBMITTED
        return result
    if submitted_on is not None:
        _disclose(disclosures, SUBMITTED_AFTER_AS_OF, reference,
                  invoice_id=invoice.pk, evidence_date=submitted_on,
                  detail=(f"{reference} was submitted on "
                          f"{submitted_on.isoformat()}, after the as-of date: at "
                          f"{as_of.isoformat()} the record only shows it finalized "
                          "and awaiting submission, so it is never aged as overdue."))
        result["state"] = STATE_AWAITING
        result["awaiting_reason"] = (f"submission was recorded "
                                     f"{submitted_on.isoformat()}, after the "
                                     "as-of date")
        return result
    result["state"] = STATE_AWAITING
    return result


def classify_invoice_as_of(invoice: Invoice, as_of: datetime.date) -> dict:
    """One invoice's dated lifecycle classification, on its own.

    ``build_receivables_as_of`` reports the sections an invoice lands in and
    drops the ones it cannot place. A consumer that is holding one invoice —
    the export archive naming why a receivable column is blank — needs the
    classification itself, so the accepted reading is exposed rather than
    re-derived elsewhere. Same rules, same disclosures, read-only.

    Returns ``{"state", "kind", "awaiting_reason", "disclosures"}``.
    """
    disclosures: list = []
    result = dict(_invoice_state_as_of(invoice, as_of, disclosures))
    result["disclosures"] = disclosures
    return result


def _legacy_projection_as_of(legacy: LegacyInvoice, as_of: datetime.date,
                             rows: list, disclosures: list) -> dict:
    """One reviewed legacy archive as the record stood at one civil date.

    The reviewed baseline is the authority and is never rewritten by new
    applications (M3-005); an archive whose review is dated after the as-of
    date was not a reviewed baseline then, so it is reported as a review-queue
    gap at that date and disclosed.
    """
    reference = legacy.number or legacy.original_id or f"legacy archive #{legacy.pk}"
    money = _applied_cents_as_of(rows, as_of, disclosures, reference=reference,
                                 legacy_id=legacy.pk)
    applied = money["applied_cents"]
    reviewed_on = _civil_date(legacy.reviewed_at)
    known_balance = legacy.known_balance_cents
    if reviewed_on is None:
        status, remaining = "needs_review", None
    elif reviewed_on > as_of:
        _disclose(disclosures, ARCHIVE_REVIEWED_AFTER_AS_OF, reference,
                  legacy_id=legacy.pk, evidence_date=reviewed_on,
                  detail=(f"{reference} was reviewed on {reviewed_on.isoformat()}, "
                          f"after the as-of date: its reviewed balance is not a "
                          f"fact of {as_of.isoformat()}, so it stays a "
                          "review-queue gap in this reading."))
        status, remaining = "needs_review", None
    elif known_balance is None:
        status, remaining = "unknown_balance", None
    elif legacy.externally_settled:
        status, remaining = "externally_settled", None
    else:
        remaining = max(int(known_balance) - applied, 0)
        status = "covered" if remaining == 0 else "open"
    due_date = legacy.due_date
    return {
        "legacy": legacy,
        "known_balance_cents": known_balance,
        "applied_cents": applied,
        "remaining_cents": remaining,
        "applications_after_as_of_cents": money["later_cents"],
        "status": status,
        "status_label": LEGACY_STATUS_LABELS[status],
        "evidence_label": legacy.evidence_label,
        "payment_history_unknown": legacy.payment_history_unknown,
        "externally_settled": legacy.externally_settled,
        "needs_reconstruction": status in ("unknown_balance", "externally_settled",
                                           "needs_review"),
        "is_overdue": bool(remaining and due_date and due_date < as_of),
        "due_date": due_date,
    }


def build_receivables_as_of(as_of: datetime.date,
                            *, using: str = "default") -> dict:
    """Every receivables section as the record stood it at one civil date.

    Read-only: creates no receipt, application, journal entry or transition.
    """
    disclosures: list = []
    applications = _application_facts(using=using)

    awaiting: list = []
    open_submitted: list = []
    paid: list = []
    historical: list = []
    for invoice in (Invoice.objects.using(using)
                    .select_related("client", "superseded_by")
                    .order_by("id")):
        state = _invoice_state_as_of(invoice, as_of, disclosures)
        if state["state"] in (STATE_NOT_ISSUED, STATE_UNDATED):
            continue
        money = _applied_cents_as_of(
            applications.get(("invoice", invoice.pk), []), as_of, disclosures,
            reference=_invoice_reference(invoice), invoice_id=invoice.pk)
        total = recv.invoice_total_cents(invoice)
        applied = money["applied_cents"]
        # SQLite-safe cap, exactly as the accepted projection applies it: an
        # application can never drive an as-of balance negative here.
        balance = max(total - applied, 0)

        if state["state"] == STATE_HISTORICAL:
            historical.append({
                "invoice": invoice,
                "kind": state["kind"],
                "total_cents": total,
                "applied_cents": applied,
                "balance_cents": balance,
                "applications_after_as_of_cents": money["later_cents"],
            })
            continue

        if total > 0 and balance == 0:
            payment_status = PAYMENT_STATUS_PAID
        elif applied > 0:
            payment_status = PAYMENT_STATUS_PARTIAL
        else:
            payment_status = PAYMENT_STATUS_UNPAID

        awaiting_submission = state["state"] == STATE_AWAITING
        due_date = invoice.due_date
        days_past_due = 0
        if (not awaiting_submission and balance > 0 and due_date is not None
                and as_of > due_date):
            days_past_due = (as_of - due_date).days
        bucket = recv.aging_bucket(days_past_due) if not awaiting_submission else AGING_CURRENT

        projection = {
            "invoice": invoice,
            "total_cents": total,
            "applied_cents": applied,
            "balance_cents": balance,
            "payment_status": payment_status,
            "payment_status_label": PAYMENT_STATUS_LABELS[payment_status],
            "due_date": due_date,
            "awaiting_submission": awaiting_submission,
            "awaiting_reason": state["awaiting_reason"],
            "due_date_passed": bool(due_date is not None and as_of > due_date),
            "is_overdue": bool(days_past_due > 0),
            "days_past_due": days_past_due,
            "aging_bucket": bucket,
            "aging_label": (AGING_LABELS[bucket] if days_past_due > 0
                            else AGING_LABELS[AGING_CURRENT]),
            "applications_after_as_of_cents": money["later_cents"],
            "applications_after_as_of_count": money["later_count"],
        }
        if awaiting_submission:
            awaiting.append(projection)
        elif payment_status == PAYMENT_STATUS_PAID:
            paid.append(projection)
        else:
            open_submitted.append(projection)

    aging_groups = {bucket: [] for bucket in AGING_BUCKETS}
    for projection in open_submitted:
        aging_groups[projection["aging_bucket"]].append(projection)

    def by_client_and_number(projection):
        invoice = projection["invoice"]
        return (invoice.client.name, invoice.number or "")

    for bucket in aging_groups:
        aging_groups[bucket].sort(key=by_client_and_number)
    awaiting.sort(key=by_client_and_number)
    paid.sort(key=by_client_and_number)
    historical.sort(key=by_client_and_number)

    legacy_rows = [
        _legacy_projection_as_of(
            legacy, as_of, applications.get(("legacy", legacy.pk), []),
            disclosures)
        for legacy in LegacyInvoice.objects.using(using).select_related("client")
        .order_by("-issue_date", "-created_at")
    ]
    legacy_open = [row for row in legacy_rows if row["status"] == "open"]
    legacy_covered = [row for row in legacy_rows if row["status"] == "covered"]
    legacy_reconstruction = [row for row in legacy_rows if row["needs_reconstruction"]]

    overdue = [row for row in open_submitted if row["is_overdue"]]
    disclosures.sort(key=lambda row: (row["kind"], row["reference"]))
    return {
        "as_of": as_of,
        "awaiting_submission": awaiting,
        "open_submitted": open_submitted,
        "aging_groups": aging_groups,
        "paid": paid,
        "historical": historical,
        "legacy": legacy_rows,
        "legacy_open": legacy_open,
        "legacy_covered": legacy_covered,
        "legacy_reconstruction": legacy_reconstruction,
        "disclosures": disclosures,
        "attention": {
            "awaiting_count": len(awaiting),
            "overdue_count": len(overdue),
            "open_count": len(open_submitted),
            "outstanding_cents": sum(row["balance_cents"]
                                     for row in open_submitted),
            "unbilled_count": recv.unbilled_work_count(),
            "legacy_open_count": len(legacy_open),
            "legacy_outstanding_cents": sum(row["remaining_cents"] or 0
                                            for row in legacy_open),
            "legacy_reconstruction_count": len(legacy_reconstruction),
        },
    }


# --- receivables aging --------------------------------------------------------


def receivables_aging(request: dict, *, coverage: dict | None = None,
                      using: str = "default") -> dict:
    """The operational receivables aging view as of the window's end date.

    Partial payments, credit-funded applications, later payments, reversals,
    voids, retractions, replacement chains, awaiting-submission invoices and
    legacy archives all arrive through the dated reading above, in the accepted
    ``core.receivables`` sections and vocabulary: payment status is derived from
    applied payments (rule 7), a finalized-but-unsubmitted invoice is never
    overdue (DEC-M3-QUEUE-001), and legacy externally settled or unknown-balance
    archives are reported in their own section, never inside ordinary
    paid/unpaid totals (M3-005).
    """
    start, end = _window(request)
    coverage = coverage or report_coverage(request, using=using)
    as_of = end
    book = build_receivables_as_of(as_of, using=using)

    def row_of(projection):
        invoice = projection["invoice"]
        return {
            "invoice_id": invoice.pk,
            "number": invoice.number,
            "client": invoice.client.name,
            "issue_date": (invoice.issue_date.isoformat()
                           if invoice.issue_date else None),
            "due_date": (projection["due_date"].isoformat()
                         if projection["due_date"] else None),
            "total_cents": projection["total_cents"],
            "applied_cents": projection["applied_cents"],
            "balance_cents": projection["balance_cents"],
            "payment_status": projection["payment_status"],
            "payment_status_label": projection["payment_status_label"],
            "days_past_due": projection["days_past_due"],
            "aging_bucket": projection["aging_bucket"],
            "aging_label": projection["aging_label"],
            "applications_after_as_of_cents": projection["applications_after_as_of_cents"],
            "applications_after_as_of_count": projection["applications_after_as_of_count"],
            "awaiting_reason": projection["awaiting_reason"],
        }

    buckets = [{
        "bucket": bucket,
        "label": AGING_LABELS[bucket],
        "count": len(book["aging_groups"][bucket]),
        "balance_cents": sum(p["balance_cents"]
                             for p in book["aging_groups"][bucket]),
        "invoices": [row_of(p) for p in book["aging_groups"][bucket]],
    } for bucket in AGING_BUCKETS]

    return {
        "version": REPORT_OPERATIONS_VERSION,
        **report_shell("receivables_aging", request, coverage),
        "as_of": as_of.isoformat(),
        "buckets": buckets,
        "outstanding_cents": book["attention"]["outstanding_cents"],
        "open_count": book["attention"]["open_count"],
        "overdue_count": book["attention"]["overdue_count"],
        "awaiting_submission": [row_of(p) for p in book["awaiting_submission"]],
        "awaiting_count": book["attention"]["awaiting_count"],
        "unbilled_count": book["attention"]["unbilled_count"],
        "paid_count": len(book["paid"]),
        "historical": [{
            "invoice_id": row["invoice"].pk,
            "number": row["invoice"].number,
            "client": row["invoice"].client.name,
            "kind": row["kind"],
            "total_cents": row["total_cents"],
            "applied_cents": row["applied_cents"],
            "applications_after_as_of_cents": row["applications_after_as_of_cents"],
        } for row in book["historical"]],
        "legacy": [{
            "legacy_id": row["legacy"].pk,
            "original_id": row["legacy"].original_id,
            "client": row["legacy"].client.name,
            "status": row["status"],
            "status_label": row["status_label"],
            "known_balance_cents": row["known_balance_cents"],
            "applied_cents": row["applied_cents"],
            "remaining_cents": row["remaining_cents"],
            "applications_after_as_of_cents": row["applications_after_as_of_cents"],
            "externally_settled": row["externally_settled"],
            "needs_reconstruction": row["needs_reconstruction"],
        } for row in book["legacy"]],
        "legacy_outstanding_cents": book["attention"]["legacy_outstanding_cents"],
        "unsupported_history": book["disclosures"],
        "claims": {
            "derived_status": (
                "Payment status and aging at the shown as-of date are derived "
                "from the applications whose recorded effective dates had "
                "arrived by that date, funded by receipts whose recorded "
                "receipt dates had arrived by then, judged against each "
                "invoice's due date; there is no paid flag and no manual flip "
                "(rule 7). A pending notice counts as zero, and a reversal "
                "counts only from its own recorded date forward."),
            "dated_lifecycle": (
                "An invoice joins the aging buckets only from its recorded "
                "submission date and leaves them on its recorded retraction, "
                "replacement or void date. A submission, retraction or void "
                "recorded after the as-of date never rewrites the earlier "
                "reading, and an invoice finalized after it was not a "
                "receivable then."),
            "later_facts_apart": (
                "Applications dated after the as-of date are reported apart on "
                "each invoice as applied-later amounts, never folded into this "
                "balance; a later payment cannot reduce an earlier balance. A "
                "backfilled earlier-dated application does restore the past it "
                "names, and the affected month surfaces as Needs Recheck "
                "(M0_ACCOUNTING_CONTRACT §Corrections and closed periods)."),
            "unsupported_history": (
                "Facts the record genuinely cannot date — a void with no "
                "recorded date, a receipt with no receipt date, an undated "
                "reversal, an archive reviewed after the as-of date — are "
                "listed in unsupported_history with their reason and excluded "
                "from the as-of totals instead of being assumed in either "
                "direction. No date is invented."),
            "aging_scope": (
                "Only submitted invoices with a positive balance age; "
                "awaiting-submission, void, replaced and legacy archives "
                "stay in their own sections (DEC-M3-QUEUE-001, M3-005)."),
            "current_view_separate": (
                "The Receivables page and month close follow-ups keep the accepted "
                "current-state projection (core.receivables): what is "
                "outstanding now, including the current unbilled-work count. "
                "This page is the contracted as-of view, so the two readings "
                "can legitimately differ for a window that closed before the "
                "record was written."),
            "not_revenue": (
                "This is the operational receivables view; none of these "
                "amounts is cash-basis revenue (rule 1)."),
        },
    }


# --- reimbursements -------------------------------------------------------------


def reimbursements_summary(request: dict, *, coverage: dict | None = None,
                           using: str = "default") -> dict:
    """Client-reimbursable purchases and mileage trips in the window: billed
    or unbilled, each purchase's derived recovery state, and the receipt
    checklist. Recovery is the accepted read-only derivation, never a status
    this view invents."""
    start, end = _window(request)
    coverage = coverage or report_coverage(request, using=using)

    purchases = []
    unbilled_purchase_cents = 0
    unbilled_purchase_count = 0
    for purchase in (ReimbursablePurchase.objects.using(using)
                     .filter(purchase_date__gte=start, purchase_date__lte=end)
                     .select_related("client")
                     .prefetch_related("allocations__invoice")
                     .order_by("purchase_date", "id")):
        recovery = get_purchase_recovery(purchase)
        active_allocations = [
            allocation for allocation in purchase.allocations.all()
            if allocation.is_active]
        billed = bool(active_allocations) or purchase.legacy_invoices.exists()
        if not billed:
            unbilled_purchase_count += 1
            unbilled_purchase_cents += purchase.amount_cents
        purchases.append({
            "purchase_id": purchase.pk,
            "purchase_date": purchase.purchase_date.isoformat(),
            "vendor": purchase.vendor,
            "client": purchase.client.name,
            "amount_cents": purchase.amount_cents,
            "billed": billed,
            "invoices": [allocation.invoice.number
                         for allocation in active_allocations
                         if allocation.invoice_id],
            "recovery_state": recovery["state"],
            "recovery_label": recovery["label"],
            "recovery_reason": recovery["reason"],
            "recovered_cents": recovery["recovered_cents"],
            "has_receipt": purchase.current_receipt is not None,
        })

    trips = []
    unbilled_trip_count = 0
    for trip in (MileageTrip.objects.using(using)
                 .filter(trip_date__gte=start, trip_date__lte=end)
                 .select_related("client")
                 .prefetch_related("allocations")
                 .order_by("trip_date", "id")):
        billed = trip.allocations.exists() or trip.legacy_invoices.exists()
        if not billed:
            unbilled_trip_count += 1
        trips.append({
            "trip_id": trip.pk,
            "trip_date": trip.trip_date.isoformat(),
            "client": trip.client.name,
            "entered_miles": str(trip.entered_miles),
            "billed": billed,
        })

    missing_receipts = [row for row in purchases if not row["has_receipt"]]
    return {
        "version": REPORT_OPERATIONS_VERSION,
        **report_shell("reimbursements", request, coverage),
        "purchases": purchases,
        "trips": trips,
        "unbilled_purchase_count": unbilled_purchase_count,
        "unbilled_purchase_cents": unbilled_purchase_cents,
        "unbilled_trip_count": unbilled_trip_count,
        "missing_receipt_checklist": [
            {"purchase_id": row["purchase_id"], "vendor": row["vendor"],
             "purchase_date": row["purchase_date"]}
            for row in missing_receipts],
        "claims": {
            "recovery_is_derived": (
                "Recovery states come from the accepted read-only derivation "
                "over active allocations, the issued PDF snapshot and reviewed "
                "receipt components; this view marks or posts nothing."),
            "billing_is_operational": (
                "Billed here means an active allocation (or a reviewed legacy "
                "reference) exists; reimbursement income posts only when the "
                "receipt is received and reviewed (cash basis)."),
        },
    }


# --- reconciliation status and close exceptions -------------------------------


def _months_covering(start: datetime.date, end: datetime.date) -> list:
    months: list = []
    cursor = start.replace(day=1)
    while cursor <= end:
        months.append(cursor)
        cursor = (datetime.date(cursor.year + 1, 1, 1) if cursor.month == 12
                  else datetime.date(cursor.year, cursor.month + 1, 1))
    return months


def reconciliation_and_close(request: dict, *,
                             coverage: dict | None = None,
                             using: str = "default") -> dict:
    """Reconciliation status and the close-exception view over one window:
    exactly the readiness classification a month signoff is refused or
    confirmed against (blockers vs disclosed follow-ups), plus each month's
    derived review state so the owner sees what is signed off, current, or
    Needs Recheck before deciding."""
    start, end = _window(request)
    coverage = coverage or report_coverage(request, using=using)
    from .month_review import month_review_status, window_close_readiness
    readiness = window_close_readiness(request, using=using)
    months = []
    for month_first in _months_covering(start, end):
        review = month_review_status(month_first, using=using)
        months.append({
            "month_start": month_first.isoformat(),
            "status": review["status"],
            "status_label": review["status_label"],
            "latest_signoff": review["latest_signoff"],
            "signoff_count": len(review["signoffs"]),
            "needs_recheck_reasons": review["needs_recheck_reasons"],
        })
    return {
        "version": REPORT_OPERATIONS_VERSION,
        **report_shell("close_exceptions", request, coverage),
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "ready": readiness["ready"],
        "blockers": readiness["blockers"],
        "followups": readiness["followups"],
        "readiness_claims": readiness["claims"],
        "months": months,
        "claims": {
            "same_classification_as_signoff": (
                "The blockers and follow-ups here are exactly the "
                "classification the Mark month reviewed command revalidates; "
                "the page and the signoff can never disagree."),
            "review_states_are_derived": (
                "A month's Reviewed / Needs Recheck state is derived from "
                "its immutable signoffs plus the durable correction, flip, "
                "activity and backfill facts — never stored on the decision."),
        },
    }


# --- preparer packet ------------------------------------------------------------


def preparer_packet(request: dict, *, using: str = "default") -> dict:
    """One inspectable packet assembled from the accepted reads: the cash-basis
    result, owner flows, reconciliation status, category detail and every
    unresolved item — each section carrying its own coverage label, with the
    Partial label preserved exactly as the reader judged it (M7-001 rule).

    The packet assembles existing derived views; it computes no second total
    anywhere.
    """
    start, end = _window(request)
    coverage = report_coverage(request, using=using)
    pnl = profit_and_loss(request, coverage=coverage, using=using)
    categories = expense_category_detail(request, coverage=coverage,
                                         using=using)
    close = reconciliation_and_close(request, coverage=coverage, using=using)
    cumulative = cumulative_coverage(request, using=using)

    owner_flows = []
    for row in pnl["excluded"]:
        if row["role"] in (LEDGER_ROLE_EQUITY_CONTRIBUTION,
                           LEDGER_ROLE_EQUITY_DRAW):
            owner_flows.append({
                "code": row["code"], "label": row["label"],
                "role": row["role"], "reason": row["reason"],
                "period_debit_cents": row["period_debit_cents"],
                "period_credit_cents": row["period_credit_cents"],
            })

    unresolved = [
        {"source": "close_readiness", **row} for row in close["blockers"]
    ] + [
        {"source": "followup", **row} for row in close["followups"]
    ]

    return {
        "version": REPORT_OPERATIONS_VERSION,
        **report_shell("preparer_packet", request, coverage),
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "generated_at": request["generation_time"],
        "result": {
            "income_total_cents": pnl["income_total_cents"],
            "expense_total_cents": pnl["expense_total_cents"],
            "net_income_cents": pnl["net_income_cents"],
            "coverage_status": pnl["coverage"]["status"],
            "coverage_label": pnl["coverage"]["status_label"],
        },
        "income": pnl["income"],
        "expense": pnl["expense"],
        "owner_flows": owner_flows,
        "reconciliation": close["months"],
        "ready": close["ready"],
        "blocking_count": len(close["blockers"]),
        "followup_count": len(close["followups"]),
        "category_detail": [
            {"code": row["code"], "label": row["label"],
             "net_cents": row["net_cents"],
             "vendors": [vendor["vendor"] for vendor in row["vendors"]]}
            for row in categories["categories"]],
        "unresolved": unresolved,
        "cumulative_coverage": cumulative,
        "claims": {
            "assembled_not_recomputed": (
                "Every number in this packet is the same derived view the "
                "standalone report page shows over the same request; the "
                "packet adds no total of its own."),
            "partial_labels_preserved": (
                "Each section keeps the coverage label the reader judged for "
                "its own scope; a Partial window is never presented as "
                "Complete here."),
            "not_tax_certification": (
                "This is a management preparer packet, not a legal or tax "
                "certification (M0_REPORTS)."),
        },
    }


# --- month list for the signoff page index --------------------------------------


def reviewed_months_index(request: dict, *, using: str = "default") -> dict:
    """Every calendar month the journal's posted activity spans, with its
    derived review state — the index the owner uses to pick a month to
    review. Reads only."""
    from .month_review import month_review_status
    start, end = _window(request)
    months = []
    for month_first in _months_covering(start, end):
        review = month_review_status(month_first, using=using)
        months.append({
            "month_start": month_first.isoformat(),
            "status": review["status"],
            "status_label": review["status_label"],
            "latest_signoff": review["latest_signoff"],
            "signoff_count": len(review["signoffs"]),
            "needs_recheck_reason_count": len(review["needs_recheck_reasons"]),
        })
    return {
        "version": REPORT_OPERATIONS_VERSION,
        "months": months,
        "window": {"start": start.isoformat(), "end": end.isoformat()},
    }
