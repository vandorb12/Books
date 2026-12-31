"""M4-003 C1b: the guided receipt ledger-review UI (auth-gated, preview then confirm).

Controlling documents: ``M4_EXECUTION_PLAN.md`` C1b (guided receipt review ->
exact preview -> confirm -> journal), ``M4_003_TICKET.md`` (existing unposted M3
history gets an explicit preview/confirmation; missing facts are listed and
unresolved events stay in Needs Review), ``M4_005_TICKET.md`` walkthrough cases
1-4, ``M3_M4_HANDOFF.md`` provenance (service and an intentional advance are both
service income but stay separate facts), ``M0_POSTING_RULES.md`` (an economic
event posts once; a receipt is not a transfer) and ``M0_TECHNICAL_PLAN.md``
(exact integer cents).

This module adds no posting logic of its own. It is the guided front end for the
accepted C1a service (``core.receipt_review``): ``prepare_receipt_review`` for
the read-only exact preview, ``receipt_review_status`` for the honest queue and
detail state, and ``confirm_receipt_review`` as the single write path. The stage
boundary mirrors the accepted M4-005 cutover pattern:

* The queue and the review page (GET) read only. They show missing facts,
  already-posted history, corrected chains, pre-anchor receipts awaiting the
  reviewed C3 backfill, and accepted immutable reviews — and they write nothing.
* The preview POST validates the typed components, calls the read-only domain
  plan and shows its exact journal lines. It carries a server-signed preview
  identity bound to the signed-in actor, the receipt, the typed component cents,
  the plan signature and the effect-determining source identity. It writes
  nothing. The receipt block it displays is taken from the plan's own recorded
  facts, verified row-by-row against the current database: a page never renders
  a receipt it loaded earlier beside a token built from different facts, and if
  any displayed fact no longer equals what the plan recorded, the preview is
  refused and a fresh one is required (C1b-F1).
* Only the confirm POST reaches the domain command. The view first re-validates
  the typed facts and rejects a token that was forged, produced for another
  receipt or another owner, or whose components no longer match what was typed
  back; the command then re-reads every fact fresh inside its own write
  transaction and refuses a stale or changed preview (``expected_signature`` /
  ``expected_source_identity``). A refusal leaves no partial state; an exact
  replay of an accepted review returns the existing review and posting instead
  of recording anything a second time.

The receipt's own facts (client, amount, currency, dates, receiving account,
reference, evidence) are never form fields, and no browser-supplied value ever
selects a different source, event key, revision or ledger account. The actor is
always the signed-in owner, never a form field. There is no journal editor here
(OPEN M4-UI-001) and no allocation policy (OPEN M4-PAY-001): blank fields stay
unresolved and a typed 0 is an explicit none.
"""

from datetime import date

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from . import ledger_cutover
from . import receipt_review as rr
from .models import CLIENT_PAYMENT_REVERSED, ClientPayment, LedgerAccount
from .receipt_review_forms import CENTS_FIELDS, COMPONENTS, ReceiptComponentForm, money_text

PREVIEW_SIGNER_SALT = "core.receipt_review_views.receipt_review_preview"

# cents field -> plain component label, for refusal wording.
_COMPONENT_LABEL = {cents_field: label for _, cents_field, label, _ in COMPONENTS}

# The one sentence that names the C1b-F1 capture boundary for the owner.
CHANGED_WHILE_TYPING = (
    "This receipt's own facts changed while you were filling this in, so no preview "
    "was issued: a preview must show exactly the receipt the confirmation would "
    "stand on. Nothing was recorded. Reload this page and preview again against the "
    "receipt as it now stands."
)


def _iso(value):
    return value.isoformat() if value is not None else None


def _as_date(value):
    return date.fromisoformat(value) if value else None


def _reload_payment(payment):
    """The current row for the receipt facts a page displays.

    The accepted review service re-reads every source fact inside its own calls, so
    a page must never render an earlier cached row beside state — or a signed token
    — produced from the current one (C1b-F1). Returns ``None`` when the receipt no
    longer exists."""
    try:
        return ClientPayment.objects.select_related(
            "client", "destination_account"
        ).get(pk=payment.pk)
    except ClientPayment.DoesNotExist:
        return None


def _preview_source(payment, plan):
    """The exact receipt the signed preview may display, or ``None``.

    ``prepare_receipt_review`` builds its plan (and therefore the signature a
    confirmation must carry) from freshly read facts. This re-reads the same rows
    and refuses the preview unless every fact the page would show — client and
    receipt id, amount, currency, status, dates, receiving account and its ledger
    link, reference and evidence note — still equals what the plan recorded. Proof
    facts are then taken from the plan itself, so the page and the token cannot
    diverge; only names come from the verified rows. A refusal here is not a
    replacement for the command's own freshness check at confirmation: it only
    guarantees that what the owner was shown is what the confirmation binds."""
    identity = plan.source_identity
    source = _reload_payment(payment)
    if source is None or identity.get("payment_id") != source.pk:
        return None

    evidence = identity.get("evidence") or {}
    if (
        identity.get("client_id") != source.client_id
        or identity.get("receipt_amount_cents") != source.amount_cents
        or identity.get("currency") != source.currency
        or identity.get("status") != source.status
        or identity.get("received_on") != _iso(source.received_on)
        or identity.get("notice_date") != _iso(source.notice_date)
        or identity.get("bank_posted_on") != _iso(source.bank_posted_on)
        or identity.get("request_id") != source.request_id
        or evidence.get("reference") != source.reference
        or evidence.get("evidence_note") != source.evidence_note
    ):
        return None

    live = source.destination_account
    recorded = identity.get("destination")
    # The same accepted cutover identity the review service itself recorded
    # (``ledger_cutover._source_identity``: account id/ownership/type/currency and
    # the linked ledger row's id/code/role), re-read now and compared as a whole.
    live_destination = (
        None
        if live is None
        else ledger_cutover._source_identity(live)
    )
    if recorded != live_destination:
        # The receiving account itself, or the ledger account it is linked to,
        # moved under this page: the same refusal as a changed receipt fact.
        return None

    return {
        "payment_id": identity["payment_id"],
        "client_name": source.client.name,
        "amount_cents": identity["receipt_amount_cents"],
        "currency": identity["currency"],
        "received_on": _as_date(identity.get("received_on")),
        "reference": evidence.get("reference"),
        "evidence_note": evidence.get("evidence_note"),
        "destination_name": None if live is None else live.name,
    }


def _entry_id(posting_state):
    """The journal entry this receipt's ledger history actually stands on."""
    if posting_state["derived"] is not None:
        return posting_state["derived"]["entry_id"]
    if posting_state["legacy"]:
        return posting_state["legacy"][0]["entry_id"]
    return None


def _pre_anchor_text(payment, status):
    checkpoint = status["checkpoint"] or {}
    closing = checkpoint.get("closing_date") or "its verified opening balance"
    return (
        f"This receipt arrived {payment.received_on}, before "
        f"{payment.destination_account.name}'s verified opening balance "
        f"({closing}). Historical movement before that date is handled by the "
        "reviewed backfill step, not by this page — it stays visible here as "
        "awaiting that step, and nothing can be posted for it yet."
    )


def _plain_gate(fact, payment, status):
    """Plain-language explanation for one blocked fact or gate code, or ``None``
    when this code is not a gate the page needs to narrate."""
    if fact == rr.MISSING_PAYMENT:
        if payment.status == CLIENT_PAYMENT_REVERSED:
            return "This payment was reversed. A reversed receipt posts nothing."
        return (
            "This payment is not confirmed as received yet. Confirm the receipt "
            "date and the receiving account on the payment page first."
        )
    if fact == rr.MISSING_DATE:
        return "The confirmed receipt date is missing. Set it on the payment page."
    if fact == rr.MISSING_DESTINATION:
        return "The receiving account is not confirmed yet. Set it on the payment page."
    if fact == rr.ALREADY_POSTED:
        return (
            "This receipt is already posted in the journal from earlier records. "
            "It keeps its existing posting; a review here would never post it twice."
        )
    if fact == rr.CANONICAL_SUPERSEDED:
        return (
            "This receipt's journal history was reversed or corrected forward. The "
            "corrected chain says what stands; a new review against the superseded "
            "record is not offered."
        )
    if fact == rr.CANONICAL_NO_POST:
        return (
            "This receipt's history carries an explicit reviewed no-post decision. "
            "It stays as decided."
        )
    if fact == rr.PRE_ANCHOR:
        return _pre_anchor_text(payment, status)
    if fact == rr.LOCKED_PERIOD:
        return (
            "A period this review would touch is locked by a verified statement "
            "reconciliation. Unlocking or correcting a locked period is a reviewed "
            "correction, not a new posting here."
        )
    if fact == rr.MIXED_PURPOSES:
        return (
            "This receipt's remainder was classified as both an accidental credit "
            "and an intentional advance. That conflict needs a reviewed correction "
            "of the classification before a ledger review can stand."
        )
    if fact == rr.CONFLICTING_PURPOSE:
        return (
            "The amounts entered contradict this receipt's recorded remainder "
            "purpose. Review the classification on the Funds page first; nothing "
            "was changed here."
        )
    if fact == rr.UNMAPPED_PURPOSE:
        return (
            "This receipt's remainder carries a purpose the ledger has no accepted "
            "posting for yet. It stays in Needs Review until that policy is settled."
        )
    if fact == rr.MILEAGE_BLOCKED:
        return "Mileage has no accepted ledger mapping yet (open policy decision)."
    if fact.startswith("unresolved_ledger_account"):
        return (
            "The receiving account cannot be mapped to a business ledger account "
            "yet. Nothing was posted."
        )
    return None


def _plain_refusal(fact, payment, status):
    """Refusal wording for a domain refusal code raised by prepare or confirm."""
    if fact == rr.MISSING_COMPONENTS:
        return "Enter every component amount. A blank field is an unresolved fact; type 0 when you mean none of this kind."
    if fact.startswith(rr.MISSING_COMPONENT + ":"):
        name = fact.split(":", 1)[1]
        label = _COMPONENT_LABEL.get(name, name)
        return f"Enter the {label.lower()} amount (0 counts as an explicit none)."
    if fact == rr.COMPONENT_TOTAL:
        return "The four amounts must add up to the receipt exactly."
    # The freshness and correction conflicts (``changed_reviewed_facts``,
    # ``stale_review_plan``, ``review_superseded_by_correction``) each cover
    # several distinct situations, and the domain message already names the one
    # that actually happened in owner-readable terms. Those pass through
    # verbatim rather than being flattened into one generic sentence.
    return _plain_gate(fact, payment, status)


def _refusal_text(exc, payment, status):
    """Owner-readable wording for one domain refusal."""
    mapped = [
        text
        for text in (_plain_refusal(fact, payment, status) for fact in exc.missing_facts)
        if text is not None
    ]
    if mapped:
        return (
            "Nothing was recorded: " + "; ".join(mapped)
            + ". Fix this and preview again — a preview records nothing."
        )
    return " ".join(str(message) for message in exc.messages)


def _review_state(payment, status):
    """``(gate_text, offer_form, entry_id)`` for one receipt's review page/queue.

    Honest state only: an accepted review is immutable, posted or corrected
    history is reported as such, pre-anchor receipts name the C3 requirement,
    and a receipt with unresolved facts is listed as Needs Review."""
    posting_entry = _entry_id(status["posting"])
    if status["reviewed"]:
        return (
            "This receipt's ledger review is accepted and immutable. The accepted "
            "amounts are recorded once; a later mistake is fixed through a "
            "correction, never a new review.",
            False,
            posting_entry,
        )
    for fact in status["blocked"]:
        text = _plain_gate(fact, payment, status)
        if text is not None:
            return (text, False, posting_entry)
    for fact in status["missing_facts"]:
        text = _plain_gate(fact, payment, status)
        if text is not None:
            return (text, False, posting_entry)
    return (None, True, posting_entry)


def _queue_label(payment, status):
    """Short honest state for one queue row (plain owner language)."""
    if status["reviewed"]:
        return ("reviewed", "Ledger reviewed — immutable")
    blocked = status["blocked"]
    if rr.PRE_ANCHOR in blocked:
        return ("pre_anchor", "Awaiting the historical backfill step")
    if rr.ALREADY_POSTED in blocked:
        return ("posted", "Already posted from earlier records")
    if rr.CANONICAL_SUPERSEDED in blocked or rr.CANONICAL_NO_POST in blocked:
        return ("corrected", "Corrected history stands")
    if blocked:
        return ("blocked", "Blocked — open the review page for the reason")
    if status["posted"]:
        return ("posted", "Already posted in the journal")
    missing = status["missing_facts"]
    if rr.MISSING_PAYMENT in missing:
        if payment.status == CLIENT_PAYMENT_REVERSED:
            return ("reversed", "Reversed — posts nothing")
        return ("pending", "Not confirmed as received yet")
    if rr.MISSING_DATE in missing or rr.MISSING_DESTINATION in missing:
        return ("incomplete", "Missing receipt facts")
    return ("needs_review", "Needs ledger review")


@login_required
def receipt_review_queue(request):
    """Every recorded receipt and its honest ledger-review state. Reads only."""
    payments = ClientPayment.objects.select_related("client", "destination_account")
    rows = []
    needs_count = 0
    for payment in payments:
        status = rr.receipt_review_status(payment)
        gate, offer, entry_id = _review_state(payment, status)
        if offer:
            needs_count += 1
        kind, label = _queue_label(payment, status)
        rows.append(
            {
                "payment": payment,
                "status": status,
                "gate": gate,
                "offer": offer,
                "entry_id": entry_id,
                "kind": kind,
                "label": label,
            }
        )
    return render(
        request,
        "core/receipt_review_queue.html",
        {"rows": rows, "needs_count": needs_count},
    )


def _render_review(request, payment, status, form, gate, offer, entry_id):
    from .payments import eligible_invoices, suggest_invoice_split, PaymentServiceError
    from decimal import Decimal
    suggestions = []
    if offer and not status["reviewed"]:
        for invoice in eligible_invoices(payment):
            if not (invoice.document_snapshot or {}).get("mileage_cents"):
                continue
            try:
                split = suggest_invoice_split(invoice, payment.amount_cents)
            except PaymentServiceError:
                continue
            if split:
                values = {key.removesuffix("_cents"): f"{Decimal(value)/100:.2f}"
                          for key, value in split.items()}
                suggestions.append((invoice, values))
                if request.method == "GET" and request.GET.get("suggest") == str(invoice.pk):
                    form.initial.update(values, advance="0", credit="0")
    component_rows = None
    if status["reviewed"]:
        component_rows = [
            {"label": label, "cents": status["components"][cents_field]}
            for _, cents_field, label, _ in COMPONENTS
        ]
    return render(
        request,
        "core/receipt_review.html",
        {
            "payment": payment,
            "status": status,
            "form": form,
            "gate": gate,
            "offer": offer,
            "entry_id": entry_id,
            "field_pairs": form.field_pairs(),
            "component_rows": component_rows,
            "mileage_suggestions": suggestions,
        },
    )


@login_required
def receipt_review(request, pk):
    """One receipt's fixed facts, its honest state, and the component form whose
    POST produces the read-only signed preview. Neither stage writes anything."""
    payment = get_object_or_404(
        ClientPayment.objects.select_related("client", "destination_account"), pk=pk
    )
    status = rr.receipt_review_status(payment)
    gate, offer, entry_id = _review_state(payment, status)

    if request.method == "POST":
        if status["reviewed"]:
            messages.error(
                request,
                "This receipt's ledger review is already accepted and immutable. "
                "It cannot be reviewed again; a mistake is fixed through a "
                "correction, never a new review. Nothing was recorded.",
            )
            return redirect("receipt_review", pk=payment.pk)
        if not offer:
            messages.error(
                request,
                gate
                + " Nothing was recorded, and no preview is offered for this receipt as it stands.",
            )
            return redirect("receipt_review", pk=payment.pk)
        form = ReceiptComponentForm(payment, request.POST)
        if not form.is_valid():
            return _render_review(request, payment, status, form, gate, offer, entry_id)
        try:
            # Only the fields actually typed are asserted; an omitted field stays
            # an unresolved fact the service names, never a None it must reject.
            plan = rr.prepare_receipt_review(payment, form.components)
        except rr.ReceiptReviewError as exc:
            form.add_error(None, _refusal_text(exc, payment, status))
            return _render_review(request, payment, status, form, gate, offer, entry_id)
        source = _preview_source(payment, plan)
        if source is None:
            # The receipt moved (or went away) under this page: the plan no longer
            # matches what could honestly be displayed. Refuse the preview and
            # require a fresh look at the receipt as it now stands.
            current = _reload_payment(payment)
            if current is None:
                messages.error(request, CHANGED_WHILE_TYPING)
                return redirect("receipt_review_queue")
            payment = current
            status = rr.receipt_review_status(payment)
            gate, offer, entry_id = _review_state(payment, status)
            if not offer:
                messages.error(
                    request, CHANGED_WHILE_TYPING + (f" {gate}" if gate else "")
                )
                return redirect("receipt_review", pk=payment.pk)
            form.add_error(None, CHANGED_WHILE_TYPING)
            return _render_review(request, payment, status, form, gate, offer, entry_id)
        payload = {
            "version": 1,
            "payment_id": payment.pk,
            "actor": request.user.username,
            "components": {field: plan.components[field] for field in CENTS_FIELDS},
            "reason": form.cleaned_data["reason"],
            "note": form.cleaned_data.get("note") or "",
            "signature": plan.signature,
            # The command's ``expected_source_identity`` is the destination
            # identity the preview bound (account id/ownership/type/currency and
            # ledger link), exactly as the accepted cutover previews carry it.
            "source_identity": plan.source_identity["destination"],
        }
        return render(
            request,
            "core/receipt_review_preview.html",
            {
                # The receipt block is rendered from the plan's own recorded facts,
                # verified against the live rows: display and token are one source.
                "source": source,
                "preview_lines": _preview_rows(source, plan),
                "preview_signature": signing.dumps(payload, salt=PREVIEW_SIGNER_SALT),
                # The exact text the owner typed rides along with each component,
                # so the confirmation re-parses the same amounts — never a cents
                # number misread as dollars.
                "components": [
                    {
                        "name": name,
                        "label": label,
                        "explanation": explanation,
                        "typed": form.typed_text.get(cents_field, ""),
                    }
                    for name, cents_field, label, explanation in COMPONENTS
                ],
                "reason": form.cleaned_data["reason"],
                "note": form.cleaned_data.get("note") or "",
            },
        )

    return _render_review(
        request, payment, status, ReceiptComponentForm(payment), gate, offer, entry_id
    )


def _preview_rows(source, plan):
    """The plan's exact journal lines, named the way the journal will name them."""
    rows = []
    for line in plan.preview_lines:
        account = LedgerAccount.objects.filter(code=line["code"]).first()
        if account is not None:
            label = f"{account.code} · {account.label}"
        elif line.get("link_pending"):
            label = (
                f"{line['code']} · {source['destination_name']} "
                "(the business ledger account for this account, created at confirmation)"
            )
        else:
            label = line["code"]
        rows.append(
            {
                "label": label,
                "direction": line["direction"],
                "amount_cents": line["amount_cents"],
                "memo": line.get("memo") or "",
            }
        )
    return rows


@login_required
@require_POST
def receipt_review_confirm(request, pk):
    """Confirm one previewed receipt review. The only path that reaches the ledger."""
    payment = get_object_or_404(
        ClientPayment.objects.select_related("client", "destination_account"), pk=pk
    )
    status = rr.receipt_review_status(payment)
    gate, offer, entry_id = _review_state(payment, status)

    form = ReceiptComponentForm(payment, request.POST)
    submitted = (request.POST.get("preview_signature") or "").strip()
    try:
        payload = signing.loads(submitted, salt=PREVIEW_SIGNER_SALT) if submitted else None
    except signing.BadSignature:
        payload = None

    if not form.is_valid():
        form.add_error(
            None,
            "The confirmation was refused before anything was recorded. Fix the "
            "details and preview again.",
        )
        return _render_review(request, payment, status, form, gate, offer, entry_id)
    if not isinstance(payload, dict):
        messages.error(
            request,
            "No valid preview was attached to this confirmation. Nothing was "
            "recorded — preview the exact effect and confirm again.",
        )
        return _render_review(request, payment, status, form, gate, offer, entry_id)
    if payload.get("actor") != request.user.username or payload.get("payment_id") != payment.pk:
        messages.error(
            request,
            "That preview belongs to a different receipt or a different signed-in "
            "owner. Nothing was recorded.",
        )
        return _render_review(request, payment, status, form, gate, offer, entry_id)
    if payload.get("components") != form.components:
        messages.error(
            request,
            "The amounts posted back no longer match the amounts that were "
            "previewed. Nothing was recorded — preview again.",
        )
        return _render_review(request, payment, status, form, gate, offer, entry_id)

    try:
        outcome = rr.confirm_receipt_review(
            payment,
            payload["components"],
            actor=request.user.username,
            reason=payload["reason"],
            expected_signature=payload["signature"],
            note=payload["note"],
            expected_source_identity=payload["source_identity"],
        )
    except rr.ReceiptReviewError as exc:
        # Expected domain refusals (changed facts, a stale preview, a superseded
        # review, a gate that moved): the command refuses inside its own write
        # transaction and rolls back completely. Show the domain's own plain
        # account of what it refused, with the typed amounts retained, on a page
        # that shows the receipt as it now stands (C1b-F1).
        current = _reload_payment(payment)
        if current is None:
            messages.error(
                request,
                _refusal_text(exc, payment, status)
                + " This receipt no longer exists, so nothing was recorded.",
            )
            return redirect("receipt_review_queue")
        payment = current
        status = rr.receipt_review_status(payment)
        gate, offer, entry_id = _review_state(payment, status)
        messages.error(request, _refusal_text(exc, payment, status))
        return _render_review(request, payment, status, form, gate, offer, entry_id)

    # The banner states every reviewed amount as exact dollars and cents of this
    # receipt's currency, never as the internal integer cents (C1b-F2). The stored
    # component cents are untouched.
    amounts = ", ".join(
        f"{_COMPONENT_LABEL[field].lower()} {money_text(payload['components'][field])}"
        f" {payment.currency}"
        for field in CENTS_FIELDS
        if payload["components"][field]
    )
    if outcome.replayed:
        messages.success(
            request,
            f"This exact review was already accepted and posted once ({amounts}). "
            "Nothing was reviewed, posted or changed a second time.",
        )
    elif outcome.posting_created:
        messages.success(
            request,
            f"Review accepted and posted once ({amounts}) — journal entry "
            f"{outcome.entry_id}, event {outcome.event_key} revision {outcome.revision}.",
        )
    else:
        messages.success(
            request,
            f"Review accepted against this receipt's existing posting "
            f"(journal entry {outcome.entry_id}) — nothing was posted a second time.",
        )
    if outcome.entry_id is not None:
        return redirect("journal_entry", pk=outcome.entry_id)
    return redirect("payment_detail", pk=payment.pk)
