"""M4-005 C3: the guided historical-backfill UI (auth-gated, preview then confirm).

Controlling documents: ``M4_EXECUTION_PLAN.md`` C3 (select confirmed source events
and the verified account checkpoint, show duplicate/already-posted matches and
missing facts, preview the original economic dates and every opening bridge, then
confirm atomically), ``M4_005_TICKET.md`` (guided backfill with no unrestricted
line editor), ``M0_CUTOVER_CONTRACT.md`` (Registers, checkpoints, backfill window,
Coverage stays Partial), ``M0_POSTING_RULES.md`` invariants 1-3, and
``M0_TECHNICAL_PLAN.md`` (exact integer cents).

This module adds no posting logic of its own. It is the guided front end for the
accepted C3 seam (``core.historical_batch``): ``historical_batch_candidates`` for
the honest queue read, ``preview_historical_batch`` for the read-only exact
preview, and ``confirm_historical_batch`` as the single write path. The stage
boundary mirrors the accepted C1b receipt-review and M4-005 cutover pages:

* The queue and the selection page (GET) read only. They list each pre-anchor
  source with its real state — awaiting backfill, needs a component split,
  already posted, already reviewed — and never post, review or link anything.
* The selection page's POST produces the signed preview. It still writes
  nothing: it recomputes the plan from live rows and shows the exact journal
  effect, the linked balance-only bridge at the anchor date, and the facts that
  block the batch.
* The confirm POST is the only path that reaches the ledger. It carries the
  preview signature and re-parses the same typed amounts, so what is posted is
  what was shown.

Nothing here lets a browser name an event key, a revision, a journal line, an
anchor date or an anchor balance: the form supplies a *selection* of server-listed
sources and each selected source's four explicit component amounts, and the
domain derives the rest from the source receipts and the account's current
verified checkpoint. A batch that is unresolved or blocked is refused before any
write, and a stale preview is refused rather than silently re-based.

The same shape governs the reviewed correction of a backfilled source (independent
review F3): ``historical_batch_backfill_history`` shows what each confirmed batch
source originally reviewed, what currently stands after any accepted correction, and
the durable correction chain; the correction form supplies only the owner-stated
corrected source facts (exact amount, exact component split, the bank evidence line,
the reason); ``preview_historical_batch_correction`` derives the corrected journal
lines, the revision being corrected and the linked bridge correction read-only; and
``confirm_historical_batch_correction`` is the only path that writes them. The
original receipt and its accepted review row are never rewritten by this page.
"""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from . import historical_batch as hb
from . import historical_batch_forms as hb_forms
from .models import (
    FinancialAccount,
    HistoricalBackfillBatch,
    HistoricalBatchCorrection,
    LedgerAccount,
)
from .historical_batch_forms import _COMPONENTS as COMPONENTS, CENTS_FIELDS
from .receipt_review_forms import money_text

PREVIEW_SIGNER_SALT = "core.historical_batch_views.historical_backfill_preview"
CORRECTION_PREVIEW_SIGNER_SALT = "core.historical_batch_views.historical_backfill_correction_preview"

_COMPONENT_LABEL = {cents_field: label for _, cents_field, label, _ in COMPONENTS}
_COMPONENT_NAME = {cents_field: name for name, cents_field, _, _ in COMPONENTS}

# Plain-owner-language account of each fact the domain reports. The domain's own
# wording is always shown too, so nothing is hidden behind a label.
_PLAIN_FACTS = [
    ("NO_CHECKPOINT", "This account has no verified opening checkpoint yet, so there "
                      "is no anchor a backfill batch could be checked against. Record "
                      "its reviewed opening position first."),
    ("PERSONAL_ACCOUNT", "This is a personal register. A backfill batch never creates "
                         "a business asset or liability for it; personal history stays "
                         "in the personal register."),
    ("LINK_PENDING", "This account is not linked to the ledger chart yet. The guided "
                     "opening command creates that link."),
    ("NO_SOURCES", "No source receipt was selected for this batch."),
    ("DUPLICATE_SELECTION", "The same source receipt was selected more than once."),
    ("UNKNOWN_SOURCE", "That source receipt does not exist."),
    ("NOT_RECEIVED", "That source receipt is not a confirmed received receipt."),
    ("DESTINATION_MISMATCH", "That receipt was received into a different account, so "
                             "it is not part of this account's history."),
    ("NO_RECEIVED_DATE", "That receipt has no confirmed received date, so its place in "
                         "history cannot be checked."),
    ("MISSING_COMPONENTS", "A receipt needs its four component amounts typed before it "
                           "can be backfilled. Nothing is guessed for you."),
    ("COMPONENT_TOTAL", "The typed components do not add up to the receipt's exact "
                        "amount, so the batch was refused."),
    ("ALREADY_POSTED", "That receipt already stands posted in the journal. A backfill "
                       "batch never posts an economic event twice."),
    ("ALREADY_REVIEWED", "That receipt already carries an accepted ledger review "
                         "outside a batch. Correct it through the guided posting path."),
    ("CURRENCY_MISMATCH", "That receipt's currency does not match this account's "
                          "currency."),
    ("NOT_PRE_ANCHOR", "That receipt is dated on or after the checkpoint anchor. It "
                       "belongs to the covered window and is handled by the guided "
                       "receipt review, not a backfill batch."),
]

# Candidate states that may legitimately be selected for a batch.
SELECTABLE_STATES = ("needs_review", "awaiting_backfill")

# The same plain-owner-language rule for the guided correction facts.
_PLAIN_FACTS += [
    ("BAD_CORRECTION", "This correction does not name the backfilled source it is "
                       "correcting, so it cannot be recorded."),
    ("NOT_BATCH_SOURCE", "That receipt is not a source of a confirmed backfill batch "
                         "on this account. Correct it through the guided path that "
                         "recorded it."),
    ("SOURCE_REMOVED", "That source receipt no longer exists, so there is nothing to "
                       "correct."),
    ("BAD_AMOUNT", "The corrected amount must be stated exactly and must be more than "
                   "zero. Removing a backfilled source entirely is not offered by this "
                   "guided path."),
    ("NO_CHANGE", "The amount and split you typed already stand for this source, so "
                  "there is nothing to correct."),
    ("MISSING_EVIDENCE", "A corrected amount names the bank evidence line it was "
                         "reviewed against. Nothing is corrected without its evidence."),
    ("COMMITTED_EXCEEDS_CORRECTION", "This receipt's money is already committed — "
                                     "applied to invoices, reserved for or paid out as a "
                                     "refund, or held as an unspent correction credit — by "
                                     "more than the corrected amount you typed. Reverse "
                                     "those operations first, then correct the source."),
    ("COMMITTED_POOL_EXCEEDS_CORRECTION", "The corrected split would leave less of one "
                                          "kind of money on this receipt than has already "
                                          "been committed from it. Reverse those operations "
                                          "first, then correct the source."),
]


def _plain_fact(text):
    """Plain sentence for one reported fact, keeping the domain's own wording."""
    for code, plain in _PLAIN_FACTS:
        if text.startswith(code):
            return plain
    return text


def _fact_list(facts):
    return [{"code": fact.split(":", 1)[0], "text": fact, "plain": _plain_fact(fact)} for fact in facts]


def _batch_state(account, *, using="default"):
    """The honest read the pages are built on: checkpoint, candidates, blockers."""
    return hb.historical_batch_candidates(account, using=using)


def _selectable(report):
    return [row for row in report["candidates"] if row["state"] in SELECTABLE_STATES]


def _ledger_label(line):
    account = LedgerAccount.objects.filter(code=line["code"]).first()
    label = f"{line['code']} · {account.label}" if account is not None else line["code"]
    return {"label": label, "direction": line["direction"], "amount_cents": line["amount_cents"]}


# --- the queue -------------------------------------------------------------------


@login_required
def historical_backfill_queue(request):
    """Every account with pre-anchor receipt history awaiting a backfill batch.

    Reads only: no batch, review, posting or chart row is created by opening this
    page. Accounts with nothing awaiting them are not listed, and an account with
    pre-anchor receipts but no verified checkpoint is listed with the reason the
    domain gives, never as an empty success.
    """
    rows = []
    awaiting = 0
    for account in FinancialAccount.objects.order_by("name"):
        report = _batch_state(account)
        counts = {}
        for row in report["candidates"]:
            counts[row["state"]] = counts.get(row["state"], 0) + 1
        selectable = counts.get("needs_review", 0) + counts.get("awaiting_backfill", 0)
        if not selectable and not report["blocked"]:
            continue
        awaiting += counts.get("needs_review", 0) + counts.get("awaiting_backfill", 0)
        rows.append(
            {
                "account": account,
                "checkpoint": report["checkpoint"],
                "counts": counts,
                "selectable": selectable,
                "blocked": _fact_list(report["blocked"]),
                "already": counts.get("posted", 0) + counts.get("reviewed_outside_batch", 0),
                # Each source is named with its own facts, so the queue is a real
                # work list rather than a set of counts: the receipts awaiting a
                # batch, and the ones that already stand posted or reviewed.
                "awaiting_rows": [
                    row for row in report["candidates"] if row["state"] in SELECTABLE_STATES
                ],
                "already_rows": [
                    row
                    for row in report["candidates"]
                    if row["state"] not in SELECTABLE_STATES
                ],
            }
        )
    return render(
        request,
        "core/historical_backfill_queue.html",
        {"rows": rows, "awaiting": awaiting},
    )


# --- the selection page -----------------------------------------------------------


def _render_backfill(request, account, report, form, plan=None, missing=(), blocked=()):
    return render(
        request,
        "core/historical_backfill.html",
        {
            "account": account,
            "checkpoint": report["checkpoint"],
            "report": report,
            "rows": report["candidates"],
            "blocked": _fact_list(report["blocked"]) if not blocked else _fact_list(blocked),
            "missing": _fact_list(missing),
            "plan": plan,
            "form": form,
            "refusals": form.non_field_errors,
            "field_rows": form.candidate_rows(),
            "selectable": len(_selectable(report)),
        },
    )


@login_required
def historical_backfill(request, account_pk):
    """One account's pre-anchor history and the selection form whose POST produces
    the read-only signed preview. Neither stage writes anything."""
    account = get_object_or_404(FinancialAccount, pk=account_pk)
    report = _batch_state(account)
    selectable = _selectable(report)

    if request.method == "POST":
        if not selectable and not report["blocked"]:
            messages.error(
                request,
                "Nothing in this account's history is awaiting a backfill batch. "
                "Nothing was recorded.",
            )
            return redirect("historical_backfill_queue")
        form = hb_forms.HistoricalBackfillForm(account, selectable, request.POST)
        if not form.is_valid():
            return _render_backfill(request, account, report, form)
        try:
            plan = hb.preview_historical_batch(
                account,
                form.selections,
                reviewer=request.user.username,
            )
        except hb.HistoricalBatchError as exc:
            form.add_error(None, str(exc))
            return _render_backfill(request, account, report, form)
        if plan.missing_facts or plan.blocked:
            # The preview names exactly which facts are missing or already stand;
            # an unresolved or blocked batch is never offered for confirmation.
            form.add_error(
                None,
                "This batch is not ready to confirm: "
                + " ".join(_plain_fact(fact) for fact in (plan.missing_facts + plan.blocked)),
            )
            return _render_backfill(
                request, account, report, form, plan=plan, missing=plan.missing_facts, blocked=plan.blocked
            )
        payload = {
            "version": 1,
            "account_id": account.pk,
            "actor": request.user.username,
            "selections": [
                {
                    "payment_id": selection["payment_id"],
                    "components": {
                        field: selection["components"].get(field) for field in CENTS_FIELDS
                    },
                }
                for selection in form.selections
            ],
            "reason": form.cleaned_data["reason"],
            "signature": plan.signature,
        }
        return render(
            request,
            "core/historical_backfill_preview.html",
            {
                "account": account,
                "checkpoint": plan.checkpoint,
                "preview_items": _preview_items(plan, form.typed_text),
                "missing": _fact_list(plan.missing_facts),
                "blocked": _fact_list(plan.blocked),
                "preview_signature": signing.dumps(payload, salt=PREVIEW_SIGNER_SALT),
                "batch_key": plan.batch_key,
                "reason": form.cleaned_data["reason"],
            },
        )

    return _render_backfill(
        request, account, report, hb_forms.HistoricalBackfillForm(account, selectable)
    )


def _preview_items(plan, typed_text):
    """The plan's own facts, shown exactly as the confirmation will record them.

    Each component carries the exact text the owner typed, so the confirmation
    re-parses the same amounts — never a cents number misread as dollars."""
    items = []
    for item in plan.items:
        typed = typed_text.get(item["payment_id"], {})
        components = [
            {
                "name": _COMPONENT_NAME[field],
                "cents_field": field,
                "label": _COMPONENT_LABEL[field],
                "cents": item["components"][field],
                "text": money_text(item["components"][field]),
                "typed": typed.get(field, ""),
            }
            for field in CENTS_FIELDS
        ]
        items.append(
            {
                "payment_id": item["payment_id"],
                "event_key": item["event_key"],
                "client_name": _client_name(item["payment_id"]),
                "amount_cents": item["amount_cents"],
                "currency": item["currency"],
                "economic_date": item["economic_date"],
                "components": components,
                "lines": [_ledger_label(line) for line in item["lines"]],
                "bridge": (
                    None
                    if item["bridge"] is None
                    else {
                        "economic_date": item["bridge"]["economic_date"],
                        "lines": [_ledger_label(line) for line in item["bridge"]["lines"]],
                    }
                ),
            }
        )
    return items


def _client_name(payment_id):
    from .models import ClientPayment

    payment = ClientPayment.objects.select_related("client").filter(pk=payment_id).first()
    return payment.client.name if payment is not None else f"receipt {payment_id}"


# --- the confirmation --------------------------------------------------------------


@login_required
@require_POST
def historical_backfill_confirm(request, account_pk):
    """Confirm one previewed backfill batch. The only path that reaches the ledger."""
    account = get_object_or_404(FinancialAccount, pk=account_pk)
    report = _batch_state(account)
    selectable = _selectable(report)

    submitted = (request.POST.get("preview_signature") or "").strip()
    try:
        payload = signing.loads(submitted, salt=PREVIEW_SIGNER_SALT) if submitted else None
    except signing.BadSignature:
        payload = None

    form = hb_forms.HistoricalBackfillForm(account, selectable, request.POST)
    if not isinstance(payload, dict):
        messages.error(
            request,
            "No valid preview was attached to this confirmation. Nothing was "
            "recorded — preview the exact effect and confirm again.",
        )
        return redirect("historical_backfill", account_pk=account.pk)
    if payload.get("actor") != request.user.username or payload.get("account_id") != account.pk:
        messages.error(
            request,
            "That preview belongs to a different account or a different signed-in "
            "owner. Nothing was recorded.",
        )
        return redirect("historical_backfill", account_pk=account.pk)
    # A preview whose signature already stands as a confirmed batch is recognized
    # as what it is — a repeated submission of a confirmation that already posted.
    # This read-only fast path mirrors the domain's own replay recognition, so a
    # double submission is never reported as a fresh refusal or a second posting.
    already = HistoricalBackfillBatch.objects.filter(
        account=account, review_signature=payload["signature"]
    ).first()
    if already is not None:
        messages.success(
            request,
            f"This exact backfill batch ({already.batch_key}) was already confirmed "
            f"once. Nothing was reviewed, posted or bridged a second time.",
        )
        return redirect("historical_backfill", account_pk=account.pk)
    if not form.is_valid():
        form.add_error(
            None,
            "The confirmation was refused before anything was recorded. Fix the "
            "details and preview again.",
        )
        return _render_backfill(request, account, report, form)
    if payload.get("selections") != form.selections or payload.get("reason") != form.cleaned_data["reason"]:
        messages.error(
            request,
            "The details submitted no longer match the details that were previewed. "
            "Nothing was recorded — preview again.",
        )
        return redirect("historical_backfill", account_pk=account.pk)

    try:
        outcome = hb.confirm_historical_batch(
            account,
            form.selections,
            reviewer=request.user.username,
            reason=payload["reason"],
            expected_signature=payload["signature"],
        )
    except hb.HistoricalBatchError as exc:
        # Expected domain refusals (a stale preview, a source that moved, a batch
        # that is unresolved or blocked, a competing write): the command refuses
        # inside its own write transaction and rolls back completely. Show the
        # domain's own plain account of what it refused, with the typed amounts
        # retained on a page that shows the history as it now stands.
        report = _batch_state(account)
        form.add_error(None, str(exc))
        return _render_backfill(request, account, report, form)

    if not outcome.created:
        messages.success(
            request,
            f"This exact backfill batch was already confirmed once "
            f"({outcome.batch_key}). Nothing was reviewed, posted or bridged a "
            f"second time.",
        )
    else:
        posted = ", ".join(
            f"{event['event_key']} → journal entry {event['entry_id']}" for event in outcome.events
        )
        messages.success(
            request,
            f"Backfill batch {outcome.batch_key} confirmed: {len(outcome.events)} source "
            f"receipt(s) posted once at their original dates, each with its opening "
            f"bridge ({posted}).",
        )
    return redirect("historical_backfill", account_pk=account.pk)


# --- the confirmed backfill history and its guided correction --------------------


@login_required
def historical_backfill_history(request, account_pk):
    """What this account's confirmed backfill batches recorded, what stands now, and
    the reviewed corrections applied to each source.

    Reads only: this page posts, corrects, bridges or charts nothing. Each source
    shows the amount its batch originally reviewed, the amount and split that
    currently stand, the posting revision and entry that carry it, and every
    durable correction row recorded against it. The correction link is offered only
    for a source this account's batch actually recorded. A reviewed historical
    expense (M6-004) appears in the same list as its durable batch item - the split
    it reviewed, what a reviewed correction has since changed, the event and bridge
    it posted, the statement rows attached to the posting - and it is corrected
    through its own guided page, ``historical_expense_correction``, never through
    the payment-keyed receipt correction."""
    account = get_object_or_404(FinancialAccount, pk=account_pk)
    report = _batch_state(account)
    rows = [_history_row(row) for row in hb.historical_batch_backfill_history(account)]
    return render(
        request,
        "core/historical_backfill_history.html",
        {
            "account": account,
            "checkpoint": report["checkpoint"],
            "rows": rows,
            "has_receipts": any(row["kind"] != "expense" for row in rows),
            "has_expenses": any(row["kind"] == "expense" for row in rows),
            "blocked": _fact_list(report["blocked"]),
        },
    )


def _component_cells(components):
    """The four reviewed component amounts, in the same order and words the batch
    form asks them in, or an em dash when the split is not stated."""
    return [
        {
            "label": label,
            "cents_field": cents_field,
            "cents": (components or {}).get(cents_field),
            "text": (
                money_text(components[cents_field])
                if components is not None and components.get(cents_field) is not None
                else "—"
            ),
        }
        for _, cents_field, label, _ in COMPONENTS
    ]


def _history_row(row):
    """One confirmed backfill source, decorated for display: what the batch
    reviewed, what currently stands, and each durable correction in its own
    words. No value here is browser-supplied.

    A reviewed historical expense (M6-004) has no receipt component split, so it
    is displayed from its own recorded split instead; its corrections are the
    immutable ``HistoricalExpenseCorrection`` rows — each one naming what stood
    before it and what the reviewed correction put in place. The ``kind`` marker
    is what the template branches on."""
    if row.get("kind") == "expense":
        return {
            **row,
            "components": [],
            "corrections": [
                {
                    "request_id": str(correction.request_id),
                    "previous_classification": correction.get_previous_classification_display(),
                    "classification": correction.get_classification_display(),
                    "previous_business_cents": correction.previous_business_cents,
                    "previous_personal_cents": correction.previous_personal_cents,
                    "business_cents": correction.business_cents,
                    "personal_cents": correction.personal_cents,
                    "previous_expense_ledger_code": (
                        correction.previous_expense_ledger.code
                        if correction.previous_expense_ledger_id is not None else None),
                    "expense_ledger_code": (
                        correction.expense_ledger.code
                        if correction.expense_ledger_id is not None else None),
                    "previous_revision": correction.previous_revision,
                    "revision": correction.revision,
                    "entry_id": correction.entry_id,
                    "bridge_entry_id": correction.bridge_entry_id,
                    "reviewer": correction.reviewer,
                    "reason": correction.reason,
                    "reviewed_on": correction.reviewed_on,
                }
                for correction in row["corrections"]
            ],
        }
    return {
        **row,
        "components": _component_cells(row["current_components"]),
        "corrections": [
            {
                "correction_key": correction.correction_key,
                "previous_amount_cents": correction.previous_amount_cents,
                "amount_cents": correction.amount_cents,
                "components": _component_cells(correction.components),
                "evidence_reference": correction.evidence.get("reference", ""),
                "evidence_note": correction.evidence.get("evidence_note", ""),
                "reviewer": correction.reviewer,
                "reason": correction.reason,
                "reviewed_on": correction.reviewed_on,
                "previous_revision": correction.previous_revision,
                "revision": correction.revision,
                "entry_id": correction.entry_id,
                "bridge_entry_id": correction.bridge_entry_id,
            }
            for correction in row["corrections"]
        ],
    }


def _correction_item(account, payment_id):
    """The read-only history row for one confirmed batch source of this account.

    ``None`` when no confirmed batch on this account recorded that receipt: the
    guided correction is only ever offered over a durable batch item, never over a
    receipt the browser names."""
    for row in hb.historical_batch_backfill_history(account):
        if row["payment_id"] == payment_id:
            return row
    return None


def _cents_text(cents) -> str:
    """Plain dollars-and-cents text (``150.00``) that the exact-money form will
    accept back verbatim. ``money_text`` is for labels: its ``$`` prefix is not a
    plain amount."""
    value = int(cents)
    sign = "-" if value < 0 else ""
    value = abs(value)
    return f"{sign}{value // 100}.{value % 100:02d}"


def _checkpoint_display(checkpoint):
    """The verified anchor, shown the same way on every backfill page. The domain
    calls it ``anchor_date`` in a plan and ``closing_date`` in a checkpoint read;
    both are the same durable fact."""
    if checkpoint is None:
        return None
    return {
        "closing_date": checkpoint.get("anchor_date") or checkpoint.get("closing_date"),
        "closing_balance_cents": checkpoint.get("closing_balance_cents"),
        "revision": checkpoint.get("revision"),
        "source_ref": checkpoint.get("source_ref"),
    }


def _render_correction(request, account, item, form, plan=None, missing=(), blocked=()):
    history = hb.historical_batch_backfill_history(account)
    current = next((row for row in history if row["payment_id"] == item["payment_id"]), item)
    return render(
        request,
        "core/historical_backfill_correction.html",
        {
            "account": account,
            "item": _history_row(current),
            "checkpoint": _checkpoint_display(
                plan.checkpoint if plan is not None else _batch_state(account)["checkpoint"]
            ),
            "plan": plan,
            "missing": _fact_list(missing),
            "blocked": _fact_list(blocked),
            "form": form,
            "component_form_fields": [form[name] for name, _, _, _ in COMPONENTS],
            "refusals": form.non_field_errors,
        },
    )


@login_required
def historical_backfill_correction(request, account_pk, payment_id):
    """Correct one backfilled source: the form states only the corrected source
    facts; the GET prefills them with exactly what currently stands. Neither the
    GET nor the preview POST writes anything."""
    account = get_object_or_404(FinancialAccount, pk=account_pk)
    item = _correction_item(account, payment_id)
    if item is None:
        messages.error(
            request,
            "That receipt is not a source of a confirmed backfill batch on this "
            "account, so this guided correction does not apply to it. Nothing was "
            "recorded.",
        )
        return redirect("historical_backfill_history", account_pk=account.pk)

    if request.method == "POST":
        form = hb_forms.HistoricalCorrectionForm(account, item, request.POST)
        if not form.is_valid():
            return _render_correction(request, account, item, form)
        try:
            plan = hb.preview_historical_batch_correction(
                account, form.correction, reviewer=request.user.username
            )
        except hb.HistoricalBatchError as exc:
            form.add_error(None, str(exc))
            return _render_correction(request, account, item, form)
        if plan.missing_facts or plan.blocked:
            form.add_error(
                None,
                "This correction is not ready to confirm: "
                + " ".join(_plain_fact(fact) for fact in (plan.missing_facts + plan.blocked)),
            )
            return _render_correction(
                request,
                account,
                item,
                form,
                plan=plan,
                missing=plan.missing_facts,
                blocked=plan.blocked,
            )
        payload = {
            "version": 1,
            "account_id": account.pk,
            "actor": request.user.username,
            "payment_id": form.correction["payment_id"],
            "amount_cents": form.correction["amount_cents"],
            "components": {
                field: form.correction["components"].get(field) for field in CENTS_FIELDS
            },
            "evidence": form.correction["evidence"],
            "reason": form.cleaned_data["reason"],
            "signature": plan.signature,
        }
        return render(
            request,
            "core/historical_backfill_correction_preview.html",
            {
                "account": account,
                "item": _history_row(item),
                "checkpoint": _checkpoint_display(plan.checkpoint),
                "plan": plan,
                "lines": [_ledger_label(line) for line in plan.corrected["lines"]],
                "bridge": (
                    None
                    if plan.corrected["bridge"] is None
                    else {
                        "economic_date": plan.corrected["bridge"]["economic_date"],
                        "lines": [
                            _ledger_label(line) for line in plan.corrected["bridge"]["lines"]
                        ],
                    }
                ),
                "components": [
                    {
                        "name": name,
                        "label": label,
                        "cents": plan.corrected["components"][cents_field],
                        "typed": form.typed_text.get(cents_field, ""),
                    }
                    for name, cents_field, label, _ in COMPONENTS
                ],
                "typed_amount": form.typed_amount,
                "preview_signature": signing.dumps(payload, salt=CORRECTION_PREVIEW_SIGNER_SALT),
                "correction_key": plan.correction_key,
                "reason": form.cleaned_data["reason"],
            },
        )

    current_components = item["current_components"] or {}
    initial = {
        "amount": _cents_text(item["current_amount_cents"]),
        "evidence_reference": (item["current_evidence"] or {}).get("reference", ""),
        "evidence_note": (item["current_evidence"] or {}).get("evidence_note", ""),
    }
    for name, cents_field, _, _ in COMPONENTS:
        cents = current_components.get(cents_field)
        if cents is not None:
            initial[name] = _cents_text(cents)
    return _render_correction(
        request, account, item, hb_forms.HistoricalCorrectionForm(account, item, initial=initial)
    )


@login_required
@require_POST
def historical_backfill_correction_confirm(request, account_pk, payment_id):
    """Confirm one previewed source correction. The only path that reaches the ledger."""
    account = get_object_or_404(FinancialAccount, pk=account_pk)
    item = _correction_item(account, payment_id)
    if item is None:
        messages.error(
            request,
            "That receipt is not a source of a confirmed backfill batch on this "
            "account. Nothing was recorded.",
        )
        return redirect("historical_backfill_history", account_pk=account.pk)

    submitted = (request.POST.get("preview_signature") or "").strip()
    try:
        payload = signing.loads(submitted, salt=CORRECTION_PREVIEW_SIGNER_SALT) if submitted else None
    except signing.BadSignature:
        payload = None

    form = hb_forms.HistoricalCorrectionForm(account, item, request.POST)
    if not isinstance(payload, dict):
        messages.error(
            request,
            "No valid preview was attached to this correction. Nothing was recorded — "
            "preview the exact effect and confirm again.",
        )
        return redirect("historical_backfill_correction", account_pk=account.pk, payment_id=payment_id)
    if (
        payload.get("actor") != request.user.username
        or payload.get("account_id") != account.pk
        or payload.get("payment_id") != payment_id
    ):
        messages.error(
            request,
            "That preview belongs to a different account, source or signed-in owner. "
            "Nothing was recorded.",
        )
        return redirect("historical_backfill_history", account_pk=account.pk)

    # A preview whose signature already stands as a recorded correction is what it
    # looks like: a repeated submission of a confirmation that already corrected it.
    # This read-only fast path mirrors the domain's own replay recognition, so a
    # double submission is never reported as a fresh refusal or a second correction.
    already = HistoricalBatchCorrection.objects.filter(
        item__batch__account=account, correction_signature=payload["signature"]
    ).first()
    if already is not None:
        messages.success(
            request,
            f"This exact correction ({already.correction_key}) was already confirmed "
            f"once. Nothing was corrected or bridged a second time.",
        )
        return redirect("historical_backfill_history", account_pk=account.pk)

    if not form.is_valid():
        form.add_error(
            None,
            "The confirmation was refused before anything was recorded. Fix the "
            "details and preview again.",
        )
        return _render_correction(request, account, item, form)
    if (
        payload.get("payment_id") != form.correction["payment_id"]
        or payload.get("amount_cents") != form.correction["amount_cents"]
        or payload.get("components") != form.correction["components"]
        or payload.get("evidence") != form.correction["evidence"]
        or payload.get("reason") != form.cleaned_data["reason"]
    ):
        messages.error(
            request,
            "The details submitted no longer match the details that were previewed. "
            "Nothing was recorded — preview again.",
        )
        return redirect("historical_backfill_correction", account_pk=account.pk, payment_id=payment_id)

    try:
        outcome = hb.confirm_historical_batch_correction(
            account,
            form.correction,
            reviewer=request.user.username,
            reason=payload["reason"],
            expected_signature=payload["signature"],
        )
    except hb.HistoricalBatchError as exc:
        # Expected domain refusals (a stale preview, a revision or checkpoint that
        # moved, a locked period, a blocked or unresolved correction): the command
        # refuses inside its own write transaction and rolls back completely. Show
        # the domain's own plain account of what it refused, with the typed amounts
        # retained on a page that still shows the source as it now stands.
        form.add_error(None, str(exc))
        return _render_correction(request, account, item, form)

    if not outcome.created:
        messages.success(
            request,
            f"This exact correction ({outcome.correction_key}) was already confirmed "
            f"once. Nothing was corrected or bridged a second time.",
        )
    else:
        messages.success(
            request,
            f"Correction {outcome.correction_key} confirmed: {outcome.event_key} "
            f"revision {outcome.previous_revision} was corrected to revision "
            f"{outcome.revision} (journal entry {outcome.entry_id}), with its opening "
            f"bridge corrected alongside it (entry {outcome.bridge_entry_id}) so the "
            f"verified anchor still balances. The original receipt and its accepted "
            f"review are unchanged.",
        )
    return redirect("historical_backfill_history", account_pk=account.pk)
