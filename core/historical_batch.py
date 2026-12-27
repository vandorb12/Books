"""M4-005 C3 — guided source-backed historical backfill batches and bridges.

Controlling documents: ``M4_EXECUTION_PLAN.md`` C3, ``M4_005_TICKET.md``
(guided backfill preview/confirm and synthetic acceptance), M0_CUTOVER_CONTRACT.md
(Registers, checkpoints, backfill, Coverage), M0_ACCOUNTING_CONTRACT.md,
M0_POSTING_RULES.md invariants 1-3, V1_PORTABILITY.md (stable IDs, exact source
links, correction history), and OPEN M4-PAY-001 (component amounts are never
inferred).

What this seam owns
-------------------
``preview_historical_batch``
    Read-only selection/preview over actual confirmed M3 receipts against the
    account's current verified opening checkpoint. It writes nothing: no chart
    row, no review, no posting, no batch. Each item names the exact source
    receipt, the derived event identity, the original economic date, the exact
    reviewed component split and its journal effect, and the linked balance-only
    opening bridge at the anchor date. Missing review facts, already-posted or
    duplicate sources, non-pre-anchor dates, personal accounts and a missing or
    mismatched checkpoint are reported, not repaired.

``confirm_historical_batch``
    One signed atomic command. It re-reads every effect-determining fact,
    recomputes the plan, and refuses a stale or mismatched preview before any
    write. Inside one transaction it claims the durable batch row, posts every
    selected source through the canonical ``record_backfill_batch`` command
    (event at the original date plus its opening bridge against the verified
    checkpoint), and writes the accepted ``ReceiptComponentReview`` rows the
    pre-anchor receipts required — the C3 confirm is itself the accepted
    review/posting service for them (C1a refuses pre-anchor receipts by design).
    A late failure rolls the whole batch back; no partial event/bridge/review
    set survives. An exact repeat of the confirmed signature recognizes the
    stored batch and posts nothing new.

Nothing here is browser-controlled: the event key, revision, journal lines,
anchor date and anchor balance are derived from the source receipts and the
canonical checkpoint state, never supplied by a caller. Money is integer cents.
"""

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date

from django.db import IntegrityError, transaction

from . import (
    db_conflicts,
    ledger_corrections as corrections,
    ledger_cutover as cv,
    ledger_mapping as lm,
    payments as pay,
)
from .models import (
    CLIENT_PAYMENT_RECEIVED,
    ClientPayment,
    EvidenceLink,
    FUNDING_KIND_ADVANCE,
    FUNDING_KIND_CREDIT,
    FUNDING_KIND_DIRECT,
    HistoricalBackfillBatch,
    HistoricalBatchCorrection,
    HistoricalBatchItem,
    HistoricalExpenseBatchItem,
    HistoricalExpenseCorrection,
    JOURNAL_DIRECTION_CREDIT,
    JOURNAL_DIRECTION_DEBIT,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    PostingRecord,
    ReceiptComponentReview,
)

MAX_WRITE_ATTEMPTS = 3


class HistoricalBatchError(Exception):
    """Base for the guided backfill seam."""


class HistoricalBatchUnresolved(HistoricalBatchError):
    """Required reviewed facts are missing; nothing is inferred (OPEN M4-PAY-001)."""


class HistoricalBatchBlocked(HistoricalBatchError):
    """A reviewed fact stands that blocks this batch (already posted, personal
    account, non-pre-anchor date, missing checkpoint, and similar)."""


class HistoricalBatchConflict(HistoricalBatchError):
    """The confirmation no longer matches the preview the owner was shown, or a
    competing change committed against the same reviewed batch."""


@dataclass(frozen=True)
class HistoricalBatchPlan:
    """Read-only preview result: exactly what one confirmation would post, or
    exactly which facts block it."""

    account_id: int
    reviewer: str
    checkpoint: dict
    items: list
    signature: str
    batch_key: str
    missing_facts: tuple
    blocked: tuple
    _requests_by_payment: dict = field(repr=False, default_factory=dict)

    @property
    def ok(self):
        return not self.missing_facts and not self.blocked


@dataclass(frozen=True)
class HistoricalBatchOutcome:
    """Outcome of one confirmation (or its exact recognized replay)."""

    batch_key: str
    batch_id: int
    created: bool
    events: list
    signature: str


# --- canonical reads -----------------------------------------------------------


def _canonical_components(components):
    """Explicit reviewed component amounts, or ``None``. Nothing is inferred:
    a selection without all four component amounts is unresolved (OPEN
    M4-PAY-001), and negatives or non-integers are malformed."""
    if not isinstance(components, dict):
        return None
    keys = ("service_cents", "reimbursement_cents", "credit_cents", "advance_cents")
    out = {}
    for key in keys:
        value = components.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        out[key] = value
    return out


def _signature(payload):
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _preview_lines(requests):
    """The exact effect as shown to the reviewer: code, direction, cents."""
    return [
        {"code": r["code"], "direction": r["direction"], "amount_cents": r["amount_cents"]}
        for r in requests
    ]


def _signed_lines(requests):
    return sorted(
        ((r["code"], r["direction"], r["amount_cents"]) for r in requests)
    )


def _linked_ledger_account(account, using):
    return LedgerAccount.objects.using(using).filter(source_account=account).first()


def _bridge_preview(ledger_code, net_movement):
    """The balance-only bridge at the anchor date, mirroring the canonical
    ``_bridge_lines`` sign so the previewed bridge is the executed bridge."""
    if net_movement > 0:
        return [
            {"code": ledger_code, "direction": JOURNAL_DIRECTION_CREDIT, "amount_cents": net_movement},
            {"code": cv.OPENING_EQUITY_CODE, "direction": JOURNAL_DIRECTION_DEBIT, "amount_cents": net_movement},
        ]
    magnitude = -net_movement
    return [
        {"code": ledger_code, "direction": JOURNAL_DIRECTION_DEBIT, "amount_cents": magnitude},
        {"code": cv.OPENING_EQUITY_CODE, "direction": JOURNAL_DIRECTION_CREDIT, "amount_cents": magnitude},
    ]


def _source_evidence(payment, *, using="default"):
    """Every source fact the reviewer actually read for one receipt, re-read from
    the database here (never from a caller's cached ORM row).

    The reviewed decision depends on more than the component amounts: which client
    paid, which source request and bank evidence named the receipt, and the full
    identity of the destination register (ownership, type, currency and its ledger
    link) that decides which chart rows the effect touches. A confirmation whose
    preview was built against one set of these facts must refuse if any of them
    moved afterwards (AGENTS.md rule 5, M0_CUTOVER_CONTRACT execution freshness)."""
    fresh = (
        ClientPayment.objects.using(using)
        .select_related("client", "destination_account")
        .get(pk=payment.pk)
    )
    return {
        "client_id": fresh.client_id,
        "request_id": fresh.request_id,
        "status": fresh.status,
        "amount_cents": fresh.amount_cents,
        "currency": fresh.currency,
        "received_on": fresh.received_on.isoformat() if fresh.received_on else None,
        "reference": fresh.reference,
        "evidence_note": fresh.evidence_note,
        "destination": (
            None
            if fresh.destination_account_id is None
            else cv._source_identity(fresh.destination_account, using=using)
        ),
    }


def _account_net(ledger_code, requests):
    net = 0
    for r in requests:
        if r["code"] != ledger_code:
            continue
        net += r["amount_cents"] if r["direction"] == JOURNAL_DIRECTION_DEBIT else -r["amount_cents"]
    return net


# --- the plan ------------------------------------------------------------------


def _build_plan(account, selections, *, reviewer, using="default"):
    """Assemble the preview from freshly read facts. Never writes anything."""
    missing = []
    blocked = []
    items = []
    requests_by_payment = {}

    if not isinstance(account, cv.FinancialAccount):
        raise HistoricalBatchUnresolved("account must be a FinancialAccount.")
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise HistoricalBatchUnresolved("A backfill batch needs a reviewer.")
    # The account itself is re-read here: a caller's cached ORM row is never
    # trusted for ownership, currency or the ledger link the batch posts against.
    account = cv.FinancialAccount.objects.using(using).get(pk=account.pk)
    if not isinstance(selections, (list, tuple)) or not selections:
        blocked.append("NO_SOURCES: no source receipts were selected for this batch.")
        selections = []

    checkpoint_state = cv.current_checkpoint_state(account, using=using)
    checkpoint = None
    if checkpoint_state is None or not checkpoint_state["is_checkpoint"]:
        blocked.append(
            "NO_CHECKPOINT: this account has no verified opening checkpoint to "
            "back a backfill batch against."
        )
    if account.ownership != OWNERSHIP_BUSINESS:
        blocked.append(
            "PERSONAL_ACCOUNT: personal registers reconcile in their own personal "
            "register; a backfill batch never generates a business opening "
            "asset/liability for a personal account."
        )
    ledger_account = _linked_ledger_account(account, using)
    if ledger_account is None:
        blocked.append(
            "LINK_PENDING: this account is not linked to the chart yet; the "
            "guided opening command links it."
        )
    if checkpoint is None and checkpoint_state is not None and checkpoint_state["is_checkpoint"]:
        checkpoint = {
            "anchor_date": checkpoint_state["closing_date"],
            "closing_balance_cents": checkpoint_state["closing_balance_cents"],
            "revision": checkpoint_state["revision"],
            "source_ref": checkpoint_state["source_ref"],
            "entry_id": checkpoint_state["entry_id"],
        }

    seen_payment_ids = set()
    for selection in selections:
        if not isinstance(selection, dict) or "payment_id" not in selection:
            blocked.append("BAD_SELECTION: a selection must name a payment_id.")
            continue
        payment_id = selection["payment_id"]
        if payment_id in seen_payment_ids:
            blocked.append(f"DUPLICATE_SELECTION: receipt {payment_id} is selected twice.")
            continue
        seen_payment_ids.add(payment_id)

        payment = ClientPayment.objects.using(using).filter(pk=payment_id).select_related(
            "destination_account", "client"
        ).first()
        if payment is None:
            blocked.append(f"UNKNOWN_SOURCE: receipt {payment_id} does not exist.")
            continue
        if payment.status != CLIENT_PAYMENT_RECEIVED:
            blocked.append(
                f"NOT_RECEIVED: receipt {payment.pk} is not a confirmed received receipt."
            )
            continue
        if payment.destination_account_id != account.pk:
            blocked.append(
                f"DESTINATION_MISMATCH: receipt {payment.pk} was received into "
                f"another account; it is not a source for this account's backfill."
            )
            continue
        if payment.received_on is None:
            blocked.append(f"NO_RECEIVED_DATE: receipt {payment.pk} has no received date.")
            continue

        components = _canonical_components(selection.get("components"))
        if components is None:
            missing.append(
                f"MISSING_COMPONENTS: receipt {payment.pk} needs an explicit "
                f"service/reimbursement/credit/advance component split; nothing "
                f"is inferred (OPEN M4-PAY-001)."
            )
            continue
        total = sum(components.values())
        if total != payment.amount_cents:
            blocked.append(
                f"COMPONENT_TOTAL: receipt {payment.pk} components sum to {total}, "
                f"not the exact receipt amount {payment.amount_cents}."
            )
            continue

        event_key = lm.derived_receipt_event_key(payment.pk)
        already_posted = (
            PostingRecord.objects.using(using).filter(event_key=event_key).exists()
        )
        if already_posted:
            blocked.append(
                f"ALREADY_POSTED: receipt {payment.pk} already stands posted under "
                f"{event_key}; a backfill batch never posts an economic event twice."
            )
            continue
        if ReceiptComponentReview.objects.using(using).filter(payment_id=payment.pk).exists():
            blocked.append(
                f"ALREADY_REVIEWED: receipt {payment.pk} already carries an accepted "
                f"component review outside a batch; correct it through the guided "
                f"posting path, not a backfill batch."
            )
            continue

        requests = lm.receipt_line_requests(
            payment,
            service_cents=components["service_cents"],
            reimbursement_cents=components["reimbursement_cents"],
            credit_cents=components["credit_cents"],
            advance_cents=components["advance_cents"],
            using=using,
        )
        requests_by_payment[payment.pk] = requests

        if payment.currency != account.currency:
            blocked.append(
                f"CURRENCY_MISMATCH: receipt {payment.pk} currency {payment.currency} "
                f"does not match account currency {account.currency}."
            )
            continue
        if checkpoint is not None and payment.received_on >= checkpoint["anchor_date"]:
            blocked.append(
                f"NOT_PRE_ANCHOR: receipt {payment.pk} dated {payment.received_on} is "
                f"on or after the anchor {checkpoint['anchor_date']}; it belongs in "
                f"the covered window, not backfill."
            )
            continue
        if ledger_account is not None:
            net = _account_net(ledger_account.code, requests)
            bridge_lines = _bridge_preview(ledger_account.code, net) if net != 0 else None
        else:
            bridge_lines = None

        items.append(
            {
                "payment_id": payment.pk,
                "event_key": event_key,
                "economic_date": payment.received_on,
                "amount_cents": payment.amount_cents,
                "currency": payment.currency,
                "components": components,
                "source": _source_evidence(payment, using=using),
                "lines": _preview_lines(requests),
                "bridge": (
                    None
                    if bridge_lines is None
                    else {
                        "economic_date": checkpoint["anchor_date"],
                        "lines": bridge_lines,
                    }
                ),
            }
        )

    signed = {
        "account_id": account.pk,
        "currency": account.currency,
        "account_identity": cv._source_identity(account, using=using),
        "reviewer": reviewer,
        "checkpoint": checkpoint,
        "items": [
            {
                "payment_id": item["payment_id"],
                "event_key": item["event_key"],
                "economic_date": item["economic_date"].isoformat(),
                "amount_cents": item["amount_cents"],
                "currency": item["currency"],
                "components": item["components"],
                "source": item["source"],
                "lines": _signed_lines(
                    requests_by_payment.get(item["payment_id"], [])
                ),
                "bridge": (
                    None
                    if item["bridge"] is None
                    else {
                        "economic_date": item["bridge"]["economic_date"].isoformat(),
                        "lines": _signed_lines(item["bridge"]["lines"]),
                    }
                ),
            }
            for item in items
        ],
    }
    signature = _signature(signed)
    anchor_iso = checkpoint["anchor_date"].isoformat() if checkpoint else "no-anchor"
    batch_key = f"backfill-{account.pk}-{anchor_iso}-{signature[:16]}"
    return HistoricalBatchPlan(
        account_id=account.pk,
        reviewer=reviewer,
        checkpoint=checkpoint if checkpoint is not None else {},
        items=items,
        signature=signature,
        batch_key=batch_key,
        missing_facts=tuple(missing),
        blocked=tuple(blocked),
        _requests_by_payment=requests_by_payment,
    )


# --- the guided queue read ------------------------------------------------------


def historical_batch_candidates(account, *, using="default"):
    """Read-only candidate rows for the guided backfill queue.

    A candidate is a confirmed received receipt into this account dated strictly
    before its current verified anchor. Already-posted and already-reviewed
    sources are reported with their honest state rather than silently dropped, so
    the queue shows duplicate and already-posted matches (M4_EXECUTION_PLAN C3)
    instead of hiding them. An account with no verified checkpoint, or a personal
    account, reports why it has no batch to offer. Reads only: nothing is posted,
    reviewed, linked or charted here, and no component amount is inferred.
    """
    checkpoint_state = cv.current_checkpoint_state(account, using=using)
    checkpoint = (
        checkpoint_state
        if checkpoint_state is not None and checkpoint_state["is_checkpoint"]
        else None
    )
    report = {
        "checkpoint": checkpoint,
        "candidates": [],
        "blocked": (),
    }
    if checkpoint is None:
        report["blocked"] = (
            "NO_CHECKPOINT: this account has no verified opening checkpoint to "
            "back a backfill batch against.",
        )
        return report
    if account.ownership != OWNERSHIP_BUSINESS:
        report["blocked"] = (
            "PERSONAL_ACCOUNT: a personal register keeps its own checkpoint; no "
            "business backfill batch is offered for it.",
        )
        return report

    payments = (
        ClientPayment.objects.using(using)
        .filter(status=CLIENT_PAYMENT_RECEIVED, destination_account=account)
        .select_related("client", "destination_account")
        .order_by("received_on", "pk")
    )
    rows = []
    for payment in payments:
        if payment.received_on is None or payment.received_on >= checkpoint["closing_date"]:
            continue
        event_key = lm.derived_receipt_event_key(payment.pk)
        posted = PostingRecord.objects.using(using).filter(event_key=event_key).exists()
        review = (
            ReceiptComponentReview.objects.using(using)
            .filter(payment_id=payment.pk)
            .first()
        )
        missing = []
        if payment.currency != account.currency:
            missing.append("CURRENCY_MISMATCH")
        if review is None:
            missing.append("MISSING_COMPONENTS")
        if posted:
            state = "posted"
            label = "Already posted in the journal"
        elif review is not None:
            state = "reviewed_outside_batch"
            label = "Already reviewed through the guided receipt review"
        elif missing:
            state = "needs_review"
            label = "Needs your component split before it can be backfilled"
        else:
            state = "awaiting_backfill"
            label = "Awaiting a reviewed backfill batch"
        rows.append(
            {
                "payment_id": payment.pk,
                "client_name": payment.client.name,
                "amount_cents": payment.amount_cents,
                "currency": payment.currency,
                "received_on": payment.received_on,
                "reference": payment.reference,
                "event_key": event_key,
                "state": state,
                "label": label,
                "missing_facts": tuple(missing),
                "reviewed_on": review.reviewed_on if review is not None else None,
            }
        )
    report["candidates"] = rows
    return report


# --- the guided preview ---------------------------------------------------------


def preview_historical_batch(account, selections, reviewer, *, using="default"):
    """Read-only selection/preview of one reviewed backfill batch.

    Returns the ``HistoricalBatchPlan`` whose ``signature`` the guided
    confirmation must carry. It performs no write of any kind."""
    return _build_plan(account, selections, reviewer=reviewer, using=using)


# --- the signed atomic confirmation ---------------------------------------------


def _refuse(plan):
    if plan.missing_facts:
        raise HistoricalBatchUnresolved(
            "This backfill batch is unresolved: " + " | ".join(plan.missing_facts)
        )
    if plan.blocked:
        raise HistoricalBatchBlocked(
            "This backfill batch is blocked: " + " | ".join(plan.blocked)
        )


def _replay_outcome(batch, signature):
    events = [
        {
            "event_key": item.event_key,
            "entry_id": item.entry_id,
            "bridge_entry_id": item.bridge_entry_id,
        }
        for item in HistoricalBatchItem.objects.filter(batch=batch).order_by(
            "economic_date", "payment_id"
        )
    ]
    return HistoricalBatchOutcome(
        batch_key=batch.batch_key,
        batch_id=batch.pk,
        created=False,
        events=events,
        signature=signature,
    )


def _validated_replay(batch, signature, *, account, selections, reason, using="default"):
    """Recognize one confirmed batch as already standing — but only when this
    command intends exactly the reviewed facts that batch recorded.

    The durable batch row is the record of what was reviewed and posted, so an
    exact repeat must not post anything new. It is *not* a token that authorizes
    any confirmation carrying the same signature: the recorded review reason, the
    sources the batch named, and each source's current receipt and accepted-review
    facts are all compared here against what this command actually asks for. A
    confirmation that carries the old signature with a different reason, a
    different selection, or a source whose receipt or accepted review has since
    moved is refused as a conflict, and nothing new is posted."""
    stated_reason = reason.strip()
    if batch.reason != stated_reason:
        raise HistoricalBatchConflict(
            f"Batch {batch.batch_key} already stands confirmed with the review "
            f"reason {batch.reason!r}; this confirmation states {stated_reason!r}. "
            "The reason the owner gave is part of the durable reviewed fact, so a "
            "changed review reason is a different reviewed action. Nothing was "
            "posted."
        )
    if not isinstance(selections, (list, tuple)):
        raise HistoricalBatchConflict(
            "This confirmation does not name the sources the recorded batch "
            "reviewed; nothing was posted."
        )
    intended = {}
    for selection in selections:
        if not isinstance(selection, dict) or "payment_id" not in selection:
            raise HistoricalBatchConflict(
                "A selection must name a payment_id; nothing was posted."
            )
        components = _canonical_components(selection.get("components"))
        if components is None:
            raise HistoricalBatchConflict(
                f"Receipt {selection['payment_id']} was selected without the exact "
                "component amounts the recorded batch reviewed; nothing was posted."
            )
        intended[selection["payment_id"]] = components

    durable = list(
        HistoricalBatchItem.objects.using(using)
        .filter(batch=batch)
        .order_by("economic_date", "payment_id")
    )
    if set(intended) != {item.payment_id for item in durable}:
        raise HistoricalBatchConflict(
            f"Batch {batch.batch_key} stands confirmed over receipts "
            f"{sorted(item.payment_id for item in durable)}; this confirmation "
            f"selects {sorted(intended)}. A different selection of sources is a "
            "different reviewed batch. Nothing was posted."
        )
    for item in durable:
        payment = (
            ClientPayment.objects.using(using)
            .select_related("client", "destination_account")
            .filter(pk=item.payment_id)
            .first()
        )
        if (
            payment is None
            or payment.status != CLIENT_PAYMENT_RECEIVED
            or payment.destination_account_id != account.pk
            or payment.received_on != item.economic_date
            or payment.amount_cents != item.amount_cents
        ):
            raise HistoricalBatchConflict(
                f"Receipt {item.payment_id} no longer stands as the source receipt "
                f"batch {batch.batch_key} reviewed against this account. The "
                "recorded batch is unchanged history; re-preview against the "
                "current facts. Nothing was posted."
            )
        review = (
            ReceiptComponentReview.objects.using(using)
            .filter(payment_id=item.payment_id)
            .first()
        )
        components = intended[item.payment_id]
        if (
            review is None
            or review.event_key != item.event_key
            or review.service_cents != components["service_cents"]
            or review.reimbursement_cents != components["reimbursement_cents"]
            or review.credit_cents != components["credit_cents"]
            or review.advance_cents != components["advance_cents"]
        ):
            raise HistoricalBatchConflict(
                f"Receipt {item.payment_id} no longer carries the accepted "
                f"component review batch {batch.batch_key} was confirmed against. "
                "Nothing was posted."
            )
    return _replay_outcome(batch, signature)


def _review_source_identity(payment, components, requests, bridge, checkpoint, using="default"):
    """The durable reviewed source identity behind one batch source (mirrors the
    C1a review identity: every effect-determining fact plus the receipt's own
    source evidence)."""
    return {
        "payment_id": payment.pk,
        "client_id": payment.client_id,
        "receipt_amount_cents": payment.amount_cents,
        "currency": payment.currency,
        "status": payment.status,
        "received_on": payment.received_on.isoformat(),
        "request_id": payment.request_id,
        "evidence": {
            "reference": payment.reference,
            "evidence_note": payment.evidence_note,
        },
        "destination": cv._source_identity(payment.destination_account, using=using),
        "components": dict(components),
        "lines": _signed_lines(requests),
        "bridge": (
            None
            if bridge is None
            else {
                "economic_date": bridge["economic_date"].isoformat(),
                "lines": _signed_lines(bridge["lines"]),
            }
        ),
        "checkpoint": {
            "anchor_date": checkpoint["anchor_date"].isoformat(),
            "closing_balance_cents": checkpoint["closing_balance_cents"],
            "revision": checkpoint["revision"],
            "source_ref": checkpoint["source_ref"],
        },
    }


def _confirm_once(account, selections, *, reviewer, reason, expected_signature, reviewed_on, using):
    if not isinstance(reason, str) or not reason.strip():
        raise HistoricalBatchUnresolved("A backfill batch needs a reason.")
    if not isinstance(expected_signature, str) or len(expected_signature) != 64:
        raise HistoricalBatchUnresolved(
            "Confirmation requires the exact preview signature the reviewer was shown."
        )
    if reviewed_on is not None and not isinstance(reviewed_on, date):
        raise HistoricalBatchUnresolved("reviewed_on must be a date.")
    if reviewed_on is None:
        reviewed_on = date.today()
    if not isinstance(account, cv.FinancialAccount):
        raise HistoricalBatchUnresolved("account must be a FinancialAccount.")
    # Inside the command's own write transaction the account row is read fresh:
    # no durable batch fact, anchor fact or posting below trusts a caller's cached
    # ORM account (M4-005 C3 F1).
    try:
        account = cv.FinancialAccount.objects.using(using).get(pk=account.pk)
    except cv.FinancialAccount.DoesNotExist:
        raise HistoricalBatchBlocked(
            f"The tracked account {account.pk} no longer exists; nothing was posted."
        )
    reason = reason.strip()

    # An exact replay of a confirmed batch is recognized before anything else:
    # the durable batch row *is* the record that this reviewed confirmation
    # already stood. Nothing new posts, and only an exact match of the recorded
    # review reason and sources is recognized as that replay.
    existing = HistoricalBackfillBatch.objects.using(using).filter(
        account=account, review_signature=expected_signature
    ).first()
    if existing is not None:
        return _validated_replay(
            existing,
            expected_signature,
            account=account,
            selections=selections,
            reason=reason,
            using=using,
        )

    # Recompute the plan from fresh reads: a stale source, review, account,
    # anchor or checkpoint changes the recomputed signature and is refused.
    plan = _build_plan(account, selections, reviewer=reviewer, using=using)
    if plan.signature != expected_signature:
        raise HistoricalBatchConflict(
            "The preview the reviewer confirmed no longer matches the current "
            "account, checkpoint or source facts. Preview again and confirm the "
            "current plan; nothing was posted."
        )
    _refuse(plan)

    # Claim the durable batch identity first, inside a savepoint: a concurrent
    # identical confirmation loses the race and is recognized as a replay.
    try:
        with transaction.atomic(using=using):
            batch = HistoricalBackfillBatch.objects.using(using).create(
                batch_key=plan.batch_key,
                account=account,
                anchor_date=plan.checkpoint["anchor_date"],
                anchor_balance_cents=plan.checkpoint["closing_balance_cents"],
                anchor_revision=plan.checkpoint["revision"],
                anchor_source_ref=str(plan.checkpoint["source_ref"] or ""),
                currency=account.currency,
                reviewer=reviewer,
                reason=reason,
                review_signature=plan.signature,
            )
    except IntegrityError:
        winner = HistoricalBackfillBatch.objects.using(using).filter(
            account=account, review_signature=expected_signature
        ).first()
        if winner is not None:
            return _validated_replay(
                winner,
                expected_signature,
                account=account,
                selections=selections,
                reason=reason,
                using=using,
            )
        raise HistoricalBatchConflict(
            "A competing reviewed batch committed against this account while this "
            "confirmation was running; nothing was posted."
        )

    # Post through the canonical backfill command: it validates the anchor
    # against the checkpoint facts, posts each source event at revision 1 with
    # its linked opening bridge, and rolls the whole batch back on any failure.
    items = []
    payments = {}
    for item in plan.items:
        payment = ClientPayment.objects.using(using).select_related(
            "destination_account", "client"
        ).get(pk=item["payment_id"])
        payments[payment.pk] = payment
        requests = plan._requests_by_payment[payment.pk]
        resolved = lm.receipt_lines_from_requests(
            requests, destination=payment.destination_account, using=using
        )
        items.append(
            {
                "event_key": item["event_key"],
                "economic_date": item["economic_date"],
                "lines": [
                    {
                        "account_id": line.account_id,
                        "direction": line.direction,
                        "amount_cents": line.amount_cents,
                        "currency": line.currency,
                        "memo": line.memo,
                    }
                    for line in resolved
                ],
                "source_ref": {"kind": "m3_receipt", "ref": payment.pk},
                "reason": f"reviewed backfill batch {plan.batch_key}",
            }
        )
    result = cv.record_backfill_batch(
        account=account,
        anchor_date=plan.checkpoint["anchor_date"],
        batch_key=plan.batch_key,
        items=items,
        reviewer=reviewer,
        currency=account.currency,
        using=using,
    )

    # Durable per-item links and the accepted component reviews the pre-anchor
    # receipts required (C1a refuses them outside a batch; this confirmation is
    # their accepted review/posting service). Same transaction as the posting:
    # a failure here rolls the events and bridges back too.
    by_key = {event.event_key: event for event in result.events}
    for item in plan.items:
        event = by_key[item["event_key"]]
        HistoricalBatchItem.objects.using(using).create(
            batch=batch,
            payment_id=item["payment_id"],
            event_key=item["event_key"],
            economic_date=item["economic_date"],
            amount_cents=item["amount_cents"],
            entry_id=event.entry_id,
            bridge_entry_id=event.bridge_entry_id,
        )
        payment = payments[item["payment_id"]]
        requests = plan._requests_by_payment[payment.pk]
        bridge = item["bridge"]
        identity = _review_source_identity(
            payment, item["components"], requests, bridge, plan.checkpoint, using=using
        )
        record = (
            PostingRecord.objects.using(using)
            .filter(event_key=item["event_key"], revision=event.revision)
            .first()
        )
        ReceiptComponentReview.objects.using(using).create(
            payment=payment,
            client=payment.client,
            receipt_amount_cents=payment.amount_cents,
            currency=payment.currency,
            received_on=payment.received_on,
            destination_account=payment.destination_account,
            service_cents=item["components"]["service_cents"],
            reimbursement_cents=item["components"]["reimbursement_cents"],
            credit_cents=item["components"]["credit_cents"],
            advance_cents=item["components"]["advance_cents"],
            source_identity=identity,
            review_signature=_signature(identity),
            event_key=item["event_key"],
            revision=event.revision,
            posting_record=record,
            entry_id=event.entry_id,
            reviewed_by=reviewer,
            reviewed_on=reviewed_on,
            note=f"accepted through backfill batch {plan.batch_key}: {reason}",
        )

    return HistoricalBatchOutcome(
        batch_key=plan.batch_key,
        batch_id=batch.pk,
        created=result.created,
        events=[
            {
                "event_key": event.event_key,
                "entry_id": event.entry_id,
                "bridge_entry_id": event.bridge_entry_id,
            }
            for event in result.events
        ],
        signature=plan.signature,
    )


def confirm_historical_batch(
    account, selections, reviewer, reason, expected_signature, reviewed_on=None, *, using="default"
):
    """One signed atomic backfill command.

    Refuses a stale preview, unresolved or blocked facts, and a mismatched
    checkpoint before any write; posts the whole reviewed batch or nothing; and
    recognizes an exact replay of a confirmed batch without posting anything
    new. SQLite write races are retried against the committed state up to
    ``MAX_WRITE_ATTEMPTS`` times."""
    last_exc = None
    for attempt in range(1, MAX_WRITE_ATTEMPTS + 1):
        try:
            with transaction.atomic(using=using):
                return _confirm_once(
                    account,
                    selections,
                    reviewer=reviewer,
                    reason=reason,
                    expected_signature=expected_signature,
                    reviewed_on=reviewed_on,
                    using=using,
                )
        except cv.CutoverConflict as exc:
            # The canonical command already refused a stale anchor write; the
            # whole transaction rolled back.
            raise HistoricalBatchConflict(str(exc)) from exc
        except Exception as exc:
            if not db_conflicts.is_serialization_conflict(exc):
                raise
            last_exc = exc
            if attempt >= MAX_WRITE_ATTEMPTS:
                raise HistoricalBatchConflict(
                    "A competing write committed against this account's ledger "
                    "while the batch was confirming. The database refused this "
                    "write, so nothing was posted; preview again against the "
                    "current state."
                ) from exc
    raise HistoricalBatchConflict(str(last_exc))


# --- the guided source-backed correction (M4-005 C3) ----------------------------

COMPONENT_KEYS = ("service_cents", "reimbursement_cents", "credit_cents", "advance_cents")


@dataclass(frozen=True)
class HistoricalCorrectionPlan:
    """Read-only preview of one reviewed correction of a backfilled source: the
    exact journal effect the server derives from the owner-stated corrected source
    facts, the revision it would correct, and the linked bridge correction that
    keeps the verified anchor balanced — or exactly which facts block it."""

    account_id: int
    reviewer: str
    checkpoint: dict
    item: dict
    corrected: dict
    signature: str
    correction_key: str
    missing_facts: tuple
    blocked: tuple
    _requests: list = field(repr=False, default_factory=list)

    @property
    def ok(self):
        return not self.missing_facts and not self.blocked


@dataclass(frozen=True)
class HistoricalCorrectionOutcome:
    """Outcome of one confirmed correction (or its exact recognized replay)."""

    correction_key: str
    correction_id: int
    batch_key: str
    event_key: str
    previous_revision: int
    revision: int
    entry_id: int
    bridge_entry_id: int
    created: bool
    signature: str


def _canonical_evidence(evidence):
    """The corrected source evidence the owner states, or ``None`` when it was not
    stated. The bank evidence line is required: a corrected amount with no named
    evidence is unresolved, never inferred (OPEN M4-PAY-001)."""
    if not isinstance(evidence, dict):
        return None
    reference = evidence.get("reference")
    note = evidence.get("evidence_note")
    if note is not None and not isinstance(note, str):
        return None
    if not isinstance(reference, str) or not reference.strip():
        return None
    return {"reference": reference.strip(), "evidence_note": note or ""}


def _current_backfill_revision(event_key, using):
    """The revision that currently stands for one backfill event identity."""
    return (
        PostingRecord.objects.using(using)
        .filter(event_key=event_key)
        .select_related("entry")
        .order_by("-revision")
        .first()
    )


def _current_result_of(item, *, using="default"):
    """The current reviewed amounts of one backfilled source: the newest accepted
    correction if one stands, otherwise the batch's original reviewed split."""
    latest = (
        HistoricalBatchCorrection.objects.using(using)
        .filter(item=item)
        .order_by("-revision", "-pk")
        .first()
    )
    if latest is not None:
        return {
            "amount_cents": latest.amount_cents,
            "components": dict(latest.components),
            "evidence": dict(latest.evidence),
            "correction_id": latest.pk,
        }
    review = (
        ReceiptComponentReview.objects.using(using)
        .filter(payment_id=item.payment_id)
        .first()
    )
    components = None
    if review is not None:
        components = {key: getattr(review, key) for key in COMPONENT_KEYS}
    return {
        "amount_cents": item.amount_cents,
        "components": components,
        "evidence": {
            "reference": item.payment.reference,
            "evidence_note": item.payment.evidence_note,
        },
        "correction_id": None,
    }


def _source_commitments(payment, *, using="default"):
    """What this receipt's money is ALREADY committed to, read from the durable
    operational rows (M4-005 C3 F4).

    A downward correction may not quietly delete money the operational layer has
    already promised. The commitments are derived through the same helpers the
    funds use — ``reviewed_pool_drawn_cents`` for applied applications, disbursed
    refunds and pending refund intents, and ``correction_credit_spendable_cents``
    for correction credits still unspent — so the correction path and
    the application/refund path can never disagree about what a receipt holds.
    Read-only."""
    current = ClientPayment.objects.using(using).filter(pk=payment.pk).first()
    if current is None:
        return None
    consumed = int(current.consumed_cents)
    reserved = int(current.reserved_cents)
    # An unspent correction credit is a promise the ledger already made on this
    # receipt even before it is drawn; the applied/reserved parts of a credit are
    # already counted by ``consumed``/``reserved``, so nothing is counted twice.
    credit_claims = pay.correction_credit_spendable_cents(current)
    pools = {}
    for kind in (FUNDING_KIND_CREDIT, FUNDING_KIND_ADVANCE, FUNDING_KIND_DIRECT):
        pools[kind] = pay.reviewed_pool_drawn_cents(current, kind)
    return {
        "consumed_cents": consumed,
        "reserved_cents": reserved,
        "credit_claims_cents": credit_claims,
        "committed_cents": consumed + reserved + credit_claims,
        "pool_drawn_cents": pools,
    }


def _build_correction_plan(account, correction, *, reviewer, using="default"):
    """Assemble the correction preview from freshly read durable facts. Writes nothing."""
    missing = []
    blocked = []
    if not isinstance(account, cv.FinancialAccount):
        raise HistoricalBatchUnresolved("account must be a FinancialAccount.")
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise HistoricalBatchUnresolved("A correction needs a reviewer.")
    account = cv.FinancialAccount.objects.using(using).get(pk=account.pk)

    item = None
    payment = None
    checkpoint = None
    ledger_account = None
    current_record = None
    bridge_record = None
    current_result = None
    components = None
    amount = None
    evidence = None
    requests = []

    if not isinstance(correction, dict) or "payment_id" not in correction:
        blocked.append(
            "BAD_CORRECTION: a correction must name the source receipt it corrects."
        )
    else:
        item = (
            HistoricalBatchItem.objects.using(using)
            .select_related("batch", "payment", "payment__client", "entry", "bridge_entry")
            .filter(payment_id=correction["payment_id"], batch__account=account)
            .first()
        )
        if item is None:
            blocked.append(
                f"NOT_BATCH_SOURCE: receipt {correction['payment_id']} is not a source of "
                "a confirmed backfill batch on this account. Correct it through the guided "
                "path that recorded it, not through a backfill correction."
            )
        else:
            payment = (
                ClientPayment.objects.using(using)
                .select_related("client", "destination_account")
                .filter(pk=item.payment_id)
                .first()
            )
            if payment is None:
                blocked.append("SOURCE_REMOVED: the source receipt no longer exists.")

    if payment is not None and payment.status != CLIENT_PAYMENT_RECEIVED:
        blocked.append(
            f"NOT_RECEIVED: receipt {payment.pk} is not a confirmed received receipt; a "
            "reversed receipt is corrected through the guided receipt reversal path."
        )

    checkpoint_state = cv.current_checkpoint_state(account, using=using)
    if checkpoint_state is None or not checkpoint_state["is_checkpoint"]:
        blocked.append(
            "NO_CHECKPOINT: this account has no verified opening checkpoint for the "
            "correction's bridge to stay balanced against."
        )
    else:
        checkpoint = {
            "anchor_date": checkpoint_state["closing_date"],
            "closing_balance_cents": checkpoint_state["closing_balance_cents"],
            "revision": checkpoint_state["revision"],
            "source_ref": checkpoint_state["source_ref"],
            "entry_id": checkpoint_state["entry_id"],
        }
    if account.ownership != OWNERSHIP_BUSINESS:
        blocked.append(
            "PERSONAL_ACCOUNT: personal registers reconcile in their own personal "
            "register; a backfill correction never rebalances a business opening "
            "asset/liability for a personal account."
        )
    ledger_account = _linked_ledger_account(account, using)
    if ledger_account is None:
        blocked.append(
            "LINK_PENDING: this account is not linked to the chart yet; the guided "
            "opening command links it."
        )
    if item is not None:
        current_record = _current_backfill_revision(item.event_key, using)
        if current_record is None or current_record.entry is None:
            blocked.append(
                f"NOT_POSTED: {item.event_key} has no posted event revision to correct."
            )
        bridge_record = _current_backfill_revision(
            cv._bridge_event_key(item.event_key), using
        )
        current_result = _current_result_of(item, using=using)

    components = _canonical_components(
        correction.get("components") if isinstance(correction, dict) else None
    )
    if components is None:
        missing.append(
            "MISSING_COMPONENTS: a correction states the exact corrected "
            "service/reimbursement/credit/advance split; nothing is inferred "
            "(OPEN M4-PAY-001)."
        )
    raw_amount = correction.get("amount_cents") if isinstance(correction, dict) else None
    if isinstance(raw_amount, bool) or not isinstance(raw_amount, int) or raw_amount <= 0:
        blocked.append(
            "BAD_AMOUNT: the guided correction states the exact corrected source amount "
            "as a positive amount. Removing a backfilled source entirely is not offered "
            "by this path."
        )
        amount = None
    else:
        amount = raw_amount
    evidence = _canonical_evidence(
        correction.get("evidence") if isinstance(correction, dict) else None
    )
    if evidence is None:
        missing.append(
            "MISSING_EVIDENCE: a corrected source amount names the bank evidence line "
            "it was reviewed against."
        )
    if (
        amount is not None
        and components is not None
        and current_result is not None
        and amount == current_result["amount_cents"]
        and components == current_result["components"]
    ):
        blocked.append(
            "NO_CHANGE: the corrected amount and component split already stand for this "
            "source; a correction that changes nothing is not recorded."
        )
    if payment is not None and payment.currency != account.currency:
        blocked.append(
            f"CURRENCY_MISMATCH: receipt {payment.pk} currency {payment.currency} does "
            f"not match account currency {account.currency}."
        )

    # M4-005 C3 F4: a reviewed correction changes what this source IS, never what
    # has already been done with it. If the operational layer has already applied,
    # reserved, refunded or promised more than the corrected amount (or more of a
    # corrected component pool than the corrected split holds), the correction is
    # refused here — before any write — and the owner resolves the committed money
    # first. A correction never leaves a receipt applied beyond what it now is.
    commitments = None
    if payment is not None and amount is not None and not blocked:
        commitments = _source_commitments(payment, using=using)
        if commitments is None:
            blocked.append(
                "SOURCE_REMOVED: the source receipt no longer exists; nothing was changed."
            )
        else:
            committed = commitments["committed_cents"]
            if committed > amount:
                blocked.append(
                    f"COMMITTED_EXCEEDS_CORRECTION: {committed} cents of receipt "
                    f"{payment.pk} is already applied to invoices, reserved for or disbursed "
                    f"as a refund, or held as an unspent correction credit. That is more than "
                    f"the corrected amount {amount}; reverse those operations first."
                )
            if components is not None:
                corrected_pools = {
                    FUNDING_KIND_CREDIT: components["credit_cents"],
                    FUNDING_KIND_ADVANCE: components["advance_cents"],
                    FUNDING_KIND_DIRECT: (
                        components["service_cents"] + components["reimbursement_cents"]
                    ),
                }
                for kind, drawn in commitments["pool_drawn_cents"].items():
                    if drawn > corrected_pools[kind]:
                        blocked.append(
                            f"COMMITTED_POOL_EXCEEDS_CORRECTION: {drawn} cents of receipt "
                            f"{payment.pk}'s {pay.POOL_LABELS.get(kind, kind)} funds is already "
                            f"committed, which is more than the corrected split allows "
                            f"({corrected_pools[kind]})."
                        )

    if item is not None and payment is not None and components is not None and not blocked:
        requests = lm.receipt_line_requests(
            payment,
            service_cents=components["service_cents"],
            reimbursement_cents=components["reimbursement_cents"],
            credit_cents=components["credit_cents"],
            advance_cents=components["advance_cents"],
            using=using,
        )
        total = sum(components.values())
        if amount is not None and total != amount:
            blocked.append(
                f"COMPONENT_TOTAL: the corrected components sum to {total}, not the "
                f"exact corrected amount {amount}."
            )
        if requests and sum(r["amount_cents"] for r in requests if r["direction"] == JOURNAL_DIRECTION_DEBIT) != amount:
            blocked.append(
                "COMPONENT_TOTAL: the derived corrected effect does not equal the "
                "stated corrected amount."
            )

    item_facts = None
    corrected_facts = None
    if item is not None and payment is not None and current_record is not None and not blocked:
        new_net = _account_net(ledger_account.code, requests)
        item_facts = {
            "batch_id": item.batch_id,
            "batch_key": item.batch.batch_key,
            "item_id": item.pk,
            "payment_id": payment.pk,
            "event_key": item.event_key,
            "economic_date": current_record.entry.economic_date,
            "recorded_amount_cents": payment.amount_cents,
            "batch_amount_cents": item.amount_cents,
            "current_revision": current_record.revision,
            "current_entry_id": current_record.entry_id,
            "current_amount_cents": current_result["amount_cents"],
            "current_components": current_result["components"],
            "bridge_event_key": cv._bridge_event_key(item.event_key),
            "bridge_revision": bridge_record.revision if bridge_record is not None else None,
            "bridge_entry_id": bridge_record.entry_id if bridge_record is not None else None,
            "source": _source_evidence(payment, using=using),
        }
        corrected_facts = {
            "amount_cents": amount,
            "components": components,
            "evidence": evidence,
            "lines": _preview_lines(requests),
            "bridge": (
                None
                if new_net == 0
                else {
                    "economic_date": checkpoint["anchor_date"],
                    "lines": _bridge_preview(ledger_account.code, new_net),
                }
            ),
        }

    signed = {
        "account_id": account.pk,
        "currency": account.currency,
        "account_identity": cv._source_identity(account, using=using),
        "reviewer": reviewer,
        "checkpoint": (
            None
            if checkpoint is None
            else {
                "anchor_date": checkpoint["anchor_date"].isoformat(),
                "closing_balance_cents": checkpoint["closing_balance_cents"],
                "revision": checkpoint["revision"],
                "source_ref": checkpoint["source_ref"],
                "entry_id": checkpoint["entry_id"],
            }
        ),
        "item": (
            None
            if item_facts is None
            else {
                "batch_key": item_facts["batch_key"],
                "item_id": item_facts["item_id"],
                "payment_id": item_facts["payment_id"],
                "event_key": item_facts["event_key"],
                "economic_date": item_facts["economic_date"].isoformat(),
                "recorded_amount_cents": item_facts["recorded_amount_cents"],
                "batch_amount_cents": item_facts["batch_amount_cents"],
                "current_revision": item_facts["current_revision"],
                "current_entry_id": item_facts["current_entry_id"],
                "current_amount_cents": item_facts["current_amount_cents"],
                "current_components": item_facts["current_components"],
                "bridge_event_key": item_facts["bridge_event_key"],
                "bridge_revision": item_facts["bridge_revision"],
                "bridge_entry_id": item_facts["bridge_entry_id"],
                "source": item_facts["source"],
            }
        ),
        "corrected": (
            None
            if corrected_facts is None
            else {
                "amount_cents": corrected_facts["amount_cents"],
                "components": corrected_facts["components"],
                "evidence": corrected_facts["evidence"],
                "lines": _signed_lines(requests),
                "bridge": (
                    None
                    if corrected_facts["bridge"] is None
                    else {
                        "economic_date": corrected_facts["bridge"]["economic_date"].isoformat(),
                        "lines": _signed_lines(corrected_facts["bridge"]["lines"]),
                    }
                ),
            }
        ),
    }
    signature = _signature(signed)
    correction_key = (
        f"backfill-correct-{item.pk}-{signature[:16]}"
        if item is not None
        else "backfill-correct-unresolved"
    )
    return HistoricalCorrectionPlan(
        account_id=account.pk,
        reviewer=reviewer,
        checkpoint=checkpoint if checkpoint is not None else {},
        item=item_facts if item_facts is not None else {},
        corrected=corrected_facts if corrected_facts is not None else {},
        signature=signature,
        correction_key=correction_key,
        missing_facts=tuple(missing),
        blocked=tuple(blocked),
        _requests=requests,
    )


def preview_historical_batch_correction(account, correction, reviewer, *, using="default"):
    """Read-only preview of one reviewed correction of a backfilled source.

    The owner states only the corrected source facts (exact amount, exact component
    split, evidence line, reason). The event identity, the revision being corrected,
    the journal lines, the bridge correction and the anchor all come from the durable
    batch item, the accepted review and the current verified checkpoint. It performs
    no write of any kind."""
    return _build_correction_plan(account, correction, reviewer=reviewer, using=using)


def _correction_replay_of(row, signature):
    return HistoricalCorrectionOutcome(
        correction_key=row.correction_key,
        correction_id=row.pk,
        batch_key=row.batch.batch_key,
        event_key=row.event_key,
        previous_revision=row.previous_revision,
        revision=row.revision,
        entry_id=row.entry_id,
        bridge_entry_id=row.bridge_entry_id,
        created=False,
        signature=signature,
    )


def _validated_correction_replay(row, signature, *, correction, reason, using="default"):
    """Recognize a recorded correction only when this command states exactly the
    reviewed corrected facts that correction recorded (M4-005 C3 F2 for the guided
    correction seam). Changed corrected amounts, components, evidence or review
    reason are a different reviewed action and are refused."""
    stated = correction if isinstance(correction, dict) else {}
    if row.reason != reason:
        raise HistoricalBatchConflict(
            f"Correction {row.correction_key} already stands recorded with the review "
            f"reason {row.reason!r}; this confirmation states {reason!r}. The reason the "
            "owner gave is part of the durable reviewed fact. Nothing was changed."
        )
    components = _canonical_components(stated.get("components"))
    evidence = _canonical_evidence(stated.get("evidence"))
    stated_amount = stated.get("amount_cents")
    if (
        stated.get("payment_id") != row.payment_id
        or isinstance(stated_amount, bool)
        or not isinstance(stated_amount, int)
        or stated_amount != row.amount_cents
        or components is None
        or components != dict(row.components)
        or evidence is None
        or evidence != dict(row.evidence)
    ):
        raise HistoricalBatchConflict(
            f"Correction {row.correction_key} already stands recorded over receipt "
            f"{row.payment_id} with the corrected amount {row.amount_cents} and the "
            "component split and evidence it reviewed. This confirmation states "
            "different corrected source facts, which is a different reviewed action. "
            "Nothing was changed."
        )
    return _correction_replay_of(row, signature)


def _confirm_correction_once(
    account, correction, *, reviewer, reason, expected_signature, reviewed_on, using
):
    if not isinstance(reason, str) or not reason.strip():
        raise HistoricalBatchUnresolved("A correction needs a reason.")
    if not isinstance(expected_signature, str) or len(expected_signature) != 64:
        raise HistoricalBatchUnresolved(
            "Confirmation requires the exact preview signature the reviewer was shown."
        )
    if reviewed_on is not None and not isinstance(reviewed_on, date):
        raise HistoricalBatchUnresolved("reviewed_on must be a date.")
    if reviewed_on is None:
        reviewed_on = date.today()
    if not isinstance(account, cv.FinancialAccount):
        raise HistoricalBatchUnresolved("account must be a FinancialAccount.")
    try:
        account = cv.FinancialAccount.objects.using(using).get(pk=account.pk)
    except cv.FinancialAccount.DoesNotExist:
        raise HistoricalBatchBlocked(
            f"The tracked account {account.pk} no longer exists; nothing was changed."
        )
    reason = reason.strip()

    existing = (
        HistoricalBatchCorrection.objects.using(using)
        .filter(correction_signature=expected_signature, item__batch__account=account)
        .select_related("batch", "item")
        .first()
    )
    if existing is not None:
        return _validated_correction_replay(
            existing, expected_signature, correction=correction, reason=reason, using=using
        )

    plan = _build_correction_plan(account, correction, reviewer=reviewer, using=using)
    if plan.signature != expected_signature:
        raise HistoricalBatchConflict(
            "The correction preview the reviewer confirmed no longer matches the current "
            "account, checkpoint, source receipt or posting revision. Preview again and "
            "confirm the current correction; nothing was changed."
        )
    _refuse(plan)

    with transaction.atomic(using=using):
        # M4-005 C3 F4: repeat the committed-funds limit against the state this
        # transaction sees, before the first write, so a correction that would
        # leave more committed on the receipt than it now allows is refused with
        # no correction row and no ledger revision.
        _refuse_if_commitments_exceed(plan, using=using)
        # The durable correction fact claims the reviewed identity first: a
        # competing identical correction loses on this unique key and is recognized
        # as a replay of the one that committed.
        try:
            with transaction.atomic(using=using):
                row = HistoricalBatchCorrection.objects.using(using).create(
                    correction_key=plan.correction_key,
                    batch_id=plan.item["batch_id"],
                    item_id=plan.item["item_id"],
                    payment_id=plan.item["payment_id"],
                    event_key=plan.item["event_key"],
                    previous_revision=plan.item["current_revision"],
                    revision=0,
                    previous_amount_cents=plan.item["current_amount_cents"],
                    amount_cents=plan.corrected["amount_cents"],
                    components=plan.corrected["components"],
                    evidence=plan.corrected["evidence"],
                    reviewed_facts={
                        "account": cv._source_identity(account, using=using),
                        "checkpoint": {
                            "anchor_date": plan.checkpoint["anchor_date"].isoformat(),
                            "closing_balance_cents": plan.checkpoint["closing_balance_cents"],
                            "revision": plan.checkpoint["revision"],
                            "source_ref": plan.checkpoint["source_ref"],
                        },
                        "original_batch_key": plan.item["batch_key"],
                        "original_event_key": plan.item["event_key"],
                        "original_economic_date": plan.item["economic_date"].isoformat(),
                        "recorded_receipt_amount_cents": plan.item["recorded_amount_cents"],
                        "batch_reviewed_amount_cents": plan.item["batch_amount_cents"],
                        "previous_amount_cents": plan.item["current_amount_cents"],
                        "previous_components": plan.item["current_components"],
                        "source": plan.item["source"],
                        "corrected": {
                            "amount_cents": plan.corrected["amount_cents"],
                            "components": plan.corrected["components"],
                            "evidence": plan.corrected["evidence"],
                            "lines": plan.corrected["lines"],
                            "bridge": (
                                None
                                if plan.corrected["bridge"] is None
                                else {
                                    "economic_date": plan.corrected["bridge"][
                                        "economic_date"
                                    ].isoformat(),
                                    "lines": plan.corrected["bridge"]["lines"],
                                }
                            ),
                        },
                        "reviewed_by": reviewer,
                        "reviewed_on": reviewed_on.isoformat(),
                    },
                    correction_signature=plan.signature,
                    reviewer=reviewer,
                    reason=reason,
                    reviewed_on=reviewed_on,
                )
        except IntegrityError:
            winner = (
                HistoricalBatchCorrection.objects.using(using)
                .filter(correction_signature=expected_signature, item__batch__account=account)
                .select_related("batch", "item")
                .first()
            )
            if winner is not None:
                return _validated_correction_replay(
                    winner, expected_signature, correction=correction, reason=reason, using=using
                )
            raise HistoricalBatchConflict(
                "A competing reviewed correction committed against this source while this "
                "confirmation was running; nothing was changed."
            )

        # The corrected effect is derived from the reviewed corrected source facts
        # through the same mapping the batch used, and corrected through the canonical
        # backfill correction command: the event revision and its linked bridge move
        # together, or nothing does.
        payment = (
            ClientPayment.objects.using(using)
            .select_related("client", "destination_account")
            .get(pk=plan.item["payment_id"])
        )
        resolved = lm.receipt_lines_from_requests(
            plan._requests, destination=payment.destination_account, using=using
        )
        cv.correct_backfill_event(
            account=account,
            item_event_key=plan.item["event_key"],
            target_revision=plan.item["current_revision"],
            replacement_lines=[
                {
                    "account_id": line.account_id,
                    "direction": line.direction,
                    "amount_cents": line.amount_cents,
                    "currency": line.currency,
                    "memo": line.memo,
                }
                for line in resolved
            ],
            reviewer=reviewer,
            reason=reason,
            anchor_date=plan.checkpoint["anchor_date"],
            currency=account.currency,
            using=using,
        )

        after = _current_backfill_revision(plan.item["event_key"], using)
        bridge_after = _current_backfill_revision(
            cv._bridge_event_key(plan.item["event_key"]), using
        )
        if after is None or after.entry is None:
            raise HistoricalBatchConflict(
                "The corrected event revision is not visible after the correction; "
                "nothing was left recorded."
            )
        row.revision = after.revision
        row.entry_id = after.entry_id
        row.posting_record_id = after.pk
        row.bridge_entry_id = bridge_after.entry_id if bridge_after is not None else None
        row.save(
            using=using,
            update_fields=["revision", "entry_id", "posting_record_id", "bridge_entry_id"],
        )

    return HistoricalCorrectionOutcome(
        correction_key=plan.correction_key,
        correction_id=row.pk,
        batch_key=plan.item["batch_key"],
        event_key=plan.item["event_key"],
        previous_revision=plan.item["current_revision"],
        revision=after.revision,
        entry_id=after.entry_id,
        bridge_entry_id=bridge_after.entry_id if bridge_after is not None else None,
        created=True,
        signature=plan.signature,
    )


def _refuse_if_commitments_exceed(plan, *, using="default"):
    """Atomic repeat of the committed-funds limit against the state this
    transaction actually sees (M4-005 C3 F4).

    The preview already refused an over-committed correction, but an application
    or refund can commit between the preview and this confirmation. Repeating the
    same derivation here means a correction is refused atomically — no correction
    row, no ledger revision, no partial state — rather than landing on a receipt
    whose funds are already promised elsewhere."""
    amount = plan.corrected["amount_cents"]
    components = plan.corrected["components"]
    payment = (
        ClientPayment.objects.using(using).filter(pk=plan.item["payment_id"]).first()
    )
    if payment is None:
        raise HistoricalBatchBlocked(
            "The source receipt no longer exists; the correction was refused and nothing "
            "was changed."
        )
    commitments = _source_commitments(payment, using=using)
    if commitments is None:
        raise HistoricalBatchBlocked(
            "The source receipt no longer exists; the correction was refused and nothing "
            "was changed."
        )
    if commitments["committed_cents"] > amount:
        raise HistoricalBatchBlocked(
            f"COMMITTED_EXCEEDS_CORRECTION: ${commitments['committed_cents'] / 100:.2f} of "
            f"this receipt is already applied to invoices, reserved for or paid out as a "
            f"refund, or held as an unspent correction credit — committed while this "
            f"correction was being previewed and confirmed. That is more than the corrected "
            f"amount (${amount / 100:.2f}). Reverse those operations first; the correction "
            "was refused and nothing was changed."
        )
    corrected_pools = {
        FUNDING_KIND_CREDIT: components["credit_cents"],
        FUNDING_KIND_ADVANCE: components["advance_cents"],
        FUNDING_KIND_DIRECT: components["service_cents"] + components["reimbursement_cents"],
    }
    for kind, drawn in commitments["pool_drawn_cents"].items():
        if drawn > corrected_pools[kind]:
            raise HistoricalBatchBlocked(
                f"COMMITTED_POOL_EXCEEDS_CORRECTION: ${drawn / 100:.2f} of this receipt's "
                f"{pay.POOL_LABELS.get(kind, kind)} funds is already committed, which is more "
                f"than the corrected split allows (${corrected_pools[kind] / 100:.2f}). "
                "Reverse those operations first; the correction was refused and nothing was "
                "changed."
            )


def confirm_historical_batch_correction(
    account, correction, reviewer, reason, expected_signature, reviewed_on=None, *, using="default"
):
    """One signed atomic correction command.

    Refuses a stale preview, unresolved or blocked corrected facts, and a posting
    revision or checkpoint that moved since the preview, before any write; corrects
    the event and its linked bridge together with the durable correction fact, or
    changes nothing; and recognizes an exact replay of a recorded correction
    without changing anything. SQLite write races are retried against the committed
    state up to ``MAX_WRITE_ATTEMPTS`` times."""
    last_exc = None
    for attempt in range(1, MAX_WRITE_ATTEMPTS + 1):
        try:
            return _confirm_correction_once(
                account,
                correction,
                reviewer=reviewer,
                reason=reason,
                expected_signature=expected_signature,
                reviewed_on=reviewed_on,
                using=using,
            )
        except cv.CutoverConflict as exc:
            raise HistoricalBatchConflict(str(exc)) from exc
        except corrections.LedgerCorrectionConflict as exc:
            raise HistoricalBatchConflict(str(exc)) from exc
        except cv.CutoverBlocked as exc:
            raise HistoricalBatchBlocked(str(exc)) from exc
        except corrections.LedgerCorrectionBlocked as exc:
            raise HistoricalBatchBlocked(str(exc)) from exc
        except Exception as exc:
            if not db_conflicts.is_serialization_conflict(exc):
                raise
            last_exc = exc
            if attempt >= MAX_WRITE_ATTEMPTS:
                raise HistoricalBatchConflict(
                    "A competing write committed against this account's ledger while the "
                    "correction was confirming. The database refused this write, so nothing "
                    "was changed; preview again against the current state."
                ) from exc
    raise HistoricalBatchConflict(str(last_exc))


def historical_batch_backfill_history(account, *, using="default"):
    """Read-only current result and correction history of this account's backfilled
    sources (M4-005 C3, extended by the M6-004 reviewed historical expenses).

    Each confirmed batch source is reported with the amounts the batch originally
    reviewed, the amounts that currently stand after any accepted correction, the
    posting chain identity, and its durable correction history. Read-only: nothing
    posts, corrects or charts here.

    Every row carries a ``kind`` marker. A ``receipt`` row is a ``HistoricalBatchItem``
    and keeps exactly the keys the guided payment correction consumes, in the same
    order it always used. An ``expense`` row is the durable ``HistoricalExpenseBatchItem``
    an M6-004 confirmation wrote: it names the original reviewed split, the expense category,
    the register movement and capture the event was derived from, and the bridge entry that
    keeps the anchor balanced, and it has no ``ClientPayment`` — so its
    ``payment_id`` is ``None`` and the payment-keyed correction is never offered over
    it. The row also names what the batch originally reviewed, the classification,
    exact split and expense category that currently stand, and the durable
    ``HistoricalExpenseCorrection`` ancestry recorded against the item, oldest first
    (M6-004 correction slice). Rows are ordered by economic date; sources recorded on
    the same date keep the order each read model produced.
    """
    rows = _receipt_backfill_history(account, using)
    rows.extend(_expense_backfill_history(account, using))
    rows.sort(key=lambda row: row["economic_date"])
    return rows


def _receipt_backfill_history(account, using):
    """One row per durable receipt item this account's confirmed batches recorded."""
    items = (
        HistoricalBatchItem.objects.using(using)
        .filter(batch__account=account)
        .select_related("batch", "payment", "payment__client", "entry", "bridge_entry")
        .order_by("economic_date", "payment_id")
    )
    rows = []
    for item in items:
        current = _current_result_of(item, using=using)
        record = _current_backfill_revision(item.event_key, using)
        corrections_ = list(
            HistoricalBatchCorrection.objects.using(using)
            .filter(item=item)
            .order_by("revision", "pk")
        )
        rows.append(
            {
                "kind": "receipt",
                "batch_key": item.batch.batch_key,
                "payment_id": item.payment_id,
                "client_name": item.payment.client.name if item.payment_id else "",
                "event_key": item.event_key,
                "economic_date": item.economic_date,
                "recorded_amount_cents": item.payment.amount_cents if item.payment_id else None,
                "batch_amount_cents": item.amount_cents,
                "current_amount_cents": current["amount_cents"],
                "current_components": current["components"],
                "current_evidence": current["evidence"],
                "revision": record.revision if record is not None else None,
                "entry_id": record.entry_id if record is not None else None,
                "corrected": current["correction_id"] is not None,
                "corrections": corrections_,
            }
        )
    return rows


def _expense_backfill_history(account, using):
    """One row per durable historical-expense item this account's confirmed batches
    posted (M6-004). Read-only, and it reports only recorded facts: what the batch
    originally reviewed, the classification, exact split and expense category that
    currently stand — the newest durable ``HistoricalExpenseCorrection`` if one
    stands, otherwise the batch's accepted review — the posting and bridge revisions
    that carry them, and the immutable correction ancestry recorded against the
    item, oldest first. The original batch item, its review and its original posting
    stay exactly as they were; a correction is appended history, never a rewrite."""
    items = (
        HistoricalExpenseBatchItem.objects.using(using)
        .filter(batch__account=account)
        .select_related("batch", "movement", "expense_review", "expense_review__capture",
                        "expense_review__expense_ledger", "entry", "bridge_entry")
        .order_by("economic_date", "id")
    )
    rows = []
    for item in items:
        review = item.expense_review
        record = _current_backfill_revision(item.event_key, using)
        bridge_record = _current_backfill_revision(
            cv._bridge_event_key(item.event_key), using)
        corrections_ = list(
            HistoricalExpenseCorrection.objects.using(using)
            .filter(item=item)
            .select_related("expense_ledger", "previous_expense_ledger")
            .order_by("revision", "pk")
        )
        current = corrections_[-1] if corrections_ else None
        current_ledger = current.expense_ledger if current is not None else review.expense_ledger
        rows.append(
            {
                "kind": "expense",
                "item_id": item.pk,
                "batch_key": item.batch.batch_key,
                "payment_id": None,
                "client_name": "",
                "event_key": item.event_key,
                "economic_date": item.economic_date,
                "recorded_amount_cents": item.amount_cents,
                "batch_amount_cents": item.amount_cents,
                "current_amount_cents": item.amount_cents,
                "current_components": None,
                "current_evidence": {
                    "reference": review.capture.capture_token,
                    "evidence_note": f"reviewed by {review.reviewed_by}",
                },
                "revision": record.revision if record is not None else None,
                "entry_id": record.entry_id if record is not None else None,
                "corrected": current is not None,
                "corrections": corrections_,
                "movement_id": item.movement_id,
                "capture_token": review.capture.capture_token,
                "classification": (current.classification if current is not None
                                   else review.classification),
                "business_cents": (current.business_cents if current is not None
                                   else review.business_cents),
                "personal_cents": (current.personal_cents if current is not None
                                   else review.personal_cents),
                "expense_ledger_id": current_ledger.pk if current_ledger is not None else None,
                "expense_ledger_code": current_ledger.code if current_ledger is not None else None,
                "reviewed_by": (current.reviewer if current is not None
                                else review.reviewed_by),
                "original_classification": review.classification,
                "original_business_cents": review.business_cents,
                "original_personal_cents": review.personal_cents,
                "original_expense_ledger_id": review.expense_ledger_id,
                "original_expense_ledger_code": (review.expense_ledger.code
                                                 if review.expense_ledger_id else None),
                "original_reviewed_by": review.reviewed_by,
                "bridge_entry_id": (bridge_record.entry_id
                                    if bridge_record is not None else item.bridge_entry_id),
                "recorded_bridge_entry_id": item.bridge_entry_id,
                "statement_refs": sorted(
                    link.ref for link in
                    EvidenceLink.objects.using(using).filter(
                        posting_record=record, kind="csv_row")
                ) if record is not None else [],
            }
        )
    return rows
