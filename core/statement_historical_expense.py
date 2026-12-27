"""M6-004 (bounded slice): review one pre-anchor register expense and post it through
the reviewed historical bridge, atomically.

Controlling contracts: ``M6_004_TICKET.md`` ("Route eligible pre-anchor business events
through the M4 historical batch with exact dates and bridge preview"; closing note: "The
existing guided ``historical_batch`` command selects reviewed receipts. Its lower-level
``ledger_cutover.record_backfill_batch`` service preserves a business checkpoint and
writes a bridge when needed. Reuse the guided receipt path for that case. Before
supporting another pre-anchor event, verify that its domain review, canonical event,
bridge preview and confirmation stay in the same write boundary. Never send a pre-anchor
expense through the normal M5 forward review or use browser-supplied journal lines"),
``M5_M6_HANDOFF.md`` §§2-7, ``M0_ACCOUNTING_CONTRACT.md`` ("Two scopes, one source
event", posting rows 21-22), ``M0_POSTING_RULES.md`` rules 2-4, and
``M0_CUTOVER_CONTRACT.md`` (registers, checkpoints, backfill, bridges, Coverage).

What this seam owns
-------------------
The forward slice (``core.statement_classification``) refuses a business-funded movement
dated on or before its account's verified opening checkpoint: a new ordinary posting
would land inside the already-verified window. That refusal routes here. This seam is the
reviewed historical route for exactly one such movement — the expense analogue of the
guided receipt backfill in ``core.historical_batch``, which selects confirmed M3 receipts
and cannot select an expense (``HistoricalBatchItem`` is keyed to a ``ClientPayment``).

A verified statement closing balance covers the statement through its closing date, and the
next forward period starts the following day (``DECISIONS.md`` DEC-M6-ANCHOR-001, LOCKED).
So a movement dated *exactly on* the checkpoint's closing date belongs behind the anchor only
as far as the owner's reviewed decision says it does: when it was evidenced as already
included in that verified closing position, this seam posts it at the anchor date with its own
balance-only bridge at that same date, which leaves the checkpoint's verified closing balance
exactly what it was. Inclusion is never inferred from the date alone. A same-date movement
without that reviewed decision stays in Needs Review: the preview records the question
(``closing_balance_review``) and issues the acknowledgement that answers it
(``closing_balance_acknowledgement``), and the confirmation refuses without
``closing_balance_ack``.

That question is asked only of a row the statement itself dates on or before the closing date.
When the reviewed purchase date equals the anchor but ``movement.statement_date`` is *after* it,
a closing balance recorded at the anchor cannot already have contained a row this statement dates
later, so the mapped CSV date is not evidence for the earlier position: the historical
confirmation is withheld as ``HistoricalExpenseNotHistorical``, whatever acknowledgement a caller
supplies, and the row stays in Needs Review until the owner establishes which verified statement
this purchase belongs to.

``prepare_historical_expense_review(movement_id, *, classification, business_cents,
personal_cents, expense_ledger_id, capture_date, vendor, description, business_purpose,
reviewer)``
    Read-only in every sense. It reports exactly what one confirmation would do: the
    reviewed split in integer cents, the funding account the movement itself names, the
    event's journal lines (built by the same pure builder the accepted M5 review confirms
    from, ``ledger_mapping.expense_purchase_lines``), the linked balance-only opening
    bridge at the anchor date that keeps the verified checkpoint balance unchanged, the
    account's current checkpoint and overlapping reconciliation rows, every existing-event
    candidate and supported transfer pairing this movement could instead resolve to, and a
    signature binding all of it. Every reason this movement cannot take this route — it is
    not a spending row, it is not business-funded, its date is after the anchor, no verified
    checkpoint exists, a reconciliation range is formally locked, the category is unusable,
    the movement or the event is already claimed — is collected in ``blocked`` with its own
    reason, so the owner reads the competing possibilities instead of this slice guessing
    past them. It writes nothing: no capture, no review, no posting, no bridge, no batch,
    no claim, and no chart row.

``confirm_historical_expense(movement_id, ..., request_id, actor, reason,
expected_signature, reviewed_candidates_ack=None, closing_balance_ack=None)``
    One signed atomic command in the guided-backfill shape. It re-reads every
    effect-determining fact, recomputes the plan, and refuses a stale or mismatched preview
    before any write. A movement dated exactly on the checkpoint's closing date is confirmed
    only with ``closing_balance_ack``, the acknowledgement of the closing-balance question
    this preview issued. Then, inside one transaction and in this order, it claims the durable
    reviewed batch row (``HistoricalBackfillBatch``, the same record the guided receipt
    batches write), reserves or reuses the movement's one register-derived expense capture,
    posts the canonical event at its original date plus its opening bridge through the
    canonical ``ledger_cutover.record_backfill_batch`` command, writes the accepted
    ``ExpenseReview`` row the pre-anchor capture requires (this confirmation *is* that
    capture's accepted review service — ``expense_review`` refuses pre-anchor dates by
    design, exactly as the accepted receipt review refuses pre-anchor receipts), claims the
    movement's one ``StatementMovementResolution``, attaches every accepted
    statement source row, plus the reviewed batch's own key under ``EVENT_SOURCE_KIND``,
    to the exact posting revision through ``posting.link_evidence``, so the durable event
    explains its own route, records the durable batch item row (``HistoricalExpenseBatchItem``)
    naming the movement, the review, the event identity and both journal entries this batch
    posted, and moves every reconciled period the event date or the bridge date lands on to
    Needs Recheck while preserving its prior review and recording one ``PeriodImpact`` per
    posting through the accepted ``ledger_corrections`` helpers.
    A late failure rolls the whole unit back: no partial event, bridge, review, capture,
    claim, evidence link, batch item, period mark or PeriodImpact survives. An exact replay
    of a confirmed request is recognized from its recorded claim, and an exact repeat of a
    confirmed signature recognizes the stored batch and posts nothing new; neither replay
    writes a second item row or a second period consequence. The stored-batch replay is
    answered only by a request that reproduces the recorded claim's own request digest — the
    reviewed facts, actor, reason and both acknowledgement values this request supplies,
    digested beside the claim's request id rather than the new one — so a cross-request
    replay that omits the acknowledgement that confirmation carried, carries a different one,
    or changes the actor or the reviewed facts is refused toward the recorded claim instead
    of being reported as its replay.

Nothing here is browser-controlled: the event key, revision, journal lines, bridge lines,
anchor date, anchor balance and anchor revision are derived from the register movement and
the canonical checkpoint state, never supplied by a caller. Money is integer cents. The
forward M5 review path (``statement_classification.confirm_classification`` /
``expense_review.confirm_expense_review``) is never used for a pre-anchor movement, and no
journal line is ever accepted from a caller.

What is still OPEN here (unchanged from the ticket and ``M6_ROADMAP``): mileage posting,
unknown client-payment purpose, unresolved historical attribution for a movement whose
date or vendor cannot be established, categories the accepted chart does not carry,
M4-PERIOD-001 locked-period adjustment (a formally locked range is refused here, never
adjusted), institution candidate windows and transfer pairing thresholds, and a reviewed
correction command for an expense-sourced batch item (``HistoricalBatchCorrection`` is
payment-keyed; the durable expense item row exists, but correcting a reviewed historical
expense is not offered yet — the recorded item, review and posting chain stand as
inspected history, and the M5 forward correction path refuses pre-anchor expenses by
design). A movement whose facts do not fit this shape stays in Needs Review with the
blocking reason named here.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from datetime import date

from django.db import IntegrityError, OperationalError, transaction

from . import (
    db_conflicts,
    expenses,
    ledger_corrections as corrections,
    ledger_cutover as cv,
    ledger_mapping as lm,
    posting,
    statement_classification as forward,
)
from .models import (
    EXPENSE_REVIEW_REVIEWED,
    EvidenceLink,
    ExpenseCapture,
    ExpenseReview,
    HistoricalBackfillBatch,
    HistoricalExpenseBatchItem,
    JOURNAL_DIRECTION_CREDIT,
    JOURNAL_DIRECTION_DEBIT,
    MOVEMENT_RESOLUTION_CLASSIFIED,
    MOVEMENT_RESOLUTION_EXISTING,
    MOVEMENT_RESOLUTION_TRANSFER,
    OWNERSHIP_BUSINESS,
    PostingRecord,
    RECONCILIATION_LOCKED,
    RESOLUTION_SIDE_SINGLE,
    StatementMovementResolution,
    StatementReconciliation,
)
from .statement_match_candidates import find_existing_candidates

DIGEST_LENGTH = forward.DIGEST_LENGTH
MAX_ATTEMPTS = forward.MAX_ATTEMPTS
RETRY_BACKOFF_SECONDS = forward.RETRY_BACKOFF_SECONDS
RETRY_BACKOFF_MAX_SECONDS = forward.RETRY_BACKOFF_MAX_SECONDS

#: The same register-derived capture identity the forward slice uses: one movement has one
#: expense capture, whichever reviewed route confirms it. A movement routed here after a
#: forward refusal reuses that capture instead of minting a second one.
CAPTURE_TOKEN_PREFIX = forward.CAPTURE_TOKEN_PREFIX
PERSONAL_PURPOSE_TEXT = forward.PERSONAL_PURPOSE_TEXT
HISTORICAL_ROUTE_NOTE = forward.HISTORICAL_ROUTE_NOTE
ACKNOWLEDGEMENT_KIND = forward.ACKNOWLEDGEMENT_KIND

#: Names this seam's durable rows: the expense review's note, and the review-row token
#: reserved for the capture's historical route. Recorded facts, never inferred ones.
REVIEW_ROUTE_LABEL = "m6-004-historical-expense"
REVIEW_TOKEN_PREFIX = "m6-004-historical-review"

#: The durable source identity this seam's canonical event names, alongside every
#: accepted statement row attached through ``posting.link_evidence``.
EVENT_SOURCE_KIND = "historical_expense_review"

#: The reviewed decision DEC-M6-ANCHOR-001 asks for when a movement is dated exactly on the
#: date a verified statement closing balance closes: was this activity already included in
#: that verified closing position? ``CLOSING_BALANCE_ACK_KIND`` names the acknowledgement that
#: answers it, bound to the exact preview and checkpoint facts the owner read;
#: ``CLOSING_BALANCE_EVIDENCE_KIND`` names that decision on the durable posting's evidence so
#: the event explains why a checkpoint-date posting was allowed at all.
CLOSING_BALANCE_ACK_KIND = "m6-004-closing-balance-inclusion"
CLOSING_BALANCE_EVIDENCE_KIND = "closing_balance_inclusion"

#: The PeriodImpact strategies this seam records: one for the historical event it
#: posted, one for the opening bridge that keeps the verified anchor balanced.
#: (PeriodImpact.strategy is 24 characters wide; these names fit it.)
IMPACT_STRATEGY = "historical_expense"
BRIDGE_IMPACT_STRATEGY = "historical_bridge"

#: The database alias the accepted M4 period helpers write through, same as this seam.
PERIOD_DB_ALIAS = "default"

RESOLUTION_TABLE = forward.RESOLUTION_TABLE
REQUEST_CLAIM_COLUMNS = forward.REQUEST_CLAIM_COLUMNS
EVENT_SIDE_COLUMNS = forward.EVENT_SIDE_COLUMNS


class HistoricalExpenseError(Exception):
    """Base for every pre-anchor historical-expense refusal in this seam."""


class HistoricalExpenseRequestError(HistoricalExpenseError):
    """The request is malformed: a classification this seam cannot record, a split that
    does not add up, a missing purpose or category, an unusable date, or a confirmation
    without its signature."""


class HistoricalExpenseMovementMissing(HistoricalExpenseError):
    """No register movement has that id."""


class HistoricalExpenseNotExpense(HistoricalExpenseError):
    """This movement is not a spending movement in its own account: a deposit, a card
    payment, or a verified zero. It belongs to the receipt, refund or transfer paths."""


class HistoricalExpenseNotHistorical(HistoricalExpenseError):
    """This movement does not belong on the historical route: its funding is not a
    business-owned tracked account, or its reviewed date is after a verified opening
    checkpoint, which belongs on the forward review path. A date exactly on the checkpoint's
    closing date is not refused here: a verified statement closing balance covers the
    statement through its closing date (DEC-M6-ANCHOR-001), so that movement is historical
    only once the owner has reviewed it as included in that verified closing position, and
    without that decision it stays in Needs Review. It is refused here when the register row's
    own statement date is after that closing date: the mapped purchase date is then not
    evidence for a position this statement dates later, so no reviewed acknowledgement can
    make the movement historical."""


class HistoricalExpenseBlocked(HistoricalExpenseError):
    """A reviewed fact stands that blocks this route: no verified checkpoint, no chart
    link, a formally locked reconciliation range, an unusable category or funding the chart
    does not map, or the movement or event is already claimed."""


class HistoricalExpenseCaptureConflict(HistoricalExpenseError):
    """A capture or review already recorded from this register row describes a different
    purchase than the one being confirmed."""


class HistoricalExpenseCompetingResolution(HistoricalExpenseError):
    """A compatible recorded event or a supported transfer pairing competes with this new
    historical event, and this request carries no acknowledgement of it."""


class HistoricalExpenseReviewRequired(HistoricalExpenseCompetingResolution):
    """This movement has eligible candidates the owner has not acknowledged. Nothing is
    posted and no candidate is dismissed."""


class HistoricalExpenseClosingBalanceReviewRequired(HistoricalExpenseError):
    """This movement is dated exactly on the date a verified statement closing balance
    closes, and no reviewed decision says whether it was already included in that verified
    closing position. Inclusion is never inferred from the date (DEC-M6-ANCHOR-001), so
    nothing is posted and the row stays in Needs Review."""


class HistoricalExpenseStalePreview(HistoricalExpenseError):
    """The movement, its checkpoint, its candidates, its closing-balance acknowledgement,
    its claims or its source rows no longer match the signature the owner reviewed."""


class HistoricalExpenseReplayConflict(HistoricalExpenseError):
    """This request id already confirmed something else."""


class HistoricalExpenseConflict(HistoricalExpenseError):
    """A competing reviewed batch or ledger write committed against this account while
    this confirmation was running."""


class HistoricalExpenseRace(HistoricalExpenseError):
    """Concurrent writes kept refusing this unit of work; nothing was written."""


@dataclass(frozen=True)
class HistoricalExpensePlan:
    """Read-only preview: exactly what one confirmation would post, or exactly which
    facts block it."""

    movement_id: int
    account_id: int
    account_name: str
    account_type: str
    ownership: str
    reviewer: str
    statement_date: str
    signed_cents: int
    gross_cents: int
    currency: str
    capture_token: str
    capture_date: str
    vendor: str
    description: str
    business_purpose: str
    classification: str
    business_cents: int
    personal_cents: int
    expense_ledger_code: str | None
    funding_ledger_code: str | None
    checkpoint: dict | None
    bridge: dict | None
    reconciliations: tuple
    lines: tuple
    candidates: tuple
    transfer_candidates: tuple
    blocked: tuple
    review_required: tuple
    closing_balance_review: dict | None
    closing_balance_acknowledgement: str
    claims: dict
    source_rows: tuple
    notes: tuple
    candidates_digest: str
    candidates_acknowledgement: str
    signature: str
    batch_key: str

    @property
    def ok(self):
        """True when this preview can be confirmed exactly as it stands.

        A pending closing-balance decision (a movement dated on the checkpoint's closing
        date) and unacknowledged candidates both need an explicit reviewed answer first, so
        neither reports as ready.
        """
        return (not self.blocked and not self.review_required
                and self.closing_balance_review is None)

    def as_dict(self) -> dict:
        return {
            "movement_id": self.movement_id, "account_id": self.account_id,
            "account_name": self.account_name, "account_type": self.account_type,
            "ownership": self.ownership, "reviewer": self.reviewer,
            "statement_date": self.statement_date, "signed_cents": self.signed_cents,
            "gross_cents": self.gross_cents, "currency": self.currency,
            "capture_token": self.capture_token, "capture_date": self.capture_date,
            "vendor": self.vendor, "description": self.description,
            "business_purpose": self.business_purpose,
            "classification": self.classification,
            "business_cents": self.business_cents,
            "personal_cents": self.personal_cents,
            "expense_ledger_code": self.expense_ledger_code,
            "funding_ledger_code": self.funding_ledger_code,
            "checkpoint": dict(self.checkpoint) if self.checkpoint else None,
            "bridge": ({"economic_date": self.bridge["economic_date"],
                        "lines": [dict(line) for line in self.bridge["lines"]]}
                       if self.bridge else None),
            "reconciliations": [dict(item) for item in self.reconciliations],
            "lines": [dict(line) for line in self.lines],
            "candidates": [dict(item) for item in self.candidates],
            "transfer_candidates": [dict(item) for item in self.transfer_candidates],
            "blocked": list(self.blocked), "review_required": list(self.review_required),
            "closing_balance_review": (dict(self.closing_balance_review)
                                       if self.closing_balance_review else None),
            "closing_balance_acknowledgement": self.closing_balance_acknowledgement,
            "claims": dict(self.claims),
            "source_rows": [dict(item) for item in self.source_rows],
            "notes": list(self.notes), "signature": self.signature,
            "batch_key": self.batch_key, "candidates_digest": self.candidates_digest,
            "candidates_acknowledgement": self.candidates_acknowledgement,
        }


@dataclass(frozen=True)
class HistoricalExpenseOutcome:
    """What one confirmation did — or, on a replay, what it already did."""

    batch_key: str
    batch_id: int
    movement_id: int
    capture_id: int
    capture_token: str
    expense_review_id: int
    resolution_id: int
    request_id: str
    event_key: str
    revision: int
    posting_record_id: int
    bridge_event_key: str | None
    bridge_entry_id: int | None
    anchor_date: str
    anchor_revision: int
    economic_date: str
    classification: str
    business_cents: int
    personal_cents: int
    reviewed_in_closing_balance: bool
    preview_signature: str
    request_digest: str
    facts_digest: str
    evidence_refs: tuple
    attached_rows: tuple
    replayed: bool

    def as_dict(self) -> dict:
        return {
            "batch_key": self.batch_key, "batch_id": self.batch_id,
            "movement_id": self.movement_id, "capture_id": self.capture_id,
            "capture_token": self.capture_token,
            "expense_review_id": self.expense_review_id,
            "resolution_id": self.resolution_id, "request_id": self.request_id,
            "event_key": self.event_key, "revision": self.revision,
            "posting_record_id": self.posting_record_id,
            "bridge_event_key": self.bridge_event_key,
            "bridge_entry_id": self.bridge_entry_id,
            "anchor_date": self.anchor_date, "anchor_revision": self.anchor_revision,
            "economic_date": self.economic_date,
            "classification": self.classification,
            "business_cents": self.business_cents,
            "personal_cents": self.personal_cents,
            "reviewed_in_closing_balance": self.reviewed_in_closing_balance,
            "preview_signature": self.preview_signature,
            "request_digest": self.request_digest, "facts_digest": self.facts_digest,
            "evidence_refs": [dict(ref) for ref in self.evidence_refs],
            "attached_rows": list(self.attached_rows), "replayed": self.replayed,
        }


# --- canonical reads ------------------------------------------------------------


def _digest(payload) -> str:
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _iso(value):
    if value is None or isinstance(value, str):
        return value
    return value.isoformat()


def _review_token(movement) -> str:
    """The reserved durable identity of *this* reviewed route for this movement.

    It is recorded in the expense review's note and digested into the review row's
    preview digest. It is not a capture token (one movement keeps one capture) and it is
    never supplied by a caller.
    """
    return f"{REVIEW_TOKEN_PREFIX}-{movement.pk}"


def _account_net(ledger_code, lines):
    net = 0
    for raw in lines:
        if raw["code"] != ledger_code:
            continue
        net += (raw["amount_cents"] if raw["direction"] == JOURNAL_DIRECTION_DEBIT
                else -raw["amount_cents"])
    return net


def _bridge_preview(ledger_code, net_movement):
    """The balance-only bridge at the anchor date, mirroring the canonical
    ``ledger_cutover._bridge_lines`` sign so the previewed bridge *is* the executed one."""
    if net_movement > 0:
        return [
            {"code": ledger_code, "direction": JOURNAL_DIRECTION_CREDIT,
             "amount_cents": net_movement},
            {"code": cv.OPENING_EQUITY_CODE, "direction": JOURNAL_DIRECTION_DEBIT,
             "amount_cents": net_movement},
        ]
    magnitude = -net_movement
    return [
        {"code": ledger_code, "direction": JOURNAL_DIRECTION_DEBIT,
         "amount_cents": magnitude},
        {"code": cv.OPENING_EQUITY_CODE, "direction": JOURNAL_DIRECTION_CREDIT,
         "amount_cents": magnitude},
    ]


def _signed_lines(lines):
    return sorted((line["code"], line["direction"], line["amount_cents"])
                  for line in lines)


def _review_facts(movement, capture, reviewed, state, plan):
    """The durable reviewed decision this confirmation records in ``ExpenseReview``.

    Mirrors the accepted M5 review's frozen facts (capture amount and currency,
    classification, exact split, funding account and its ownership at review time, the
    expense category, the canonical posting identity) and adds the historical facts this
    route is defined by: the route label, the anchor it was bridged against, and the batch
    that posted it. When the reviewed date is exactly the anchor date, it also records the
    owner's closing-balance decision (DEC-M6-ANCHOR-001) and the acknowledgement that carried
    it. ``preview_digest`` on that row is the digest of *this* block, so the durable review
    explains its own binding.
    """
    return {
        "route": REVIEW_ROUTE_LABEL,
        "review_token": _review_token(movement),
        "capture": {
            "id": capture.pk, "token": capture.capture_token,
            "date": capture.capture_date.isoformat(),
            "amount_cents": capture.amount_cents, "currency": capture.currency,
            "vendor": capture.vendor, "description": capture.description,
            "business_purpose": capture.business_purpose,
            "funding_account": capture.funding_account_id,
        },
        "classification": reviewed["classification"],
        "business_cents": reviewed["business_cents"],
        "personal_cents": reviewed["personal_cents"],
        "funding_account": capture.funding_account_id,
        "funding_ownership": capture.funding_account.ownership,
        "expense_ledger_code": (state["expense_ledger"].code
                                if state["expense_ledger"] else None),
        "no_business_posting": False,
        "lines": _signed_lines(state["lines"]),
        "checkpoint": {
            "anchor_date": _iso(plan.checkpoint["anchor_date"]),
            "closing_balance_cents": plan.checkpoint["closing_balance_cents"],
            "revision": plan.checkpoint["revision"],
            "source_ref": plan.checkpoint["source_ref"],
        },
        "bridge": (None if plan.bridge is None else {
            "economic_date": _iso(plan.bridge["economic_date"]),
            "lines": _signed_lines(plan.bridge["lines"]),
        }),
        # The reviewed decision that made a checkpoint-date posting historical at all, with
        # the acknowledgement that carried it. None for an item dated strictly before the
        # closing date, where DEC-M6-ANCHOR-001 asks no such decision.
        "closing_balance_inclusion": (None if plan.closing_balance_review is None else {
            "reviewed_in_closing_balance": True,
            "anchor_date": _iso(plan.closing_balance_review["anchor_date"]),
            "closing_balance_cents": plan.closing_balance_review["closing_balance_cents"],
            "checkpoint_revision": plan.closing_balance_review["checkpoint_revision"],
            "acknowledgement": plan.closing_balance_acknowledgement,
        }),
        "batch_key": plan.batch_key,
    }


# --- the reviewed historical state and its refusals ----------------------------


def _read_state(movement, reviewed, *, refuse=True) -> dict:
    """Read everything this historical review depends on.

    Same refuse-or-note shape as the forward slice: with ``refuse`` (the confirmation
    path) a state that cannot take this route raises its typed refusal; without it
    (the preview path) the same reasons are collected in ``blocked`` so the owner reads
    every competing possibility before anything is offered. Beyond the forward reads it
    adds the historical facts: the verified anchor, the event's net on the anchor
    account, and the balance-only bridge that offsets it at the anchor date.
    """
    account = movement.account
    gross = abs(movement.amount_cents)
    blocked: list[str] = []

    def refuse_or_note(reason, error_cls):
        if refuse:
            raise error_cls(reason)
        blocked.append(reason)

    reason = forward._spending_reason(movement)
    if reason is not None:
        refuse_or_note(reason, HistoricalExpenseNotExpense)

    total = reviewed["business_cents"] + reviewed["personal_cents"]
    if total != gross:
        raise HistoricalExpenseRequestError(
            f"the split {reviewed['business_cents']} + {reviewed['personal_cents']} cents "
            f"does not match the {gross} cents this movement records: classify the exact "
            "amount the register row itself shows, in integer cents.")

    # Pure reads first, whatever the outcome: the checkpoint and the overlapping
    # reconciliations are reported so the owner sees the same state the confirmation
    # will re-read.
    checkpoint = forward._checkpoint_state(account)
    reconciliations = forward._reconciliations(movement, reviewed)

    own_claim = StatementMovementResolution.objects.filter(movement=movement).first()
    if own_claim is not None:
        refuse_or_note(
            f"movement {movement.pk} is already resolved as {own_claim.event_key} "
            f"revision {own_claim.revision} by request {own_claim.request_id}: a movement "
            "has one current claim, so review that claim instead of routing it through "
            "the historical bridge again.",
            HistoricalExpenseBlocked)

    capture = ExpenseCapture.objects.filter(
        capture_token=forward._capture_token(movement)).first()
    event_claim = None
    if capture is not None:
        try:
            forward._check_saved_capture(capture, movement, reviewed, gross)
        except forward.StatementClassificationCaptureConflict as exc:
            raise HistoricalExpenseCaptureConflict(str(exc)) from exc
        event_claim = StatementMovementResolution.objects.filter(
            event_key=capture.derived_event_key,
            side=RESOLUTION_SIDE_SINGLE).first()
        if event_claim is not None and event_claim.movement_id != movement.pk:
            refuse_or_note(
                f"capture {capture.pk} already resolves movement "
                f"{event_claim.movement_id}, a different register movement: one expense "
                "event cannot be claimed as two movements' settlement side.",
                HistoricalExpenseBlocked)

    own_token = forward._capture_token(movement)
    candidates = find_existing_candidates(movement.pk)
    compatible = [candidate for candidate in candidates if candidate.compatible]
    # A compatible candidate naming this movement's own register-derived capture is not
    # a competing event: it is this seam's own earlier write (or its capture seen from
    # the candidate side), and confirming reuses that capture instead of minting a
    # second one. Every other compatible candidate is a real competition.
    competing = [candidate for candidate in compatible
                 if candidate.lineage.get("capture_token") != own_token]
    review_required: list[str] = []
    if competing:
        named = "; ".join(
            f"{candidate.source_label} as {candidate.event_key} revision "
            f"{candidate.revision}" for candidate in competing)
        review_required.append(
            f"movement {movement.pk} already has {len(competing)} compatible recorded "
            f"event(s) ({named}). Confirm one of them through the existing-event match "
            "instead of posting a new historical expense, or post the new event only with "
            "the reviewed-candidates acknowledgement this preview issues: one economic "
            "event posts once, so posting a second one is the owner's weighed decision, "
            f"never this seam's assumption. {len(candidates)} candidate(s) were read in "
            "total; the others are reported with their own conflicts and blockers.")

    transfers, transfer_note = forward._transfer_candidates(movement)
    if transfers:
        named = "; ".join(
            f"movement {item['movement_id']} on {item['account_name']} "
            f"({item['mapping_label']})" for item in transfers)
        review_required.append(
            f"movement {movement.pk} has an unclaimed supported transfer pairing "
            f"({named}). A transfer between tracked accounts is not income or expense: "
            "resolve the pairing through the reviewed transfer path, or take this row as "
            "a purchase only with the reviewed-candidates acknowledgement this preview "
            "issues, which records that the pairing was weighed and not taken for this "
            "movement.")

    funding_ledger = None
    expense_ledger = None
    lines: list = []
    event_lines: list = []
    bridge = None
    anchor = None
    closing_balance_review = None
    mapping_error = None
    if reason is None:
        if account.ownership != OWNERSHIP_BUSINESS:
            refuse_or_note(
                f"{account.name} is a {account.ownership}-ownership account: the reviewed "
                "historical bridge exists for a business-owned account with a verified "
                "opening checkpoint. A personally funded purchase settles against Owner "
                "Contribution and stays on the forward review path, where it belongs.",
                HistoricalExpenseNotHistorical)
        try:
            funding_ledger = forward._funding_ledger(account)
        except forward.StatementClassificationReviewBlocked as exc:
            refuse_or_note(str(exc), HistoricalExpenseBlocked)
        if checkpoint is None or not checkpoint["is_checkpoint"] \
                or checkpoint["closing_date"] is None:
            refuse_or_note(
                f"{account.name} has no verified opening checkpoint: the historical route "
                "exists to post reviewed history behind a verified anchor while keeping "
                "that anchor's balance unchanged. Record the account's opening position "
                "first; this movement stays in Needs Review until then.",
                HistoricalExpenseBlocked)
        else:
            anchor = checkpoint["closing_date"]
            if isinstance(anchor, str):
                anchor = date.fromisoformat(anchor)
            eligible = True
            if reviewed["capture_date"] > anchor:
                refuse_or_note(
                    f"{reviewed['capture_date']} is after the verified opening checkpoint "
                    f"of {account.name} (checkpoint revision {checkpoint['revision']} "
                    f"closes {anchor}): covered-window activity belongs on the forward "
                    "review path, which is where the accepted contract posts it. The "
                    "historical bridge applies only to activity dated before the anchor.",
                    HistoricalExpenseNotHistorical)
                eligible = False
            elif reviewed["capture_date"] == anchor and movement.statement_date > anchor:
                # The reviewed purchase date matches the anchor, but the register row itself is
                # dated after it. A statement closing balance covers the statement through its
                # closing date (DEC-M6-ANCHOR-001), so a closing position verified at the anchor
                # cannot already have contained a row this statement dates later: the mapped CSV
                # date is not evidence for the earlier position, and no acknowledgement can
                # supply an inclusion this row's own date contradicts. Withhold the historical
                # route rather than asking a question the register already answers, and leave the
                # row in Needs Review until the owner establishes which verified statement this
                # purchase belongs to.
                refuse_or_note(
                    f"{reviewed['capture_date']} is the date the verified opening checkpoint of "
                    f"{account.name} closes (checkpoint revision {checkpoint['revision']}), but "
                    f"this register row is itself dated {movement.statement_date}, after that "
                    "closing date. A statement closing balance covers the statement through its "
                    "closing date, so the verified closing position at the anchor cannot already "
                    "include a row this statement dates later: the mapped purchase date is not "
                    "evidence for the earlier position, and the closing-balance acknowledgement "
                    "answers a question this row's own date contradicts. Establish which verified "
                    "statement this purchase belongs to and review the row against that statement; "
                    "until then this movement stays in Needs Review.",
                    HistoricalExpenseNotHistorical)
                eligible = False
            elif reviewed["capture_date"] == anchor:
                # DEC-M6-ANCHOR-001 (LOCKED): a verified statement closing balance covers the
                # statement through its closing date, and the next forward period starts the
                # day after it. So a movement dated exactly on the closing date is behind the
                # anchor only when it is already inside that verified closing position — and
                # the date alone never says so. The preview records the question with the exact
                # checkpoint facts the owner has to weigh; the acknowledgement this preview
                # issues is what answers it, and the confirmation refuses without it. An
                # unreviewed same-date movement therefore stays in Needs Review here exactly as
                # it does today, and the forward review still refuses it because a new ordinary
                # posting dated on the closing date would move that verified balance.
                closing_balance_review = {
                    "anchor_date": anchor.isoformat(),
                    "closing_balance_cents": checkpoint["closing_balance_cents"],
                    "checkpoint_revision": checkpoint["revision"],
                    "question": (
                        f"{reviewed['capture_date']} is the date the verified opening "
                        f"checkpoint of {account.name} closes (checkpoint revision "
                        f"{checkpoint['revision']}, verified closing balance "
                        f"{checkpoint['closing_balance_cents']} cents). A statement closing "
                        "balance covers the statement through its closing date, so this "
                        "purchase is history only if it is already inside that verified "
                        "closing position. Confirm the posting with the closing-balance "
                        "acknowledgement this preview issues to record that you checked the "
                        "statement and this activity is included in its closing balance; the "
                        "event then posts at its own date with its bridge at the same date, "
                        "which leaves that verified balance exactly what it was. Without that "
                        "decision this row stays in Needs Review: inclusion is never inferred "
                        "from the date alone, and the forward review refuses this date because "
                        "an ordinary posting on it would move the verified balance."),
                }
            # A formally locked range is refused on this seam, never adjusted
            # (M4-PERIOD-001 stays OPEN): neither the event date nor the bridge date
            # may land inside one.
            seen = {item["id"] for item in reconciliations}
            for item in forward._reconciliations(movement, {"capture_date": anchor}):
                if item["id"] not in seen:
                    reconciliations.append(item)
            locked = [item for item in reconciliations
                      if item["status"] == RECONCILIATION_LOCKED]
            if locked:
                named = "; ".join(
                    f"{item['account_name']} {item['period_start']}..{item['period_end']}"
                    for item in locked)
                refuse_or_note(
                    f"{reviewed['capture_date']} or the bridge date {anchor} falls inside "
                    f"a formally locked reconciliation range ({named}). A locked period is "
                    "never mutated by a new posting or a new bridge, and locked-period "
                    "adjustment (M4-PERIOD-001) is an OPEN decision this seam does not "
                    "make. This movement stays in Needs Review.",
                    HistoricalExpenseBlocked)
                eligible = False
            if not eligible:
                return {
                    "gross_cents": gross, "blocked": blocked,
                    "review_required": review_required, "mapping_error": mapping_error,
                    "funding_ledger": funding_ledger, "expense_ledger": expense_ledger,
                    "checkpoint": checkpoint, "anchor_date": anchor, "anchor": None,
                    "closing_balance_review": closing_balance_review,
                    "reconciliations": reconciliations, "lines": [],
                    "event_lines": [], "bridge": None, "candidates": candidates,
                    "transfers": transfers,
                    "transfer_note": transfer_note, "capture": capture,
                    "movement_claim": forward._claim_facts(own_claim),
                    "event_claim": forward._claim_facts(event_claim),
                    "source_rows": forward._accepted_source_rows(movement),
                }
            try:
                expense_ledger = forward._expense_ledger(reviewed)
            except forward.StatementClassificationRequestError as exc:
                raise HistoricalExpenseRequestError(str(exc)) from exc
            try:
                built = lm.expense_purchase_lines(
                    funding_account=account,
                    expense_ledger_code=expense_ledger.code if expense_ledger else None,
                    business_cents=reviewed["business_cents"],
                    personal_cents=reviewed["personal_cents"],
                    currency=movement.currency,
                    funding_ledger_resolver=lambda _account: funding_ledger)
            except lm.MappingError as exc:
                mapping_error = str(exc)
                refuse_or_note(
                    f"the accepted expense mapping refuses this split: {exc}",
                    HistoricalExpenseBlocked)
            else:
                lines = forward._line_facts(built)
                event_lines = [
                    {"account_id": line.account_id, "direction": line.direction,
                     "amount_cents": line.amount_cents, "currency": line.currency,
                     "memo": line.memo} for line in built]
                if funding_ledger is not None and lines:
                    net = _account_net(funding_ledger.code, lines)
                    if net != 0:
                        bridge = {"economic_date": anchor.isoformat(),
                                  "lines": _bridge_preview(funding_ledger.code, net)}

    anchor_block = None
    if anchor is not None:
        anchor_block = {
            "anchor_date": anchor.isoformat(),
            "closing_balance_cents": checkpoint["closing_balance_cents"],
            "revision": checkpoint["revision"],
            "source_ref": (f"checkpoint-revision-{checkpoint['revision']}"
                           f"@{anchor.isoformat()}"),
        }

    return {
        "gross_cents": gross,
        "blocked": blocked,
        "review_required": review_required,
        "mapping_error": mapping_error,
        "funding_ledger": funding_ledger,
        "expense_ledger": expense_ledger,
        "checkpoint": checkpoint,
        "anchor_date": anchor,
        "anchor": anchor_block,
        "closing_balance_review": closing_balance_review,
        "reconciliations": reconciliations,
        "lines": lines,
        "event_lines": event_lines,
        "bridge": bridge,
        "candidates": candidates,
        "transfers": transfers,
        "transfer_note": transfer_note,
        "capture": capture,
        "movement_claim": forward._claim_facts(own_claim),
        "event_claim": forward._claim_facts(event_claim),
        "source_rows": forward._accepted_source_rows(movement),
    }


# --- the plan, its signature and its preview -----------------------------------


def _candidate_facts(candidates) -> list:
    return [
        {"kind": candidate.kind, "source_id": candidate.source_id,
         "source_label": candidate.source_label, "event_key": candidate.event_key,
         "revision": candidate.revision, "gross_cents": candidate.gross_cents,
         "signed_cents": candidate.signed_cents, "direction": candidate.direction,
         "economic_date": _iso(candidate.economic_date),
         "posting_status": candidate.posting_status,
         "compatible": candidate.compatible, "ambiguous": candidate.ambiguous,
         "conflicts": list(candidate.conflicts),
         "blockers": list(candidate.blockers), "notes": list(candidate.notes)}
        for candidate in candidates
    ]


def _claims(state) -> dict:
    return {"movement": state["movement_claim"], "event": state["event_claim"]}


def _plan_payload(movement, reviewed, state, candidates, transfers, claims) -> dict:
    """Everything the confirmation must still find unchanged when it re-derives this.

    The capture row does not exist at preview time, so what is bound here is the exact
    fact set its identity and posting are derived from: the register-derived capture
    identity, the reviewed split, the funding account the movement itself names, the
    expense category, the event lines, the verified anchor facts, and the bridge that
    offsets the event against Opening Equity at the anchor date. The event key itself is
    derived from the capture this identity creates, never supplied by a caller.
    """
    payload = {
        "route": REVIEW_ROUTE_LABEL,
        "reviewer": reviewed["reviewer"],
        "movement": {
            "id": movement.pk, "account": movement.account_id,
            "account_type": movement.account.account_type,
            "ownership": movement.account.ownership,
            "statement_date": movement.statement_date.isoformat(),
            "signed_cents": movement.amount_cents, "currency": movement.currency,
            "original_row": movement.original_row_id,
        },
        "resolution": {"kind": MOVEMENT_RESOLUTION_CLASSIFIED,
                       "side": RESOLUTION_SIDE_SINGLE,
                       "origin": "new historical expense event"},
        "capture": {
            "token": forward._capture_token(movement),
            "date": reviewed["capture_date"], "gross_cents": state["gross_cents"],
            "vendor": reviewed["vendor"], "description": reviewed["description"],
            "business_purpose": reviewed["business_purpose"],
            "funding_account": movement.account_id, "currency": movement.currency,
        },
        "review_request": {
            "classification": reviewed["classification"],
            "business_cents": reviewed["business_cents"],
            "personal_cents": reviewed["personal_cents"],
            "expense_ledger_code": (state["expense_ledger"].code
                                    if state["expense_ledger"] else None),
            "funding_ledger_code": (state["funding_ledger"].code
                                    if state["funding_ledger"] else None),
        },
        "lines": [dict(line) for line in state["lines"]],
        "bridge": ([dict(line) for line in state["bridge"]["lines"]]
                   if state["bridge"] else None),
        "anchor": dict(state["anchor"]) if state["anchor"] else None,
        "checkpoint": dict(state["checkpoint"]) if state["checkpoint"] else None,
        "reconciliations": [dict(item) for item in state["reconciliations"]],
        "claims": dict(claims),
        "sources": list(state["source_rows"]),
        "candidates": [dict(item) for item in candidates],
        "transfer_candidates": [dict(item) for item in transfers],
        "candidates_digest": forward._candidates_digest(candidates, transfers),
        "review_required": list(state["review_required"]),
        "blocked": list(state["blocked"]),
        "mapping_error": state["mapping_error"],
    }
    # The closing-balance question this preview asked, with the exact checkpoint facts it was
    # asked about. It is part of what the signature binds, so a checkpoint that moved, was
    # corrected or was re-anchored changes the preview instead of letting an acknowledgement
    # made against one verified closing position answer another. It is recorded only when the
    # question was actually asked: a row dated strictly before the closing date digests the
    # same payload it digested before this decision existed, so a reviewed approval recorded
    # then keeps recognizing its own stored batch and signature instead of previewing as a
    # different plan.
    if state["closing_balance_review"] is not None:
        payload["closing_balance_review"] = dict(state["closing_balance_review"])
    return payload


def _build_plan(movement, reviewed, *, refuse):
    """Read the state, fingerprint it, and derive the durable batch identity from it.

    Same identity formula the guided receipt batches use: the batch key names the
    account, the anchor date and the exact preview signature the owner confirmed, so an
    exact repeat of that confirmation recognizes the stored batch instead of posting
    anything new.
    """
    state = _read_state(movement, reviewed, refuse=refuse)
    candidates = _candidate_facts(state["candidates"])
    transfers = [dict(item) for item in state["transfers"]]
    payload = _plan_payload(movement, reviewed, state, candidates, transfers,
                            _claims(state))
    signature = _digest(payload)
    anchor_iso = (state["anchor"]["anchor_date"] if state["anchor"] else "no-anchor")
    batch_key = f"backfill-{movement.account_id}-{anchor_iso}-{signature[:16]}"
    return state, payload, signature, batch_key


def _closing_balance_acknowledgement(preview_digest, closing_balance_review) -> str:
    """The token that answers the closing-balance question this preview asked.

    It is derived from the exact preview signature and the exact checkpoint facts the owner
    read — the closing date, the verified closing balance and the checkpoint revision — so an
    acknowledgement made against one preview, one checkpoint revision or one verified balance
    never answers another. Like the reviewed-candidates acknowledgement, it records that the
    owner weighed a named decision; it decides nothing itself, and it is issued whether or not
    a decision is pending so that a token carried where none is asked for is recognizably
    foreign.
    """
    return _digest({
        "kind": CLOSING_BALANCE_ACK_KIND,
        "preview_digest": preview_digest,
        "closing_balance_review": (dict(closing_balance_review)
                                   if closing_balance_review else None),
    })


def _preview(movement, reviewed, state, signature, batch_key,
             candidates, transfers) -> HistoricalExpensePlan:
    notes = [state["transfer_note"]] if state["transfer_note"] else []
    if reviewed["purpose_substituted"]:
        notes.append(
            "No purpose was supplied for this wholly personal purchase, so the accepted "
            f"capture record stores {PERSONAL_PURPOSE_TEXT} as its purpose.")
    if state["anchor"] is not None and state["bridge"] is not None:
        notes.append(
            f"The event posts once at {reviewed['capture_date']} and its opening bridge "
            f"posts at the verified anchor {state['anchor']['anchor_date']}: the bridge "
            "offsets the event against Opening Equity so the checkpoint's verified "
            "closing balance is exactly what it was before. The bridge is derived from "
            "the event lines, never supplied.")
    if state["closing_balance_review"] is not None:
        notes.append(
            f"This movement is dated exactly on the date the verified checkpoint closes "
            f"({state['closing_balance_review']['anchor_date']}), so this posting needs "
            "the reviewed decision DEC-M6-ANCHOR-001 asks for: the closing-balance "
            "acknowledgement this preview issues records that the owner weighed this "
            "activity against the verified closing balance and found it included there. "
            "Event and bridge then stand on that same date, and the verified balance is "
            "unchanged. Until that decision is made this row stays in Needs Review: the "
            "date alone never decides inclusion.")
    candidates_digest = forward._candidates_digest(candidates, transfers)
    return HistoricalExpensePlan(
        movement_id=movement.pk, account_id=movement.account_id,
        account_name=movement.account.name, account_type=movement.account.account_type,
        ownership=movement.account.ownership, reviewer=reviewed["reviewer"],
        statement_date=movement.statement_date.isoformat(),
        signed_cents=movement.amount_cents, gross_cents=state["gross_cents"],
        currency=movement.currency, capture_token=forward._capture_token(movement),
        capture_date=reviewed["capture_date"].isoformat(), vendor=reviewed["vendor"],
        description=reviewed["description"],
        business_purpose=reviewed["business_purpose"],
        classification=reviewed["classification"],
        business_cents=reviewed["business_cents"],
        personal_cents=reviewed["personal_cents"],
        expense_ledger_code=(state["expense_ledger"].code
                             if state["expense_ledger"] else None),
        funding_ledger_code=(state["funding_ledger"].code
                             if state["funding_ledger"] else None),
        checkpoint=dict(state["anchor"]) if state["anchor"] else None,
        bridge=dict(state["bridge"]) if state["bridge"] else None,
        reconciliations=tuple(dict(item) for item in state["reconciliations"]),
        lines=tuple(dict(line) for line in state["lines"]),
        candidates=tuple(dict(item) for item in candidates),
        transfer_candidates=tuple(dict(item) for item in transfers),
        blocked=tuple(state["blocked"]), review_required=tuple(state["review_required"]),
        closing_balance_review=(dict(state["closing_balance_review"])
                                if state["closing_balance_review"] else None),
        closing_balance_acknowledgement=_closing_balance_acknowledgement(
            signature, state["closing_balance_review"]),
        claims=_claims(state),
        source_rows=tuple(dict(item) for item in state["source_rows"]),
        notes=tuple(notes), candidates_digest=candidates_digest,
        candidates_acknowledgement=forward._candidates_acknowledgement(
            signature, candidates_digest),
        signature=signature, batch_key=batch_key)


def _clean_request(*, classification, business_cents, personal_cents,
                   expense_ledger_id, capture_date, vendor, description,
                   business_purpose, reviewer) -> dict:
    """Normalize the owner's reviewed facts — the same refusals as the forward slice,
    plus the reviewer name the durable batch row records, in this seam's error types."""
    try:
        reviewed = forward._clean_request(
            classification=classification, business_cents=business_cents,
            personal_cents=personal_cents, expense_ledger_id=expense_ledger_id,
            capture_date=capture_date, vendor=vendor, description=description,
            business_purpose=business_purpose)
        reviewed["reviewer"] = forward._clean_actor(reviewer)
        return reviewed
    except forward.StatementClassificationRequestError as exc:
        raise HistoricalExpenseRequestError(str(exc)) from exc


# --- public entry points ---------------------------------------------------------


def prepare_historical_expense_review(movement_id, *, classification, business_cents,
                                      personal_cents, expense_ledger_id, capture_date,
                                      vendor="", description="", business_purpose="",
                                      reviewer) -> HistoricalExpensePlan:
    """Report the reviewed historical posting this request would confirm, with its
    signature and bridge preview.

    Read-only in every sense: no capture, review, posting, bridge, batch, claim or
    evidence row is written, and no chart row is created or relinked. A movement that
    does not belong on this route — forward-window date, personal funding, no anchor —
    is reported in ``blocked`` with its own reason naming the route it does belong to,
    alongside the candidates and transfer pairings the owner must weigh.
    """
    reviewed = _clean_request(
        classification=classification, business_cents=business_cents,
        personal_cents=personal_cents, expense_ledger_id=expense_ledger_id,
        capture_date=capture_date, vendor=vendor, description=description,
        business_purpose=business_purpose, reviewer=reviewer)
    movement = forward._load_movement(movement_id)
    state, _, signature, batch_key = _build_plan(movement, reviewed, refuse=False)
    candidates = _candidate_facts(state["candidates"])
    transfers = [dict(item) for item in state["transfers"]]
    return _preview(movement, reviewed, state, signature, batch_key,
                    candidates, transfers)


def _require_candidate_acknowledgement(preview, *, movement_id, requested_ack) -> None:
    """Refuse a new historical event whose competing candidates were not acknowledged,
    or whose acknowledgement no longer matches the state this confirmation re-read.

    Same rule as the forward slice: both refusals happen before any write, neither one
    decides the competition, and an acknowledgement is bound to the exact candidate
    state the preview issued it for.
    """
    if not preview.review_required:
        if requested_ack is not None and requested_ack != preview.candidates_acknowledgement:
            raise HistoricalExpenseStalePreview(
                f"movement {movement_id}: the reviewed-candidates acknowledgement this "
                f"request carries ({requested_ack}) is not the acknowledgement the current "
                f"preview issues ({preview.candidates_acknowledgement}), and this preview "
                "lists no competing candidate to weigh. Re-preview the movement and, if a "
                "candidate appears, acknowledge the candidates actually listed.")
        return
    if requested_ack is None:
        raise HistoricalExpenseReviewRequired(
            f"movement {movement_id} has competing candidates this request does not "
            f"acknowledge: {'; '.join(preview.review_required)} Confirm the historical "
            "expense with reviewed_candidates_ack="
            f"{preview.candidates_acknowledgement} (the acknowledgement this preview "
            "issues), or resolve the candidate through the reviewed existing-event match "
            "or transfer path first. Nothing was posted and no candidate was dismissed.")
    if requested_ack != preview.candidates_acknowledgement:
        raise HistoricalExpenseStalePreview(
            f"movement {movement_id}: the reviewed-candidates acknowledgement this "
            f"request carries ({requested_ack}) is not the acknowledgement the current "
            f"preview issues ({preview.candidates_acknowledgement}) for the candidates it "
            f"now lists: {'; '.join(preview.review_required)} A candidate appeared, "
            "changed or went away since that acknowledgement was issued. Review the "
            "current candidates and acknowledge them; an old acknowledgement is never "
            "taken as dismissal of a new candidate.")


# --- the reviewed closing-balance decision (DEC-M6-ANCHOR-001) ------------------


def _require_closing_balance_inclusion(preview, *, movement_id, requested_ack) -> None:
    """Refuse a checkpoint-date posting whose closing-balance decision was not made.

    A verified statement closing balance covers the statement through its closing date, so a
    movement dated exactly on that date is behind the anchor only as far as it is already
    inside that verified closing position. This seam does not decide that from the date: the
    owner's acknowledgement of the exact question this preview asked is the evidence, and
    without it nothing is posted and the row stays in Needs Review. A movement dated strictly
    before the closing date needs no such decision, and one carrying an acknowledgement that
    this preview does not issue is refused as stale rather than quietly taken as a review.
    """
    required = preview.closing_balance_review is not None
    if not required:
        if (requested_ack is not None
                and requested_ack != preview.closing_balance_acknowledgement):
            raise HistoricalExpenseStalePreview(
                f"movement {movement_id}: the closing-balance acknowledgement this request "
                f"carries ({requested_ack}) is not the acknowledgement the current preview "
                f"issues ({preview.closing_balance_acknowledgement}), and this preview asks "
                "no closing-balance question at all. A movement dated strictly before the "
                "checkpoint's closing date needs no reviewed decision about inclusion in the "
                "verified closing balance. Re-preview the movement and confirm the plan the "
                "current preview reports.")
        return
    if requested_ack is None:
        raise HistoricalExpenseClosingBalanceReviewRequired(
            f"movement {movement_id} is dated exactly on the closing date "
            f"{preview.closing_balance_review['anchor_date']} of the verified checkpoint "
            f"(revision {preview.closing_balance_review['checkpoint_revision']}, verified "
            f"closing balance {preview.closing_balance_review['closing_balance_cents']} "
            f"cents), and this request records no decision about whether it is already "
            f"included in that verified closing position: {preview.closing_balance_review['question']} "
            "Confirm with closing_balance_ack="
            f"{preview.closing_balance_acknowledgement} (the acknowledgement this preview "
            "issues) or leave the row in Needs Review. Nothing was posted, and inclusion was "
            "not inferred from the date.")
    if requested_ack != preview.closing_balance_acknowledgement:
        raise HistoricalExpenseStalePreview(
            f"movement {movement_id}: the closing-balance acknowledgement this request "
            f"carries ({requested_ack}) is not the acknowledgement the current preview issues "
            f"({preview.closing_balance_acknowledgement}) for the closing date "
            f"{preview.closing_balance_review['anchor_date']}. The checkpoint revision, its "
            "verified closing balance or the reviewed facts changed since that acknowledgement "
            "was issued. Re-preview and answer the question the current preview actually "
            "asks; an acknowledgement made against one verified closing position is never "
            "taken as a decision about another.")


# --- the period consequence of a historical posting -----------------------------


def _mark_affected_periods(state, event_result, *, capture_date, anchor,
                           actor, reason) -> None:
    """Move every reconciled period this posting lands on to Needs Recheck and record
    its PeriodImpact, inside the same transaction as the batch, event, bridge, capture,
    review, links and claim.

    The accepted M4 helpers do the work. ``ledger_corrections._mark_recheck`` copies
    the prior review — status, reviewer, timestamp, note — into ``prior_review`` before
    flipping a reconciled range to Needs Recheck, and never rewrites a review that
    already awaits recheck. ``ledger_corrections._record_impact`` writes one
    ``(event_key, revision)`` impact per posting this confirmation produced — the
    historical event and, when one was posted, its opening bridge — so a replayed
    request cannot duplicate it. The ranges marked are the ones this seam's own refusals
    already tested: every reconciliation overlapping the event date or the bridge
    (anchor) date on the funding account, the union ``_read_state`` assembled. The
    impact names the chart codes each posting actually moved and that posting's own
    economic date. A range that was formally locked in the meantime is refused, not
    marked: the whole unit rolls back, exactly as the preview-stage refusal.
    """
    ids = [item["id"] for item in state["reconciliations"]]
    if not ids:
        return
    rows = list(StatementReconciliation.objects.filter(
        pk__in=ids).order_by("period_start", "id"))
    locked = [row for row in rows if row.status == RECONCILIATION_LOCKED]
    if locked:
        named = "; ".join(
            f"{row.account.name} {row.period_start}..{row.period_end}" for row in locked)
        raise HistoricalExpenseBlocked(
            f"the event date {capture_date} or the bridge date {anchor} lands inside a "
            f"formally locked reconciliation range ({named}). A locked period is never "
            "mutated by a new posting or a new bridge, and locked-period adjustment "
            "(M4-PERIOD-001) is an OPEN decision this seam does not make. Nothing was "
            "posted; this confirmation rolled back.")
    corrections._mark_recheck(rows, PERIOD_DB_ALIAS)
    corrections._record_impact(
        event_result.event_key, event_result.revision, IMPACT_STRATEGY, actor, reason,
        sorted({line["code"] for line in state["lines"]}),
        capture_date, capture_date, PERIOD_DB_ALIAS)
    if event_result.bridge_entry_id is not None and state["bridge"] is not None:
        corrections._record_impact(
            event_result.bridge_event_key, 1, BRIDGE_IMPACT_STRATEGY, actor, reason,
            sorted({line["code"] for line in state["bridge"]["lines"]}),
            anchor, anchor, PERIOD_DB_ALIAS)


# --- one signed atomic confirmation --------------------------------------------


def confirm_historical_expense(movement_id, *, classification, business_cents,
                               personal_cents, expense_ledger_id, capture_date, vendor,
                               description, business_purpose, reviewer, request_id,
                               actor, reason, expected_signature,
                               reviewed_candidates_ack=None,
                               closing_balance_ack=None) -> HistoricalExpenseOutcome:
    """Confirm one reviewed pre-anchor expense as event, bridge, batch, capture,
    review, claim and evidence links in one atomic unit.

    ``expected_signature`` is the signature the read-only preview issued; the
    confirmation re-reads every effect-determining fact and refuses before any write
    when the recomputed signature no longer matches. ``reviewed_candidates_ack`` is the
    acknowledgement token the preview issued for the competing candidates it listed,
    required whenever any eligible candidate exists and checked against the state this
    call re-reads. ``closing_balance_ack`` is the acknowledgement the preview issued for
    the closing-balance question it asked, required whenever the reviewed date is exactly
    the date the verified checkpoint closes (DEC-M6-ANCHOR-001): it records the owner's
    decision that this activity is already inside that verified closing position, and
    without it the same-date movement is not posted. The event key, revision, journal
    lines, bridge lines, anchor date, anchor balance and anchor revision are derived here,
    from the register movement and the canonical checkpoint state — never supplied by a
    caller, and never routed through the forward M5 review, which refuses pre-anchor dates
    by design.
    """
    reviewed = _clean_request(
        classification=classification, business_cents=business_cents,
        personal_cents=personal_cents, expense_ledger_id=expense_ledger_id,
        capture_date=capture_date, vendor=vendor, description=description,
        business_purpose=business_purpose, reviewer=reviewer)
    try:
        movement = forward._load_movement(movement_id)
    except forward.StatementClassificationMovementMissing as exc:
        raise HistoricalExpenseMovementMissing(str(exc)) from exc
    # Read the movement's own shape before anything else: a row that is not spending
    # in its own account is refused with that reason, whatever split and whatever
    # reason text were asked for it.
    not_spending = forward._spending_reason(movement)
    if not_spending is not None:
        raise HistoricalExpenseNotExpense(not_spending)
    try:
        request_uuid = forward._clean_request_id(request_id)
        actor_name = forward._clean_actor(actor)
        reason_text = forward._clean_reason(reason)
        signature = forward._clean_digest(expected_signature, "expected_signature")
        acknowledgement = None
        if reviewed_candidates_ack is not None:
            acknowledgement = forward._clean_digest(
                reviewed_candidates_ack, "reviewed_candidates_ack")
        closing_balance_acknowledgement = None
        if closing_balance_ack is not None:
            closing_balance_acknowledgement = forward._clean_digest(
                closing_balance_ack, "closing_balance_ack")
    except forward.StatementClassificationRequestError as exc:
        raise HistoricalExpenseRequestError(str(exc)) from exc
    request_digest = _request_digest(
        movement_id=movement_id, reviewed=reviewed, request_uuid=request_uuid,
        actor=actor_name, reason=reason_text, expected_signature=signature,
        reviewed_candidates_ack=acknowledgement,
        closing_balance_ack=closing_balance_acknowledgement)

    last_error = None
    waited = 0.0
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return _confirm_once(
                movement_id, reviewed, request_uuid=request_uuid,
                actor_name=actor_name, reason_text=reason_text,
                expected_signature=signature, request_digest=request_digest,
                reviewed_candidates_ack=acknowledgement,
                closing_balance_ack=closing_balance_acknowledgement)
        except OperationalError as exc:
            if not db_conflicts.is_serialization_conflict(exc):
                raise
            last_error = exc
        except IntegrityError as exc:
            if not (forward._is_request_claim_collision(exc)
                    or forward._is_event_side_collision(exc)):
                raise
            last_error = exc
        if attempt < MAX_ATTEMPTS:
            delay = min(RETRY_BACKOFF_SECONDS * attempt, RETRY_BACKOFF_MAX_SECONDS)
            waited += delay
            time.sleep(delay)

    raise HistoricalExpenseRace(
        f"the historical expense confirmation for request {request_uuid} was refused "
        f"{MAX_ATTEMPTS} times by concurrent writes to this register and ledger, after "
        f"a bounded wait of {waited:.2f}s: nothing was written, so review the current "
        "anchor and candidates and confirm again.") from last_error


def _request_digest(*, movement_id, reviewed, request_uuid, actor, reason,
                    expected_signature, reviewed_candidates_ack=None,
                    closing_balance_ack=None) -> str:
    payload = {
        "route": REVIEW_ROUTE_LABEL,
        "movement": movement_id, "request": str(request_uuid), "actor": actor,
        "reviewer": reviewed["reviewer"], "reason": reason,
        "preview_signature": expected_signature,
        # The acknowledgement is part of what the request means: the same request id
        # cannot be retried once with an acknowledgement of the candidates and once
        # without, and a replay is recognised only when both agree.
        "reviewed_candidates_ack": reviewed_candidates_ack,
        "classification": reviewed["classification"],
        "business_cents": reviewed["business_cents"],
        "personal_cents": reviewed["personal_cents"],
        "expense_ledger_id": reviewed["expense_ledger_id"],
        "capture_date": reviewed["capture_date"], "vendor": reviewed["vendor"],
        "description": reviewed["description"],
        "business_purpose": reviewed["business_purpose"],
    }
    # The closing-balance decision is part of what the request means in the same way: one
    # request id cannot mean a checkpoint-day posting one time and an unacknowledged attempt
    # the next. It is recorded only when an acknowledgement was actually supplied, because a
    # claim recorded before this decision existed digested a payload with no such key at all:
    # a permanent ``closing_balance_ack: None`` would change the digest of every request that
    # never carried one, and its exact replay would then be refused as "already confirmed
    # something else" instead of answered from the recorded claim.
    if closing_balance_ack is not None:
        payload["closing_balance_ack"] = closing_balance_ack
    return _digest(payload)


def _confirm_once(movement_id, reviewed, *, request_uuid, actor_name, reason_text,
                  expected_signature, request_digest,
                  reviewed_candidates_ack, closing_balance_ack) -> HistoricalExpenseOutcome:
    with transaction.atomic():
        # A request that already has a claim is answered from that claim first: the
        # first confirmation changes what this movement previews as, so a retry is
        # recognised by its own recorded request digest, never by re-running any write.
        recorded = list(StatementMovementResolution.objects.filter(
            request_id=request_uuid).order_by("side", "id"))
        if recorded:
            return _replay_or_refuse(recorded, request_uuid=request_uuid,
                                     request_digest=request_digest)

        movement = forward._load_movement(movement_id)
        account = movement.account

        # An exact repeat of a confirmed signature is recognized from the durable batch
        # row first, exactly as the guided receipt batches do it: the stored row is keyed
        # on the signature the owner confirmed, so a retry recognizes that reviewed
        # confirmation instead of posting anything new, and the movement's own claim is
        # validated against it rather than refused as "already resolved". The signature is
        # not the whole of what that confirmation meant, so the request facts, actor and
        # acknowledgements this call supplies are checked against the recorded claim before
        # the stored batch is reported as this request's answer.
        existing = HistoricalBackfillBatch.objects.filter(
            account=account, review_signature=expected_signature).first()
        if existing is not None:
            state, _, _, _ = _build_plan(movement, reviewed, refuse=False)
            return _validated_batch_replay(
                existing, movement, state, reviewed,
                expected_signature=expected_signature, actor_name=actor_name,
                reason_text=reason_text,
                reviewed_candidates_ack=reviewed_candidates_ack,
                closing_balance_ack=closing_balance_ack)

        state, _, signature, batch_key = _build_plan(movement, reviewed, refuse=True)
        preview = _preview(
            movement, reviewed, state, signature, batch_key,
            _candidate_facts(state["candidates"]),
            [dict(item) for item in state["transfers"]])
        if preview.signature != expected_signature:
            raise HistoricalExpenseStalePreview(
                f"movement {movement_id} no longer previews as the historical review "
                f"this confirmation was asked to apply: expected signature "
                f"{expected_signature}, the current preview is {preview.signature}. "
                "The anchor, checkpoint, candidates, claims or source rows moved. "
                "Review the current plan and confirm that signature instead.")
        _require_candidate_acknowledgement(
            preview, movement_id=movement_id, requested_ack=reviewed_candidates_ack)
        # DEC-M6-ANCHOR-001: a movement dated exactly on the checkpoint's closing date is
        # admitted behind the anchor only on the owner's reviewed decision that it is already
        # inside the verified closing balance. This is checked before any write, so an
        # unreviewed same-date movement posts nothing and stays in Needs Review.
        _require_closing_balance_inclusion(
            preview, movement_id=movement_id, requested_ack=closing_balance_ack)

        # Claim the durable batch identity first, inside a savepoint: the batch row is
        # what makes this exact reviewed confirmation one inspectable unit.
        try:
            with transaction.atomic():
                batch = HistoricalBackfillBatch.objects.create(
                    batch_key=preview.batch_key,
                    account=account,
                    anchor_date=state["anchor_date"],
                    anchor_balance_cents=state["anchor"]["closing_balance_cents"],
                    anchor_revision=state["anchor"]["revision"],
                    anchor_source_ref=state["anchor"]["source_ref"],
                    currency=movement.currency,
                    reviewer=reviewed["reviewer"],
                    reason=reason_text,
                    review_signature=preview.signature)
        except IntegrityError:
            winner = HistoricalBackfillBatch.objects.filter(
                account=account, review_signature=expected_signature).first()
            if winner is not None:
                return _validated_batch_replay(
                    winner, movement, state, reviewed,
                    expected_signature=expected_signature, actor_name=actor_name,
                    reason_text=reason_text,
                    reviewed_candidates_ack=reviewed_candidates_ack,
                    closing_balance_ack=closing_balance_ack)
            raise HistoricalExpenseConflict(
                "A competing reviewed batch committed against this account while this "
                "confirmation was running; nothing was posted.")

        # Reserve or reuse the movement's one register-derived expense capture. One
        # movement keeps one capture whichever reviewed route confirms it; a capture
        # recording different purchase facts is refused toward the correction path.
        try:
            capture, _created = expenses.capture_expense(
                forward._capture_token(movement), reviewed["capture_date"],
                state["gross_cents"], vendor=reviewed["vendor"],
                description=reviewed["description"],
                business_purpose=reviewed["business_purpose"],
                funding_account=movement.account, currency=movement.currency)
        except expenses.CaptureConflictError as exc:
            raise HistoricalExpenseCaptureConflict(
                f"register movement {movement.pk} already has a saved capture "
                f"({exc.capture.pk}) recording different purchase facts. A capture's "
                "date, amount and vendor are never rewritten by a later request: correct "
                "the saved capture through the auditable correction path, or leave the "
                "movement in Needs Review.") from exc

        # Recovery: a capture and its reviewed posting can already be committed while
        # the claim was the write that failed. The stored review is immutable, so an
        # identical confirmation reuses it instead of writing a second review row;
        # different facts are refused toward the correction path.
        review = ExpenseReview.objects.filter(capture_id=capture.pk).first()
        if review is not None:
            stored_facts = (review.classification, review.funding_account_id,
                            review.expense_ledger_id, review.business_cents,
                            review.personal_cents)
            asked_facts = (reviewed["classification"], movement.account_id,
                           reviewed["expense_ledger_id"], reviewed["business_cents"],
                           reviewed["personal_cents"])
            if stored_facts != asked_facts:
                raise HistoricalExpenseCaptureConflict(
                    f"capture {capture.pk} already carries a confirmed expense review "
                    f"({review.classification}, {review.business_cents}/"
                    f"{review.personal_cents} cents) with different facts than this "
                    "request. A confirmed review is corrected through the auditable "
                    "correction path, never confirmed a second time.")

        # Post the canonical event at its original date and its linked balance-only
        # bridge at the anchor through the canonical backfill command: it validates the
        # anchor against the checkpoint facts, refuses an item dated after the anchor, and
        # admits an item dated exactly on the anchor only when this reviewed route marks it
        # as included in the verified closing balance (DEC-M6-ANCHOR-001), which is true only
        # after the closing-balance acknowledgement above. It rolls the whole unit back on
        # any failure. An identical repeat of the same posting facts posts nothing new.
        try:
            result = cv.record_backfill_batch(
                account=account,
                anchor_date=state["anchor_date"],
                batch_key=preview.batch_key,
                items=[{
                    "event_key": capture.derived_event_key,
                    "economic_date": reviewed["capture_date"],
                    "lines": list(state["event_lines"]),
                    "source_ref": {"kind": "csv_row",
                                   "ref": str(movement.original_row_id)},
                    "reason": f"reviewed historical expense batch {preview.batch_key}",
                    # The reviewed decision, not the date: this marker is set only from the
                    # acknowledgement the owner supplied for the question this preview asked.
                    "reviewed_in_closing_balance": preview.closing_balance_review is not None,
                }],
                reviewer=reviewed["reviewer"],
                currency=movement.currency)
        except cv.CutoverConflict as exc:
            raise HistoricalExpenseConflict(
                f"the backfill command found a competing posting for this account or "
                f"event: {exc}. Nothing was posted; review the current ledger state.") from exc
        except cv.CutoverError as exc:
            raise HistoricalExpenseConflict(
                f"the backfill command refused this historical posting: {exc}. Nothing "
                "was posted.") from exc

        event_result = result.events[0]
        posting_record = PostingRecord.objects.filter(
            event_key=event_result.event_key,
            revision=event_result.revision).first()
        if posting_record is None:
            raise HistoricalExpenseConflict(
                "the backfill command did not leave a posting record for the event it "
                "posted; the historical expense was not recorded.")

        # This confirmation *is* the capture's accepted review service — the accepted
        # forward review refuses pre-anchor dates by design, exactly as the accepted
        # receipt review refuses pre-anchor receipts outside a reviewed batch. The
        # durable row freezes the reviewed split, the funding account and its ownership
        # as read here, and the canonical posting identity this batch produced, with
        # the historical facts (route, anchor, bridge, batch) it is defined by.
        if review is None:
            facts = _review_facts(movement, capture, reviewed, state, preview)
            review = ExpenseReview.objects.create(
                capture=capture,
                capture_amount_cents=state["gross_cents"],
                currency=movement.currency,
                classification=reviewed["classification"],
                business_cents=reviewed["business_cents"],
                personal_cents=reviewed["personal_cents"],
                funding_account=movement.account,
                funding_ownership=movement.account.ownership,
                expense_ledger=state["expense_ledger"],
                no_business_posting=False,
                preview_digest=_digest(facts),
                event_key=event_result.event_key,
                revision=event_result.revision,
                posting_record=posting_record,
                reviewed_by=actor_name,
                note=json.dumps(facts, sort_keys=True))
            capture.review_status = EXPENSE_REVIEW_REVIEWED
            capture.save(update_fields=["review_status"])

        # Claim the movement against the posting this batch produced. The claim is the
        # first of the three identity writes, so a lost uniqueness race is always felt
        # on the batch or the claim - never on the batch item below - and it unwinds
        # the batch row, capture, review, event and bridge with it.
        resolution = StatementMovementResolution.objects.create(
            movement=movement, kind=MOVEMENT_RESOLUTION_CLASSIFIED,
            side=RESOLUTION_SIDE_SINGLE, event_key=review.event_key,
            revision=review.revision, posting_id=posting_record.pk,
            request_id=request_uuid, actor=actor_name, reason=reason_text,
            preview_digest=preview.signature, request_digest=request_digest,
            facts_digest=_facts_digest(movement, reviewed, review, preview))

        refs = tuple({"kind": "csv_row", "ref": str(item["row"])}
                     for item in state["source_rows"])
        for ref in refs:
            # One link per accepted occurrence. A failed link aborts the whole unit:
            # a movement is never left claiming an event whose statement rows were
            # not attached to it.
            posting.link_evidence(review.event_key, review.revision, ref)
        # The event's own lineage also names the reviewed batch that posted it, so the
        # durable event explains its route without relying on a caller's claim.
        posting.link_evidence(review.event_key, review.revision,
                              {"kind": EVENT_SOURCE_KIND, "ref": batch.batch_key})
        # A checkpoint-date posting is historical only because of the reviewed closing-balance
        # decision, so the durable event names that decision too: which checkpoint revision
        # and closing date the owner weighed this activity against.
        if preview.closing_balance_review is not None:
            posting.link_evidence(
                review.event_key, review.revision,
                {"kind": CLOSING_BALANCE_EVIDENCE_KIND,
                 "ref": (f"checkpoint-revision-"
                         f"{preview.closing_balance_review['checkpoint_revision']}"
                         f"@{preview.closing_balance_review['anchor_date']}")})

        # The durable batch item: what this reviewed batch actually posted for this
        # expense source. ``HistoricalBatchItem`` is payment-keyed and cannot record an
        # expense, so this seam writes its expense counterpart here, in the same
        # transaction as the batch row itself: the movement and review it reviewed, the
        # event identity it derived, the reviewed gross at the original date, and the
        # exact event and bridge entries. A confirmation never commits a batch row
        # without its item, and no replay path writes a second one.
        HistoricalExpenseBatchItem.objects.create(
            batch=batch,
            movement=movement,
            expense_review=review,
            event_key=event_result.event_key,
            economic_date=reviewed["capture_date"],
            amount_cents=state["gross_cents"],
            currency=movement.currency,
            entry_id=event_result.entry_id,
            bridge_entry_id=event_result.bridge_entry_id,
            # The reviewed closing-balance decision, recorded durably with the exact
            # acknowledgement that carried it. Empty and False for an item dated strictly
            # before the closing date, where no such decision was asked.
            reviewed_in_closing_balance=preview.closing_balance_review is not None,
            closing_balance_acknowledgement=(
                preview.closing_balance_acknowledgement
                if preview.closing_balance_review is not None else ""))

        # The period consequence: every reconciled range the event date or the bridge
        # date lands on moves to Needs Recheck with its prior review preserved, and
        # each posting this confirmation produced records its PeriodImpact. A formally
        # locked range that appeared since the preview is refused here, rolling the
        # whole unit back (M4-PERIOD-001 stays OPEN).
        _mark_affected_periods(
            state, event_result, capture_date=reviewed["capture_date"],
            anchor=state["anchor_date"], actor=actor_name, reason=reason_text)

        return _outcome(batch, resolution, review, replayed=False,
                        attached=tuple(item["row"] for item in state["source_rows"]))


def _facts_digest(movement, reviewed, review, preview) -> str:
    """The canonical signed facts actually claimed: this movement against this posting."""
    return _digest({
        "movement": {"id": movement.pk, "signed_cents": movement.amount_cents,
                     "statement_date": movement.statement_date.isoformat(),
                     "currency": movement.currency, "account": movement.account_id},
        "event": {"event_key": review.event_key, "revision": review.revision,
                  "account": review.funding_account_id, "currency": review.currency,
                  "gross_cents": review.capture_amount_cents,
                  "economic_date": _iso(review.capture.capture_date)},
        "review": {"id": review.pk, "classification": review.classification,
                   "business_cents": review.business_cents,
                   "personal_cents": review.personal_cents,
                   "no_business_posting": review.no_business_posting},
        "kind": MOVEMENT_RESOLUTION_CLASSIFIED, "side": RESOLUTION_SIDE_SINGLE,
        "route": REVIEW_ROUTE_LABEL, "batch_key": preview.batch_key,
        # Recorded on the claim so the acknowledgement the confirmation required is
        # recoverable from the claim itself.
        "candidates_digest": preview.candidates_digest,
        "closing_balance_inclusion": preview.closing_balance_review is not None,
    })


def _replay_or_refuse(recorded, *, request_uuid, request_digest) -> HistoricalExpenseOutcome:
    """Answer a repeated request from its recorded claim, or refuse what it cannot mean.

    Only the recorded kind says what that request id already did. A claim written by
    the existing-event match (``existing``) or by a paired transfer (``transfer``) is
    not this historical confirmation, and a claim written by an earlier forward
    classification under a different payload is not this one either: both are refused,
    never answered with a second, differently-shaped claim.
    """
    ours = [row for row in recorded if row.kind == MOVEMENT_RESOLUTION_CLASSIFIED]
    other = [row for row in recorded if row.kind != MOVEMENT_RESOLUTION_CLASSIFIED]
    if ours and all(row.request_digest == request_digest for row in ours):
        claim = ours[0]
        review = ExpenseReview.objects.filter(
            event_key=claim.event_key, revision=claim.revision).first()
        if review is None:
            raise HistoricalExpenseReplayConflict(
                f"request {request_uuid} claims {claim.event_key} revision "
                f"{claim.revision}, but no expense review records that posting "
                "identity: report this claim instead of replaying it.")
        batch = HistoricalBackfillBatch.objects.filter(
            account_id=claim.movement.account_id,
            review_signature=claim.preview_digest).first()
        if batch is None:
            raise HistoricalExpenseReplayConflict(
                f"request {request_uuid} claims {claim.event_key} revision "
                f"{claim.revision}, but no reviewed backfill batch records the "
                "signature that confirmation was built from: report this claim instead "
                "of replaying it.")
        return _outcome(batch, claim, review, replayed=True, attached=())
    if other and not ours:
        label = ("paired transfer" if other[0].kind == MOVEMENT_RESOLUTION_TRANSFER
                 else "existing-event match"
                 if other[0].kind == MOVEMENT_RESOLUTION_EXISTING
                 else f"{other[0].kind} resolution")
        raise HistoricalExpenseReplayConflict(
            f"request {request_uuid} already confirmed a {label} (movement "
            f"{other[0].movement_id} as {other[0].event_key} revision "
            f"{other[0].revision}): one request id cannot mean both a historical "
            "expense and something else, so this confirmation needs its own request id.")
    raise HistoricalExpenseReplayConflict(
        f"request {request_uuid} already confirmed something else (recorded request "
        f"digest {recorded[0].request_digest}, this one is different): one request id "
        "cannot mean two different historical expense confirmations.")


def _validated_batch_replay(batch, movement, state, reviewed, *, expected_signature,
                            actor_name, reason_text, reviewed_candidates_ack,
                            closing_balance_ack) -> HistoricalExpenseOutcome:
    """Recognize an exact repeat of a confirmed signature from the stored batch.

    The stored batch is only replayable while it still names the current anchor and the
    movement's own claim still points at the posting that batch produced, with the same
    recorded review reason. A batch confirmed against an anchor that has since moved, a
    movement whose claim went elsewhere, or a different review reason is refused toward
    inspection of the recorded batch — never silently re-posted or overwritten.

    The signature is only part of what the recorded confirmation meant. A request carrying an
    already-confirmed signature under a *different* request id is answered from the stored
    batch only after its own submitted reviewed facts, actor, reason and both acknowledgement
    values are checked against the durable claim that batch produced: the request digest is
    recomputed from the claim's own ``request_id`` — never from the new request id — beside
    the signature this request carries and the facts this request supplies, and it must equal
    the ``request_digest`` recorded beside that claim. A same-facts retry under a fresh id
    reproduces it exactly, so it is still answered from the stored batch; a cross-request
    replay that omits the acknowledgement the recorded confirmation carried, carries a
    different one, or changes the actor or the reviewed facts means something else, and it is
    refused toward the recorded claim instead of quietly reported as that confirmation's
    replay. A claim recorded before the closing-balance decision existed digested a payload
    with no such key, so it is reproduced only by a request that likewise carries none.
    """
    if batch.review_signature != expected_signature:
        raise HistoricalExpenseConflict(
            f"backfill batch {batch.batch_key} does not record the signature this "
            "confirmation carries; report the recorded batch instead of replaying it.")
    if batch.reason != reason_text:
        raise HistoricalExpenseConflict(
            f"backfill batch {batch.batch_key} records review reason {batch.reason!r}, "
            f"not {reason_text!r}: this request is not an exact repeat of that reviewed "
            "confirmation, so it needs its own preview and signature.")
    anchor = state["anchor"]
    if (anchor is None or batch.anchor_date != state["anchor_date"]
            or batch.anchor_revision != anchor["revision"]
            or batch.anchor_balance_cents != anchor["closing_balance_cents"]):
        raise HistoricalExpenseConflict(
            f"backfill batch {batch.batch_key} was confirmed against anchor "
            f"{batch.anchor_date} revision {batch.anchor_revision}, which is no longer "
            "the account's current verified checkpoint. The recorded batch stands as "
            "reviewed history; report it rather than replaying against a moved anchor.")
    claim = StatementMovementResolution.objects.filter(movement=movement).first()
    if claim is None:
        raise HistoricalExpenseConflict(
            f"backfill batch {batch.batch_key} committed, but movement "
            f"{movement.pk} carries no claim: report the recorded batch and its "
            "posting chain instead of replaying this confirmation.")
    capture = state["capture"]
    review = (ExpenseReview.objects.filter(capture_id=capture.pk).first()
              if capture is not None else None)
    if (review is None or claim.kind != MOVEMENT_RESOLUTION_CLASSIFIED
            or claim.event_key != review.event_key
            or claim.revision != review.revision):
        raise HistoricalExpenseConflict(
            f"movement {movement.pk} is claimed as {claim.event_key} revision "
            f"{claim.revision}, which is not the reviewed expense posting this batch "
            "recorded: report the recorded batch and claim instead of replaying it.")
    recorded_request_digest = _request_digest(
        movement_id=movement.pk, reviewed=reviewed, request_uuid=claim.request_id,
        actor=actor_name, reason=reason_text, expected_signature=expected_signature,
        reviewed_candidates_ack=reviewed_candidates_ack,
        closing_balance_ack=closing_balance_ack)
    if recorded_request_digest != claim.request_digest:
        raise HistoricalExpenseReplayConflict(
            f"backfill batch {batch.batch_key} confirms {claim.event_key} revision "
            f"{claim.revision} under request {claim.request_id} recorded with request "
            f"digest {claim.request_digest}, which this request does not reproduce "
            f"(its own is {recorded_request_digest}): the signature this request carries "
            "was confirmed, but not with these reviewed facts, this actor, or these "
            "acknowledgements. A stored batch is replayed only by a request that means the "
            "same reviewed confirmation the claim records — the same split, category, date, "
            "vendor and purpose, the same actor, and the exact closing-balance or "
            "reviewed-candidates acknowledgement that confirmation carried, or none where "
            "none was asked. This request means something else: nothing was posted, and the "
            "recorded batch and claim stand as reviewed history.")
    return _outcome(batch, claim, review, replayed=True, attached=())


def _outcome(batch, resolution, review, *, replayed,
             attached) -> HistoricalExpenseOutcome:
    bridge_key = cv._bridge_event_key(resolution.event_key)
    bridge_record = PostingRecord.objects.filter(
        event_key=bridge_key, revision=1).first()
    # The reviewed closing-balance decision is read from the durable batch item, so a replay
    # reports the decision that was actually recorded rather than re-deriving one from dates.
    item = HistoricalExpenseBatchItem.objects.filter(
        batch=batch, movement_id=resolution.movement_id).first()
    refs = EvidenceLink.objects.filter(
        posting_record_id=resolution.posting_id).order_by("created_at", "id")
    return HistoricalExpenseOutcome(
        batch_key=batch.batch_key, batch_id=batch.pk,
        movement_id=resolution.movement_id, capture_id=review.capture_id,
        capture_token=review.capture.capture_token,
        expense_review_id=review.pk, resolution_id=resolution.pk,
        request_id=str(resolution.request_id),
        event_key=resolution.event_key, revision=resolution.revision,
        posting_record_id=resolution.posting_id,
        bridge_event_key=bridge_key if bridge_record is not None else None,
        bridge_entry_id=(bridge_record.entry_id if bridge_record is not None else None),
        anchor_date=batch.anchor_date.isoformat(),
        anchor_revision=batch.anchor_revision,
        economic_date=review.capture.capture_date.isoformat(),
        classification=review.classification,
        business_cents=review.business_cents,
        personal_cents=review.personal_cents,
        reviewed_in_closing_balance=bool(
            item.reviewed_in_closing_balance) if item is not None else False,
        preview_signature=resolution.preview_digest,
        request_digest=resolution.request_digest,
        facts_digest=resolution.facts_digest,
        evidence_refs=tuple({"kind": link.kind, "ref": link.ref} for link in refs),
        attached_rows=attached, replayed=replayed)
