"""M4-005 UI slice: authenticated, GET-only readable journal and review queue.

Controlling documents: M4_005_TICKET.md (authenticated readable journal with
economic date, recorded time, actor/reason, exact debit/credit lines, source
and correction links; a control-total/trial-balance diagnostic; unposted
events and Partial coverage remain visible), M0_CUTOVER_CONTRACT.md,
M0_ACCOUNTING_CONTRACT.md, V1_PORTABILITY.md.

Boundary (OPEN M4-UI-001): read-only journal only, no manual journal editor
and no posting path on these pages. Both views are @require_GET and call only
read helpers (core.ledger_cutover.inspect_journal / trial_balance /
balance_only_identity / current_opening_anchors and
core.ledger_mapping.preview_unposted_history); opening a page never posts,
confirms, corrects or allocates anything (automatic allocation stays blocked,
M4-PAY-001). Source links resolve only for recognized source-reference kinds
that name an existing record; every other reference renders as plain text, so
no link or accounting fact is ever invented. Appended evidence is read from the
authoritative posting-record EvidenceLink rows and shown separately from the
references the entry carried when it was posted; neither the entry nor its
original references are ever edited here.
"""
from datetime import date

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.http import require_GET

from . import ledger_cutover as cv
from . import ledger_mapping as lm
from .models import (
    ClientPayment,
    ExpenseCapture,
    ExpenseReceiptFile,
    FinancialAccount,
    JOURNAL_DIRECTION_CREDIT,
    JOURNAL_DIRECTION_DEBIT,
    JOURNAL_ENTRY_BRIDGE,
    JOURNAL_ENTRY_CORRECTION,
    JOURNAL_ENTRY_OPENING,
    JOURNAL_ENTRY_REVERSAL,
    JournalEntry,
    PaymentApplication,
    PostingRecord,
    ReceiptDocument,
    Refund,
    ReimbursablePurchase,
)

ENTRY_TYPE_LABELS = {
    "normal": "Posting",
    "correction": "Correction",
    "reversal": "Reversal",
    "opening": "Opening position",
    "bridge": "Opening bridge",
}

# Plain-language label of the balance-only chain an entry belongs to. A
# correction or reversal of an opening/bridge keeps the checkpoint identity of
# its root, so the journal never presents it as an ordinary posting.
BALANCE_ONLY_ROOT_LABELS = {
    JOURNAL_ENTRY_OPENING: "opening position",
    JOURNAL_ENTRY_BRIDGE: "opening bridge",
}


def _type_label(entry_type, balance_only_root_type=None):
    """Type label for display, keeping balance-only chain identity."""
    if entry_type in (JOURNAL_ENTRY_OPENING, JOURNAL_ENTRY_BRIDGE):
        return ENTRY_TYPE_LABELS[entry_type]
    if balance_only_root_type:
        root_label = BALANCE_ONLY_ROOT_LABELS.get(balance_only_root_type, "balance-only checkpoint")
        if entry_type == JOURNAL_ENTRY_CORRECTION:
            return f"Corrected {root_label}"
        if entry_type == JOURNAL_ENTRY_REVERSAL:
            return f"Reversal of the {root_label}"
        return f"{ENTRY_TYPE_LABELS.get(entry_type, entry_type)} of the {root_label}"
    return ENTRY_TYPE_LABELS.get(entry_type, entry_type)


def _parse_date_param(request, name):
    """Parse an optional YYYY-MM-DD GET filter. An invalid value is reported
    and ignored; nothing is written either way."""
    raw = (request.GET.get(name) or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        messages.error(request, f"“{raw}” is not a YYYY-MM-DD date; the {name} filter was ignored.")
        return None


def _resolve_source_ref(ref):
    """Resolve one typed source reference to a safe in-app link, if recognized.

    Only the kinds that name an existing in-app record (m3_receipt,
    m3_application, m3_refund, bridge_of, expense_capture,
    expense_receipt_file, reimbursable_purchase, purchase_receipt) get a URL,
    and only when the record
    still exists. Every other kind — and a recognized kind whose record no
    longer resolves — renders as plain reference text. The view never guesses
    a destination or turns a reference into an accounting fact.
    """
    kind = str(ref.get("kind") or "source")
    value = str(ref.get("ref", ""))
    url = None
    label = f"{kind} reference: {value}"
    try:
        if kind == "m3_receipt":
            payment = ClientPayment.objects.filter(pk=int(value)).first()
            if payment is not None:
                url = reverse("payment_detail", args=[payment.pk])
                label = f"Client payment #{payment.pk} ({payment.request_id})"
        elif kind == "m3_application":
            application = (
                PaymentApplication.objects.filter(pk=int(value)).select_related("payment").first()
            )
            if application is not None:
                url = reverse("payment_detail", args=[application.payment_id])
                label = (
                    f"Payment application #{application.pk} "
                    f"(payment #{application.payment_id})"
                )
        elif kind == "m3_refund":
            refund = Refund.objects.filter(pk=int(value)).first()
            if refund is not None:
                url = reverse("refund_detail", args=[refund.pk])
                label = f"Refund #{refund.pk}"
        elif kind == "bridge_of":
            base = (
                PostingRecord.objects.filter(event_key=value)
                .order_by("-revision")
                .first()
            )
            if base is not None and base.entry_id is not None:
                url = reverse("journal_entry", args=[base.entry_id])
                label = f"Bridge of journal entry #{base.entry_id}"
        elif kind == "expense_capture":
            capture = ExpenseCapture.objects.filter(pk=int(value)).first()
            if capture is not None:
                url = reverse("expense_capture_detail", args=[capture.pk])
                detail = capture.vendor or capture.description or capture.capture_date
                label = f"Expense capture #{capture.pk} ({detail})"
        elif kind == "expense_receipt_file":
            receipt = (
                ExpenseReceiptFile.objects.filter(pk=int(value))
                .select_related("capture")
                .first()
            )
            if receipt is not None:
                url = reverse("expense_receipt_download", args=[receipt.pk])
                label = f"Expense receipt #{receipt.pk} ({receipt.filename})"
        elif kind == "reimbursable_purchase":
            purchase = (
                ReimbursablePurchase.objects.filter(pk=int(value))
                .select_related("client")
                .first()
            )
            if purchase is not None:
                url = reverse("purchase_detail", args=[purchase.pk])
                label = (
                    f"Client purchase #{purchase.pk} "
                    f"({purchase.client.name} {purchase.purchase_date})"
                )
        elif kind == "purchase_receipt":
            receipt = (
                ReceiptDocument.objects.filter(pk=int(value))
                .select_related("purchase")
                .first()
            )
            if receipt is not None:
                url = reverse("receipt_download", args=[receipt.pk])
                label = f"Purchase receipt #{receipt.pk} ({receipt.filename})"
    except (ValueError, TypeError):
        url = None
    return {"kind": kind, "ref": value, "label": label, "url": url}


def _evidence_view(entry, posting_record):
    """Sources for display: what the entry carried when it was posted, then what
    was appended later to the authoritative posting lineage.

    ``entry.source_refs`` are shown first and are never edited, reordered or
    replaced by this view. Evidence added afterwards lives on the posting
    record's ``EvidenceLink`` rows, which are authoritative (``evidence_refs`` is
    only the cached JSON view, used when no link rows exist yet). References are
    deduplicated safely by (kind, ref) so an append that repeats an original
    source is not shown twice, and only a recognized kind naming an existing
    record gets a URL: an appended reference never invents a link or an
    accounting fact, and it never changes the original entry.
    """
    original, appended = [], []
    seen = set()
    for ref in entry.source_refs or []:
        if not isinstance(ref, dict):
            continue
        resolved = _resolve_source_ref(ref)
        seen.add((resolved["kind"], resolved["ref"]))
        resolved["origin"] = "recorded when this entry was posted"
        original.append(resolved)
    if posting_record is not None:
        links = list(posting_record.evidence_links.all())
        if links:
            refs = [
                {**(link.data if isinstance(link.data, dict) else {}), "kind": link.kind, "ref": link.ref}
                for link in links
            ]
        else:
            refs = list(posting_record.evidence_refs or [])
        for ref in refs:
            if not isinstance(ref, dict) or not ref.get("kind") or not ref.get("ref"):
                continue
            resolved = _resolve_source_ref(ref)
            key = (resolved["kind"], resolved["ref"])
            if key in seen:
                continue  # the same reference is already shown as an original source
            seen.add(key)
            resolved["origin"] = "appended to the posting lineage after posting"
            appended.append(resolved)
    return original, appended


@login_required
@require_GET
def journal_list(request):
    """Readable journal (M4-005): posted entries oldest-first with exact
    amounts, plus the trial-balance diagnostic and the Needs Review queue.

    GET-only (R5 discipline): opening this page creates no receipt, posting,
    journal entry or state transition. Filters are read-only view options.
    """
    account = None
    account_param = (request.GET.get("account") or "").strip()
    if account_param:
        account = FinancialAccount.objects.filter(pk=account_param).first() if account_param.isdigit() else None
        if account is None:
            messages.error(request, "Unknown account filter; showing all accounts.")
    date_from = _parse_date_param(request, "date_from")
    date_to = _parse_date_param(request, "date_to")

    rows = []
    for row in cv.inspect_journal(account=account, date_from=date_from, date_to=date_to):
        row["type_label"] = _type_label(row["entry_type"], row.get("balance_only_root_type"))
        row["debit_total"] = sum(
            line["amount_cents"] for line in row["lines"] if line["direction"] == JOURNAL_DIRECTION_DEBIT
        )
        row["credit_total"] = sum(
            line["amount_cents"] for line in row["lines"] if line["direction"] == JOURNAL_DIRECTION_CREDIT
        )
        row["badges"] = []
        if row["balance_only"]:
            row["badges"].append("balance-only")
        if row["replaced_by_ids"]:
            row["badges"].append("superseded by a linked correction")
        if row["reversed_by_ids"]:
            row["badges"].append("reversed")
        rows.append(row)

    diagnostic = cv.trial_balance()

    # Posted-vs-pending distinction from the existing preview helper only;
    # preview_unposted_history posts nothing and guesses nothing.
    preview = lm.preview_unposted_history()
    pending = [row for row in preview if not row["already_posted"]]
    posted_receipts = [row for row in preview if row["already_posted"]]

    # Honest coverage status: the current opening anchors only cover from their
    # date forward; completeness is an M6 reconciliation question, never
    # asserted here. The anchor is the current revision of each account's
    # opening event lineage (core.ledger_cutover.current_opening_anchors), so a
    # reviewed reanchor — which posts a linked correction replacement — keeps
    # the verified anchor visible instead of making it disappear.
    current_anchors = cv.current_opening_anchors()

    return render(request, "core/journal_list.html", {
        "rows": rows,
        "diagnostic": diagnostic,
        "pending": pending,
        "posted_receipts": posted_receipts,
        "current_anchors": current_anchors,
        "filter_accounts": FinancialAccount.objects.filter(
            ledger_account__isnull=False
        ).order_by("name"),
        "selected_account_pk": account.pk if account else "",
        "date_from": date_from.isoformat() if date_from else (request.GET.get("date_from") or ""),
        "date_to": date_to.isoformat() if date_to else (request.GET.get("date_to") or ""),
    })


@login_required
@require_GET
def journal_entry(request, pk):
    """One posted journal entry, read-only: exact debit/credit lines with
    account labels, resolved source links and full reversal/replacement
    lineage. GET posts and changes nothing."""
    entry = get_object_or_404(JournalEntry, pk=pk)
    lines = list(entry.lines.select_related("account"))
    debit_total = sum(l.amount_cents for l in lines if l.direction == JOURNAL_DIRECTION_DEBIT)
    credit_total = sum(l.amount_cents for l in lines if l.direction == JOURNAL_DIRECTION_CREDIT)
    posting_record = PostingRecord.objects.filter(entry=entry).first()
    # Original entry sources first, then evidence appended to the posting
    # lineage; the entry itself is only read, never edited.
    source_links, appended_links = _evidence_view(entry, posting_record)
    # Balance-only identity follows the stored correction chain back to its
    # opening/bridge root, so a corrected opening/bridge and its reversal keep
    # the same label and exclusion as the checkpoint they belong to.
    balance_only_chain = cv.balance_only_identity(entry)
    lineage = []
    if entry.reverses_id:
        lineage.append(("reverses", entry.reverses))
    if entry.replaces_id:
        lineage.append(("replaces", entry.replaces))
    for related in entry.reversed_by.all():
        lineage.append(("reversed by", related))
    for related in entry.replaced_by.all():
        lineage.append(("replaced by", related))
    return render(request, "core/journal_entry_detail.html", {
        "entry": entry,
        "lines": lines,
        "debit_total": debit_total,
        "credit_total": credit_total,
        "balanced": debit_total == credit_total,
        "balance_only": balance_only_chain is not None,
        "balance_only_chain": balance_only_chain,
        "type_label": _type_label(
            entry.entry_type,
            balance_only_chain["root_type"] if balance_only_chain else None,
        ),
        "source_links": source_links,
        "appended_links": appended_links,
        "posting_record": posting_record,
        "lineage": lineage,
    })
