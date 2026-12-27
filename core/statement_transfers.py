"""M6-003 (paired-transfer slice): pair two register movements as one settlement.

Controlling contracts: M6_003_TICKET.md, M6_EXECUTION_PLAN.md, M0_POSTING_RULES.md
(rule 3: a transfer between tracked accounts is neither income nor operating expense;
rule 4: business purpose is independent of payment source, so a personal account
funding a business card is an owner contribution and business money reaching a
personal account is an owner draw), M0_ACCOUNTING_CONTRACT.md (wholly personal
activity is an explicit no-business-posting decision, never an empty journal),
M3_M4_HANDOFF.md (funding provenance), M5_M6_HANDOFF.md, and the accepted M4 mapping
adapters in ``core.ledger_mapping``.

Two public entry points, no UI, no endpoints, no candidate matching:

``prepare_transfer(first_movement_id, second_movement_id, *, settlement_date)``
    Read both register movements and report the one settlement they describe: which
    side sent the money and which side received it, the exact gross cents, both
    original statement dates, the separately reviewed settlement date, the accepted
    ``ledger_mapping`` adapter and the exact journal lines it will post, both
    accounts' type/ownership and ledger links, each account's current opening
    checkpoint and statement reconciliation ranges, each movement's accepted source
    rows, any current claim, and a digest binding all of it. The result is identical
    whichever order the two movements are named in.

``confirm_transfer(first_movement_id, second_movement_id, *, settlement_date,
request_id, actor, reason, expected_digest)``
    Re-derive that exact state inside one transaction, refuse anything that moved,
    post the settlement once through the matching adapter (or the explicit no-post
    decision), record the two ``StatementMovementResolution`` claims — one per
    register side, sharing one settlement identity — attach every accepted
    statement row of both movements through ``posting.link_evidence``, and apply the
    accepted M4 period consequence: each reviewed statement range the pairing's
    dates land on moves to Needs Recheck with its prior review retained, and the
    settlement is recorded once as a ``PeriodImpact`` over those dates. All of it
    happens in the same transaction: a failed claim, link, recheck mark or impact
    rolls the whole unit back.

Direction is normalized by each account's own balance convention
(``StatementMovement.amount_cents`` is that account's signed balance delta): a cash
movement that decreases the balance sent the money, and a card movement that
decreases what is owed *received* it. So a payment from checking to a card is two
negative original amounts, and the two sides are opposing only after that projection.
Asset and liability signs are never added directly.

Pairings that would need a historical bridge, a formally locked statement range, or a
mapping this contract does not accept are refused toward a reviewed resolution; they
are never posted with an invented tolerance or a repurposed expense.

Still OPEN here: institution-specific statement windows, how a wrong claim is
corrected, and the classification path M6-004 owns for a mixed-use pairing.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass
from datetime import date

from django.conf import settings
from django.db import IntegrityError, OperationalError, transaction

from . import db_conflicts, ledger_cutover, ledger_corrections, posting
from . import ledger_mapping as lm
from .models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    ACCOUNT_TYPE_SAVINGS,
    EvidenceLink,
    LedgerAccount,
    MOVEMENT_RESOLUTION_EXISTING,
    MOVEMENT_RESOLUTION_TRANSFER,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_PERSONAL,
    PostingRecord,
    RECONCILIATION_LOCKED,
    RECONCILIATION_RECONCILED,
    RESOLUTION_SIDE_IN,
    RESOLUTION_SIDE_OUT,
    StatementMovement,
    StatementMovementResolution,
    StatementMovementSource,
    StatementReconciliation,
)

DIGEST_LENGTH = 64
MAX_ACTOR_LENGTH = 150
MAX_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = float(getattr(
    settings, "STATEMENT_MATCH_RETRY_BACKOFF_SECONDS", 0.05))
RETRY_BACKOFF_MAX_SECONDS = float(getattr(
    settings, "STATEMENT_MATCH_RETRY_BACKOFF_MAX_SECONDS", 0.25))

RESOLUTION_TABLE = "ledger_statement_movement_resolution"
MOVEMENT_CLAIM_COLUMNS = (f"{RESOLUTION_TABLE}.movement_id",)
REQUEST_CLAIM_COLUMNS = (f"{RESOLUTION_TABLE}.request_id", f"{RESOLUTION_TABLE}.side")
EVENT_SIDE_COLUMNS = (f"{RESOLUTION_TABLE}.event_key", f"{RESOLUTION_TABLE}.side")

#: The period database the accepted M4 period helpers write to, and the strategy
#: name this slice records its impact under (``ledger_corrections``, the same pair
#: ``expense_review`` confirms with).
PERIOD_ALIAS = "default"
IMPACT_STRATEGY = "statement_transfer"

#: The accepted mapping this pairing resolves to, and the adapter that posts it.
MAPPING_RESERVE = "reserve_transfer"
MAPPING_CARD_SETTLEMENT = "card_settlement"
MAPPING_CONTRIBUTION = "owner_contribution"
MAPPING_DRAW = "owner_draw"
MAPPING_PERSONAL_NO_POST = "personal_no_post"
ADAPTERS = {
    MAPPING_RESERVE: "ledger_mapping.post_reserve_transfer",
    MAPPING_CARD_SETTLEMENT: "ledger_mapping.post_card_settlement",
    MAPPING_CONTRIBUTION: "ledger_mapping.post_owner_contribution",
    MAPPING_DRAW: "ledger_mapping.post_owner_draw",
    MAPPING_PERSONAL_NO_POST: "ledger_mapping.post_personal_only",
}
CASH_TYPES = (ACCOUNT_TYPE_CHECKING, ACCOUNT_TYPE_SAVINGS)


class StatementTransferError(Exception):
    """Base for every paired-transfer refusal."""


class StatementTransferRequestError(StatementTransferError):
    """The request is malformed: a missing movement id, an unusable settlement date,
    or a digest that is not the one this pairing previewed."""


class StatementTransferMovementMissing(StatementTransferError):
    """No register movement has that id."""


class StatementTransferIncompatible(StatementTransferError):
    """The two movements do not describe one settlement: unequal amounts, the same
    cash direction, a zero movement, a mismatched currency, or one account."""


class StatementTransferBlocked(StatementTransferError):
    """The pair is one settlement, but its mapping or its dates are not accepted for
    an ordinary posting: it goes to a reviewed resolution instead."""


class StatementTransferClaimConflict(StatementTransferError):
    """One of these movements is already resolved, one settlement side is already
    claimed, or this statement row is already evidence for another event."""


class StatementTransferStalePreview(StatementTransferError):
    """The pair, its accounts, checkpoints, periods, claims or source rows no longer
    match the digest the owner reviewed."""


class StatementTransferReplayConflict(StatementTransferError):
    """This request id already confirmed something else, including an existing-event
    match: one request id cannot mean both a match and a transfer."""


class StatementTransferRace(StatementTransferError):
    """Concurrent writes kept refusing this unit of work; nothing was written."""


@dataclass(frozen=True)
class TransferPreview:
    """What the owner reviews before pairing two movements as one settlement."""

    first_movement_id: int
    second_movement_id: int
    out_movement_id: int
    in_movement_id: int
    out_account_id: int
    in_account_id: int
    settlement_date: str
    out_statement_date: str
    in_statement_date: str
    gross_cents: int
    currency: str
    event_key: str
    revision: int
    kind: str
    mapping: str
    adapter: str
    no_business_posting: bool
    expected_lines: tuple
    accounts: tuple
    checkpoints: dict
    periods: tuple
    source_rows: dict
    claims: dict
    posting_lineage: tuple
    date_review: tuple
    notes: tuple
    digest: str

    def as_dict(self) -> dict:
        return {
            "first_movement_id": self.first_movement_id,
            "second_movement_id": self.second_movement_id,
            "out_movement_id": self.out_movement_id, "in_movement_id": self.in_movement_id,
            "out_account_id": self.out_account_id, "in_account_id": self.in_account_id,
            "settlement_date": self.settlement_date,
            "out_statement_date": self.out_statement_date,
            "in_statement_date": self.in_statement_date,
            "gross_cents": self.gross_cents, "currency": self.currency,
            "event_key": self.event_key, "revision": self.revision, "kind": self.kind,
            "mapping": self.mapping, "adapter": self.adapter,
            "no_business_posting": self.no_business_posting,
            "expected_lines": [dict(line) for line in self.expected_lines],
            "accounts": [dict(item) for item in self.accounts],
            "checkpoints": {key: (dict(value) if value else None)
                            for key, value in self.checkpoints.items()},
            "periods": [dict(item) for item in self.periods],
            "source_rows": {str(key): [dict(row) for row in rows]
                            for key, rows in self.source_rows.items()},
            "claims": dict(self.claims),
            "posting_lineage": [dict(item) for item in self.posting_lineage],
            "date_review": [dict(item) for item in self.date_review],
            "notes": list(self.notes), "digest": self.digest,
        }


@dataclass(frozen=True)
class TransferResult:
    """What one pairing did — or, on a replay, what it already did."""

    request_id: str
    event_key: str
    revision: int
    posting_record_id: int
    mapping: str
    no_business_posting: bool
    out_movement_id: int
    in_movement_id: int
    settlement_date: str
    gross_cents: int
    resolutions: tuple
    preview_digest: str
    request_digest: str
    facts_digest: str
    evidence_refs: tuple
    attached_rows: tuple
    replayed: bool

    def as_dict(self) -> dict:
        return {
            "request_id": self.request_id, "event_key": self.event_key,
            "revision": self.revision, "posting_record_id": self.posting_record_id,
            "mapping": self.mapping, "no_business_posting": self.no_business_posting,
            "out_movement_id": self.out_movement_id,
            "in_movement_id": self.in_movement_id,
            "settlement_date": self.settlement_date, "gross_cents": self.gross_cents,
            "resolutions": [dict(item) for item in self.resolutions],
            "preview_digest": self.preview_digest, "request_digest": self.request_digest,
            "facts_digest": self.facts_digest,
            "evidence_refs": [dict(ref) for ref in self.evidence_refs],
            "attached_rows": list(self.attached_rows), "replayed": self.replayed,
        }


# --- public entry points ------------------------------------------------------

def prepare_transfer(first_movement_id, second_movement_id, *, settlement_date
                     ) -> TransferPreview:
    """Return the one settlement these two movements describe, with its review digest."""
    settlement = _clean_settlement_date(settlement_date)
    first = _load_movement(first_movement_id)
    second = _load_movement(second_movement_id)
    state = _read_state(first, second, settlement)
    return _preview(first, second, settlement, state)


def confirm_transfer(first_movement_id, second_movement_id, *, settlement_date,
                     request_id, actor, reason, expected_digest) -> TransferResult:
    """Pair two movements as one settlement, post it once, and link both register sides."""
    settlement = _clean_settlement_date(settlement_date)
    request_uuid = _clean_request_id(request_id)
    actor_name = _clean_actor(actor)
    reason_text = _clean_reason(reason)
    digest = _clean_digest(expected_digest, "expected_digest")
    request_digest = _request_digest(
        first_movement_id=first_movement_id, second_movement_id=second_movement_id,
        settlement_date=settlement, request_uuid=request_uuid, actor=actor_name,
        reason=reason_text, expected_digest=digest)

    last_error = None
    waited = 0.0
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return _confirm_once(
                first_movement_id, second_movement_id, settlement,
                request_uuid=request_uuid, actor_name=actor_name,
                reason_text=reason_text, expected_digest=digest,
                request_digest=request_digest)
        except OperationalError as exc:
            if not db_conflicts.is_serialization_conflict(exc):
                raise
            last_error = exc
        except IntegrityError as exc:
            if not (_is_movement_claim_collision(exc) or _is_request_claim_collision(exc)
                    or _is_event_side_collision(exc)):
                raise
            last_error = exc
        if attempt < MAX_ATTEMPTS:
            delay = min(RETRY_BACKOFF_SECONDS * attempt, RETRY_BACKOFF_MAX_SECONDS)
            waited += delay
            time.sleep(delay)

    raise StatementTransferRace(
        f"the paired-transfer confirmation for request {request_uuid} was refused "
        f"{MAX_ATTEMPTS} times by concurrent writes to this register, after a bounded "
        f"wait of {waited:.2f}s: nothing was written, so review the current register "
        "and confirm the pairing again.") from last_error


# --- one unit of work ---------------------------------------------------------

def _confirm_once(first_movement_id, second_movement_id, settlement, *, request_uuid,
                  actor_name, reason_text, expected_digest, request_digest
                  ) -> TransferResult:
    with transaction.atomic():
        # A request that already has a claim is answered from that claim before
        # anything else is re-read: the first confirmation changes what both
        # movements now preview as, so a retry is recognised by its own recorded
        # request digest. Both settlement sides are checked, and so is any claim of
        # another kind under this request id.
        recorded = list(StatementMovementResolution.objects.filter(
            request_id=request_uuid).order_by("side", "id"))
        if recorded:
            return _replay_or_refuse(recorded, request_uuid=request_uuid,
                                     request_digest=request_digest)

        first = _load_movement(first_movement_id)
        second = _load_movement(second_movement_id)
        state = _read_state(first, second, settlement)
        preview = _preview(first, second, settlement, state)
        if preview.digest != expected_digest:
            raise StatementTransferStalePreview(
                f"movements {first_movement_id} and {second_movement_id} no longer "
                f"preview as the pairing this confirmation was asked to apply: "
                f"expected digest {expected_digest}, the current preview is "
                f"{preview.digest}. Review the current pairing and confirm that "
                "digest instead.")

        # One settlement, posted once, before either claim is written: a lost claim
        # or a refused evidence link rolls the posting back with it, so no journal
        # line is ever left without both register sides claimed.
        result = _post_settlement(state, actor=actor_name, reason=reason_text)
        posting_record = PostingRecord.objects.get(
            event_key=state["event_key"], revision=state["revision"])

        resolutions = []
        for movement, side in ((state["out"], RESOLUTION_SIDE_OUT),
                               (state["in"], RESOLUTION_SIDE_IN)):
            # Claim uniqueness is decided by the database inside this transaction. A
            # lost claim rolls the whole unit back, and the error reaches the caller,
            # which classifies the expected collision and retries: the lookup above
            # then replays the claim the winner committed, or the re-read reports the
            # conflict as what it is.
            resolutions.append(StatementMovementResolution.objects.create(
                movement=movement, kind=MOVEMENT_RESOLUTION_TRANSFER, side=side,
                event_key=state["event_key"], revision=state["revision"],
                posting=posting_record, request_id=request_uuid, actor=actor_name,
                reason=reason_text, preview_digest=preview.digest,
                request_digest=request_digest,
                facts_digest=_facts_digest(state, movement, side)))

        refs = _csv_refs(state)
        for ref in refs:
            # One link per accepted occurrence of either register side, individually.
            # A failed link aborts the whole unit: a settlement is never left posted
            # with only one of its two statement sides attached.
            posting.link_evidence(state["event_key"], state["revision"], ref)

        # The period consequence belongs to this same unit of work: a settlement is
        # never left posted over a reviewed statement period that still claims to be
        # reviewed, and a recheck mark or impact that fails rolls the journal, both
        # claims and every link back with it.
        _record_period_consequence(state, actor=actor_name, reason=reason_text)

        return _result(state, posting_record=posting_record, resolutions=resolutions,
                       preview_digest=preview.digest, request_digest=request_digest,
                       attached=tuple(row["row"] for row in _all_source_rows(state)),
                       replayed=False)


def _replay_or_refuse(recorded, *, request_uuid, request_digest) -> TransferResult:
    ours = [row for row in recorded if row.kind == MOVEMENT_RESOLUTION_TRANSFER]
    if ours and all(row.request_digest == request_digest for row in ours):
        return _result_from_claim(ours, replayed=True)
    other = [row for row in recorded if row.kind != MOVEMENT_RESOLUTION_TRANSFER]
    if other and not ours:
        label = ("existing-event match" if other[0].kind == MOVEMENT_RESOLUTION_EXISTING
                 else f"{other[0].kind} resolution")
        raise StatementTransferReplayConflict(
            f"request {request_uuid} already confirmed an {label} "
            f"(movement {other[0].movement_id} as {other[0].event_key} revision "
            f"{other[0].revision}): one request id cannot mean both a match and a "
            "paired transfer, so this pairing needs its own request id.")
    raise StatementTransferReplayConflict(
        f"request {request_uuid} already confirmed something else (recorded request "
        f"digest {recorded[0].request_digest}, this one is different): one request id "
        "cannot mean two different pairings.")


def _post_settlement(state, *, actor, reason):
    """Post the reviewed settlement exactly once, through its accepted adapter."""
    mapping = state["mapping"]
    out, inn = state["out"], state["in"]
    common = {
        "event_key": state["event_key"],
        "amount_cents": state["gross_cents"],
        "currency": state["currency"],
        "actor": actor,
        "reason": reason,
        "revision": state["revision"],
    }
    if mapping == MAPPING_RESERVE:
        return lm.post_reserve_transfer(
            transfer_date=state["settlement_date"], from_account=out.account,
            to_account=inn.account, source_refs=_movement_refs(state), **common)
    if mapping == MAPPING_CARD_SETTLEMENT:
        return lm.post_card_settlement(
            settlement_date=state["settlement_date"], card_account=inn.account,
            from_account=out.account, source_refs=_movement_refs(state), **common)
    if mapping == MAPPING_CONTRIBUTION:
        return lm.post_owner_contribution(
            transfer_date=state["settlement_date"], business_account=inn.account,
            source_refs=_movement_refs(state), **common)
    if mapping == MAPPING_DRAW:
        return lm.post_owner_draw(
            transfer_date=state["settlement_date"], business_account=out.account,
            source_refs=_movement_refs(state), **common)
    # A wholly personal settlement is an explicit no-business-posting decision
    # (M0_ACCOUNTING_CONTRACT 2). post_personal_only carries no source refs: the
    # statement rows of both sides are attached as csv_row evidence below.
    return lm.post_personal_only(
        event_key=state["event_key"], event_date=state["settlement_date"],
        actor=actor, reason=reason, revision=state["revision"])


def _result(state, *, posting_record, resolutions, preview_digest, request_digest,
            attached, replayed) -> TransferResult:
    return _build_result(
        event_key=state["event_key"], revision=state["revision"],
        mapping=state["mapping"], no_business_posting=state["no_business_posting"],
        out_movement_id=state["out"].pk, in_movement_id=state["in"].pk,
        settlement_date=state["settlement_date"], gross_cents=state["gross_cents"],
        posting_record=posting_record, resolutions=resolutions,
        preview_digest=preview_digest, request_digest=request_digest,
        facts_digest=_facts_digest(state, state["out"], RESOLUTION_SIDE_OUT),
        attached=attached, replayed=replayed)


def _result_from_claim(resolutions, *, replayed) -> TransferResult:
    rows = sorted(resolutions, key=lambda row: (row.side, row.id))
    first = rows[0]
    posting_record = first.posting
    snapshot = posting_record.fact_snapshot or {}
    sides = {row.side: row.movement_id for row in rows}
    out_id = sides.get(RESOLUTION_SIDE_OUT, first.movement_id)
    in_id = sides.get(RESOLUTION_SIDE_IN, first.movement_id)
    return _build_result(
        event_key=first.event_key, revision=first.revision,
        mapping=_mapping_from_claims(rows),
        no_business_posting=posting_record.entry_id is None,
        out_movement_id=out_id, in_movement_id=in_id,
        settlement_date=snapshot.get("economic_date"),
        gross_cents=max((line[2] for line in snapshot.get("lines", [])), default=0),
        posting_record=posting_record, resolutions=rows,
        preview_digest=first.preview_digest, request_digest=first.request_digest,
        facts_digest=first.facts_digest, attached=(), replayed=replayed)


def _mapping_from_claims(resolutions):
    """Which accepted mapping a recorded pairing used, read from its two claims."""
    sides = {row.side: row for row in resolutions}
    out_row = sides.get(RESOLUTION_SIDE_OUT)
    in_row = sides.get(RESOLUTION_SIDE_IN)
    if out_row is None or in_row is None:
        return None
    try:
        return _mapping_for(out_row.movement.account, in_row.movement.account)[0]
    except StatementTransferError:
        return None


def _build_result(*, event_key, revision, mapping, no_business_posting,
                  out_movement_id, in_movement_id, settlement_date, gross_cents,
                  posting_record, resolutions, preview_digest, request_digest,
                  facts_digest, attached, replayed) -> TransferResult:
    links = EvidenceLink.objects.filter(
        posting_record_id=posting_record.pk).order_by("created_at", "id")
    return TransferResult(
        request_id=str(resolutions[0].request_id), event_key=event_key,
        revision=revision, posting_record_id=posting_record.pk,
        mapping=mapping, no_business_posting=no_business_posting,
        out_movement_id=out_movement_id, in_movement_id=in_movement_id,
        settlement_date=_iso(settlement_date), gross_cents=gross_cents,
        resolutions=tuple({
            "resolution_id": row.pk, "movement_id": row.movement_id, "side": row.side,
            "kind": row.kind, "event_key": row.event_key, "revision": row.revision,
            "request_id": str(row.request_id),
        } for row in resolutions),
        preview_digest=preview_digest, request_digest=request_digest,
        facts_digest=facts_digest,
        evidence_refs=tuple({"kind": link.kind, "ref": link.ref} for link in links),
        attached_rows=attached, replayed=replayed)
# --- the reviewed state and its digest ----------------------------------------

def _read_state(first, second, settlement) -> dict:
    if first.pk == second.pk:
        raise StatementTransferIncompatible(
            f"movement {first.pk} cannot be paired with itself: one settlement needs two "
            "distinct register movements.")
    if first.account_id == second.account_id:
        raise StatementTransferIncompatible(
            f"movements {first.pk} and {second.pk} both belong to {first.account.name}: a "
            "transfer is between two distinct tracked accounts, never two movements of one "
            "account's own register.")
    if first.currency != second.currency:
        raise StatementTransferIncompatible(
            f"movement {first.pk} is {first.currency} and movement {second.pk} is "
            f"{second.currency}: one settlement cannot mix currencies, and no conversion rate "
            "is invented here.")

    side_of = {movement.pk: _cash_side(movement) for movement in (first, second)}
    outs = [m for m in (first, second) if side_of[m.pk] == RESOLUTION_SIDE_OUT]
    ins = [m for m in (first, second) if side_of[m.pk] == RESOLUTION_SIDE_IN]
    if len(outs) != 1 or len(ins) != 1:
        pair = outs if outs else ins
        if outs:
            detail = (f"both movements take money out of their own account "
                      f"({pair[0].amount_cents} and {pair[1].amount_cents} cents): two "
                      "withdrawals are two events, not one settlement between accounts")
        else:
            detail = (f"both movements bring money into their own account "
                      f"({pair[0].amount_cents} and {pair[1].amount_cents} cents): two deposits "
                      "are two events, not one settlement between accounts")
        raise StatementTransferIncompatible(
            f"movements {first.pk} and {second.pk} do not oppose each other: {detail}. Pair one "
            "movement that leaves its account with one that enters its account.")
    out, inn = outs[0], ins[0]
    if abs(out.amount_cents) != abs(inn.amount_cents):
        raise StatementTransferIncompatible(
            f"movement {out.pk} moves {out.amount_cents} cents and movement {inn.pk} moves "
            f"{inn.amount_cents} cents: a paired settlement is equal on both register sides, so "
            "an unequal pair is reviewed as its own events instead.")
    gross = abs(out.amount_cents)
    mapping, no_business_posting = _mapping_for(out.account, inn.account)
    event_key = _settlement_event_key(first, second)

    accounts = [_account_facts(fa) for fa in (out.account, inn.account)]
    checkpoints, periods = _coverage(out, inn, mapping, settlement)
    rechecks = _reconciled_ranges(out, inn, settlement)
    source_rows = {movement.pk: _accepted_source_rows(movement)
                   for movement in (out, inn)}
    claims = _claim_facts(first, second, event_key)
    _require_rows_unclaimed(source_rows, event_key)

    lineage = [{
        "revision": record.revision, "status": record.status,
        "entry_id": record.entry_id,
        "economic_date": (record.fact_snapshot or {}).get("economic_date"),
        "evidence_refs": sorted(
            f"{link.kind}:{link.ref}"
            for link in EvidenceLink.objects.filter(posting_record=record)),
    } for record in PostingRecord.objects.filter(
        event_key=event_key).order_by("revision")]

    date_review = tuple(
        {"side": side_of[movement.pk], "movement": movement.pk,
         "account": movement.account_id,
         "statement_date": movement.statement_date.isoformat(),
         "settlement_date": settlement.isoformat()}
        for movement in (out, inn) if movement.statement_date != settlement)

    return {
        "out": out, "in": inn, "gross_cents": gross, "currency": first.currency,
        "mapping": mapping, "no_business_posting": no_business_posting,
        "event_key": event_key, "revision": 1, "settlement_date": settlement,
        "accounts": accounts, "checkpoints": checkpoints, "periods": periods,
        "rechecks": rechecks,
        "source_rows": source_rows, "claims": claims, "posting_lineage": lineage,
        "date_review": date_review,
    }


def _cash_side(movement) -> str:
    """Which settlement side this movement is, in its own account's convention.

    A cash movement that lowers the balance sent the money; a card movement that lowers
    what is owed received it: each movement is projected into signed cash direction by
    inverting a card movement, so a payment from checking to a card is two negative
    original amounts. Asset and liability signs are never added directly. A card charge
    raises what is owed: it is spending, never a sending side.
    """
    account = movement.account
    if account.account_type in CASH_TYPES:
        if movement.amount_cents == 0:
            raise StatementTransferIncompatible(
                f"movement {movement.pk} records a verified zero balance change: it is a real "
                "no-change record, so it cannot be one side of a settlement.")
        return RESOLUTION_SIDE_OUT if movement.amount_cents < 0 else RESOLUTION_SIDE_IN
    if account.account_type == ACCOUNT_TYPE_CREDIT_CARD:
        if movement.amount_cents == 0:
            raise StatementTransferIncompatible(
                f"movement {movement.pk} records a verified zero balance change: it is a real "
                "no-change record, so it cannot be one side of a settlement.")
        if movement.amount_cents > 0:
            raise StatementTransferIncompatible(
                f"movement {movement.pk} raises what {account.name} owes by "
                f"{movement.amount_cents} cents: a card charge is spending, recorded through "
                "the reviewed expense path, and is never the sending side of a transfer. Only a "
                "movement that lowers the card balance pairs as a settlement.")
        return RESOLUTION_SIDE_IN
    raise StatementTransferBlocked(
        f"{account.name} is a {account.account_type} account: this contract maps transfers "
        "between tracked cash accounts and card liabilities only, so this pairing goes to a "
        "reviewed resolution instead of an assumed mapping.")


def _mapping_for(out_account, in_account):
    """The accepted adapter for this pair, and whether it posts nothing.

    Rule 3 keeps a transfer between tracked accounts out of income and expense. Rule 4
    keeps business purpose independent of payment source: personal money into a business
    account is an owner contribution, business money into a personal account is an owner
    draw, and a wholly personal settlement is an explicit no-post decision.
    """
    out_business = out_account.ownership == OWNERSHIP_BUSINESS
    out_personal = out_account.ownership == OWNERSHIP_PERSONAL
    in_business = in_account.ownership == OWNERSHIP_BUSINESS
    in_personal = in_account.ownership == OWNERSHIP_PERSONAL
    if not (out_business or out_personal) or not (in_business or in_personal):
        raise StatementTransferBlocked(
            f"{out_account.name} or {in_account.name} is not business- or personal-owned: the "
            "accepted owner flows are between business and personal accounts, so an "
            "unclassified account goes to a reviewed resolution before any posting.")
    if in_account.account_type == ACCOUNT_TYPE_CREDIT_CARD:
        if in_business:
            return MAPPING_CARD_SETTLEMENT, False
        if out_business:
            raise StatementTransferBlocked(
                f"{out_account.name} is a business account and {in_account.name} is a personal "
                "card: business money reaching a personal card has an uncertain business purpose "
                "(rule 4), so it is never posted as a transfer. Route it to the reviewed "
                "classification path with an exact split.")
        return MAPPING_PERSONAL_NO_POST, True
    if out_business and in_business:
        return MAPPING_RESERVE, False
    if out_business and in_personal:
        return MAPPING_DRAW, False
    if out_personal and in_business:
        return MAPPING_CONTRIBUTION, False
    return MAPPING_PERSONAL_NO_POST, True


def _settlement_event_key(first, second) -> str:
    """One stable settlement identity for these two movements, in any naming order."""
    lo, hi = sorted([first.pk, second.pk])
    return f"evt-transfer-{lo}-{hi}"


def _account_facts(fa) -> dict:
    ledger_account = LedgerAccount.objects.filter(source_account=fa).first()
    return {
        "id": fa.pk, "name": fa.name, "account_type": fa.account_type,
        "ownership": fa.ownership, "currency": fa.currency,
        "ledger_code": ledger_account.code if ledger_account is not None else f"FA-{fa.pk}",
        "ledger_linked": ledger_account is not None,
    }


def _ledger_code(fa) -> str:
    """The stable ledger code this account's line posts against.

    ``ledger.ensure_chart`` links a business-owned account to ``FA-{account id}``, and the
    adapter performs that linking at confirmation; a preview reports the same stable code
    without creating anything.
    """
    ledger_account = LedgerAccount.objects.filter(source_account=fa).first()
    return ledger_account.code if ledger_account is not None else f"FA-{fa.pk}"


def _expected_lines(state) -> tuple:
    """The exact journal lines the accepted adapter will post, in adapter order."""
    mapping = state["mapping"]
    out, inn = state["out"], state["in"]
    gross, currency = state["gross_cents"], state["currency"]
    out_code = _ledger_code(out.account)
    in_code = _ledger_code(inn.account)
    if mapping == MAPPING_RESERVE:
        return ({"code": in_code, "direction": "debit", "amount_cents": gross,
                 "currency": currency, "memo": "reserve in"},
                {"code": out_code, "direction": "credit", "amount_cents": gross,
                 "currency": currency, "memo": "reserve out"})
    if mapping == MAPPING_CARD_SETTLEMENT:
        lines = [{"code": in_code, "direction": "debit", "amount_cents": gross,
                  "currency": currency, "memo": "card settlement"}]
        if out.account.ownership == OWNERSHIP_BUSINESS:
            lines.append({"code": out_code, "direction": "credit", "amount_cents": gross,
                          "currency": currency, "memo": "business cash"})
        else:
            lines.append({"code": lm.CODE_OWNER_CONTRIBUTIONS, "direction": "credit",
                          "amount_cents": gross, "currency": currency, "memo": "owner funding"})
        return tuple(lines)
    if mapping == MAPPING_CONTRIBUTION:
        return ({"code": in_code, "direction": "debit", "amount_cents": gross,
                 "currency": currency, "memo": "owner contribution in"},
                {"code": lm.CODE_OWNER_CONTRIBUTIONS, "direction": "credit",
                 "amount_cents": gross, "currency": currency, "memo": "owner contribution"})
    if mapping == MAPPING_DRAW:
        return ({"code": lm.CODE_OWNER_DRAWS, "direction": "debit", "amount_cents": gross,
                 "currency": currency, "memo": "owner draw"},
                {"code": out_code, "direction": "credit", "amount_cents": gross,
                 "currency": currency, "memo": "business cash out"})
    return ()


def _coverage(out, inn, mapping, settlement):
    """Both register dates and the posting date against locks and verified checkpoints.

    A lock belongs to one account's own statement period, so each register date is
    guarded by the lock of the account that row was read from, and the shared
    settlement (posting) date — which lands on both accounts the journal moves —
    is guarded by both accounts' locks. A formally locked statement range is never
    paired through silently. A pairing landing on or inside a verified opening
    checkpoint would post inside an already-verified window: it needs the reviewed
    bridge path, and nothing here builds one automatically. Only an account whose
    ledger balance this settlement moves is checkpoint-guarded; the other side's
    checkpoint is reported as a fact, never a blocker.
    """
    posted = _posted_accounts(mapping, out, inn)
    checkpoints: dict = {}
    periods: list = []
    for movement, side in ((out, RESOLUTION_SIDE_OUT), (inn, RESOLUTION_SIDE_IN)):
        account = movement.account
        dates = sorted({movement.statement_date, settlement})
        overlapping = list(StatementReconciliation.objects.filter(
            account_id=account.pk, period_start__lte=max(dates),
            period_end__gte=min(dates)).order_by("period_start", "id"))
        for row in overlapping:
            periods.append({
                "account": account.pk, "reconciliation_id": row.pk,
                "period_start": row.period_start.isoformat(),
                "period_end": row.period_end.isoformat(), "status": row.status,
            })
            if row.status != RECONCILIATION_LOCKED:
                continue
            for moment in dates:
                if row.period_start <= moment <= row.period_end:
                    label = ("settlement date" if moment == settlement
                             else f"{side} statement date")
                    raise StatementTransferBlocked(
                        f"{label} {moment.isoformat()} falls inside the locked statement "
                        f"reconciliation of {account.name} {row.period_start}..{row.period_end}: "
                        "a formally locked range is never paired through silently, so correct "
                        "it through the reviewed correction path first.")
        normalized = _normalize_checkpoint(ledger_cutover.current_checkpoint_state(account))
        checkpoints[str(account.pk)] = normalized
        if account.pk not in posted or normalized is None:
            continue
        if not normalized["is_checkpoint"] or normalized["closing_date"] is None:
            continue
        closing = date.fromisoformat(normalized["closing_date"])
        for moment in dates:
            if moment <= closing:
                label = ("settlement date" if moment == settlement
                         else f"{side} statement date")
                raise StatementTransferBlocked(
                    f"{label} {moment.isoformat()} is on or before the verified opening "
                    f"checkpoint of {account.name} (checkpoint revision "
                    f"{normalized['revision']} closes {normalized['closing_date']}): history "
                    "inside an already-verified window is never posted as a new ordinary entry. "
                    "Pair it through the reviewed bridge path (ledger_cutover.reanchor or "
                    "reviewed backfill), never an automatic bridge.")
    return checkpoints, periods


def _posted_accounts(mapping, out, inn) -> set:
    """Which register accounts this settlement's journal lines actually move."""
    if mapping == MAPPING_RESERVE:
        return {out.account_id, inn.account_id}
    if mapping == MAPPING_CARD_SETTLEMENT:
        moved = {inn.account_id}
        if out.account.ownership == OWNERSHIP_BUSINESS:
            moved.add(out.account_id)
        return moved
    if mapping == MAPPING_CONTRIBUTION:
        return {inn.account_id}
    if mapping == MAPPING_DRAW:
        return {out.account_id}
    return set()


def _normalize_checkpoint(state):
    if state is None:
        return None
    return {
        "revision": state["revision"], "has_journal": state["has_journal"],
        "is_checkpoint": state["is_checkpoint"],
        "closing_date": state["closing_date"].isoformat() if state["closing_date"] else None,
        "closing_balance_cents": state["closing_balance_cents"],
    }


def _reconciled_ranges(out, inn, settlement):
    """Every reviewed statement range this pairing's dates land on, per register side.

    Each side is tested at its own statement date and at the separately reviewed
    settlement date: those are the dates this settlement actually lands on, and a
    reviewed range containing either one is a fact this confirmation changes. Both
    register sides are covered whatever the journal moves — including a wholly
    personal pairing that posts no journal line at all, whose two register claims
    still sit inside their accounts' reviewed periods. A formally locked range never
    reaches here: ``_coverage`` refused the pairing before confirmation could.
    """
    touched: dict = {}
    for movement, side in ((out, RESOLUTION_SIDE_OUT), (inn, RESOLUTION_SIDE_IN)):
        account = movement.account
        for moment in (movement.statement_date, settlement):
            rows = StatementReconciliation.objects.filter(
                account_id=account.pk, period_start__lte=moment,
                period_end__gte=moment).order_by("period_start", "id")
            for row in rows:
                entry = touched.get(row.pk)
                if entry is None:
                    touched[row.pk] = {
                        "row": row, "account": account.pk, "name": account.name,
                        "side": side, "code": _ledger_code(account),
                        "period_start": row.period_start.isoformat(),
                        "period_end": row.period_end.isoformat(), "status": row.status,
                    }
    return list(touched.values())


def _record_period_consequence(state, *, actor, reason) -> None:
    """Move each reviewed range this pairing lands on to Needs Recheck and record the
    PeriodImpact, inside the same transaction as the posting, claims and links.

    The accepted M4 helpers do the work: ``ledger_corrections._mark_recheck`` copies
    the prior review — status, reviewer, timestamp, note — into ``prior_review``
    before flipping a reconciled range to Needs Recheck, and never rewrites a review
    that already awaits recheck; ``ledger_corrections._record_impact`` writes one
    ``(event_key, revision)`` impact, so a replayed request cannot duplicate it.
    The impact names the accounts this pairing actually touches: every code its
    journal lines move, plus the stable code of each affected register account (the
    code the preview reports for it, which is all a personal account has). The date
    span covers both statement dates and the settlement date, because each of them
    was tested against those periods.
    """
    touched = state["rechecks"]
    if not touched:
        return
    ledger_corrections._mark_recheck([item["row"] for item in touched], PERIOD_ALIAS)
    codes = {line["code"] for line in _expected_lines(state)}
    codes.update(item["code"] for item in touched)
    moments = [state["out"].statement_date, state["in"].statement_date,
               state["settlement_date"]]
    ledger_corrections._record_impact(
        state["event_key"], state["revision"], IMPACT_STRATEGY, actor, reason,
        sorted(codes), min(moments), max(moments), PERIOD_ALIAS)


def _claim_facts(first, second, event_key) -> dict:
    own = StatementMovementResolution.objects.filter(
        movement__in=[first, second]).select_related("movement").order_by("movement_id")
    for row in own:
        raise StatementTransferClaimConflict(
            f"movement {row.movement_id} is already resolved as {row.event_key} revision "
            f"{row.revision} ({row.kind}/{row.side}) by request {row.request_id}: a movement "
            "has one current claim, and a matched expense is never repurposed as a transfer. "
            "Review that claim instead of pairing the movement a second time.")
    sides = StatementMovementResolution.objects.filter(event_key=event_key).order_by("side")
    for row in sides:
        raise StatementTransferClaimConflict(
            f"the {row.side} side of settlement {event_key} is already claimed by movement "
            f"{row.movement_id}: one settlement side belongs to one register movement, so "
            "review the recorded pairing instead of claiming it again.")
    return {"movement_claims": [], "side_claims": [],
            "request_claims": []}


def _require_rows_unclaimed(source_rows, event_key) -> None:
    """Statement evidence already applied to another event is a review conflict."""
    refs = [str(item["row"]) for rows in source_rows.values() for item in rows]
    if not refs:
        return
    links = EvidenceLink.objects.filter(
        kind="csv_row", ref__in=refs).select_related("posting_record").order_by("id")
    foreign = [link for link in links if link.posting_record.event_key != event_key]
    if foreign:
        detail = ", ".join(f"row {link.ref} of {link.posting_record.event_key} revision "
                           f"{link.posting_record.revision}" for link in foreign)
        raise StatementTransferClaimConflict(
            f"statement evidence already links these movements to another event ({detail}): "
            "one statement row is evidence for one settlement, so that is a review conflict "
            "between register movements, never a claim to reuse.")


def _accepted_source_rows(movement):
    """Every accepted occurrence of this movement, canonical row first."""
    rows = [{"row": movement.original_row_id, "kind": "original"}]
    for source in StatementMovementSource.objects.filter(
            movement=movement).select_related("source_row").order_by("id"):
        if source.source_row_id != movement.original_row_id:
            rows.append({"row": source.source_row_id, "kind": source.kind})
    return rows


def _all_source_rows(state):
    return [item for movement in (state["out"], state["in"])
            for item in state["source_rows"][movement.pk]]


def _csv_refs(state):
    return tuple({"kind": "csv_row", "ref": str(item["row"])}
                 for item in _all_source_rows(state))


def _movement_refs(state):
    return [{"kind": "statement_movement", "ref": str(movement.pk)}
            for movement in (state["out"], state["in"])]
# --- the preview and its digests ----------------------------------------------

def _preview(first, second, settlement, state) -> TransferPreview:
    ids = sorted([first.pk, second.pk])
    expected = _expected_lines(state)
    notes = _mapping_notes(state, expected)
    notes.extend(_recheck_notes(state))
    payload = _preview_payload(first, second, settlement, state, expected, notes)
    return TransferPreview(
        first_movement_id=ids[0], second_movement_id=ids[1],
        out_movement_id=state["out"].pk, in_movement_id=state["in"].pk,
        out_account_id=state["out"].account_id, in_account_id=state["in"].account_id,
        settlement_date=settlement.isoformat(),
        out_statement_date=state["out"].statement_date.isoformat(),
        in_statement_date=state["in"].statement_date.isoformat(),
        gross_cents=state["gross_cents"], currency=state["currency"],
        event_key=state["event_key"], revision=state["revision"],
        kind=MOVEMENT_RESOLUTION_TRANSFER, mapping=state["mapping"],
        adapter=ADAPTERS[state["mapping"]],
        no_business_posting=state["no_business_posting"],
        expected_lines=tuple(expected), accounts=tuple(state["accounts"]),
        checkpoints=dict(state["checkpoints"]), periods=tuple(state["periods"]),
        source_rows=dict(state["source_rows"]), claims=dict(state["claims"]),
        posting_lineage=tuple(state["posting_lineage"]),
        date_review=tuple(state["date_review"]), notes=tuple(notes),
        digest=_digest(payload))


def _mapping_notes(state, expected) -> list:
    """Plain-language explanation of exactly what this pairing will do."""
    out, inn = state["out"], state["in"]
    notes = [
        f"{out.amount_cents} cents leaves {out.account.name} (movement {out.pk}, "
        f"{out.statement_date}) and {inn.amount_cents} cents enters {inn.account.name} "
        f"(movement {inn.pk}, {inn.statement_date}); both original statement dates are "
        "preserved and the settlement date "
        f"{state['settlement_date']} is reviewed separately."]
    if state["mapping"] == MAPPING_RESERVE:
        notes.append("A transfer between two tracked business accounts moves an asset only: "
                     "it is neither income nor an operating expense (rule 3).")
    elif state["mapping"] == MAPPING_CARD_SETTLEMENT:
        if out.account.ownership == OWNERSHIP_BUSINESS:
            notes.append("Paying the business card liability from a business account reduces "
                         "what is owed and the cash balance: it is not a second expense.")
        else:
            notes.append("Paying the business card liability from a personal account credits "
                         "Owner Contribution: no business cash asset moves, because business "
                         "purpose is independent of payment source (rule 4).")
    elif state["mapping"] == MAPPING_CONTRIBUTION:
        notes.append("Personal money into a business account is an owner contribution, not "
                     "revenue.")
    elif state["mapping"] == MAPPING_DRAW:
        notes.append("Business money into a personal account is an owner draw, not an expense.")
    else:
        notes.append("Both sides are personal accounts: this records an explicit "
                     "no-business-posting decision with no journal line, so it never appears "
                     "in a business report.")
    for item in state["date_review"]:
        notes.append(
            f"The settlement date {item['settlement_date']} differs from the {item['side']} "
            f"statement date {item['statement_date']} of movement {item['movement']}: no "
            f"tolerance is assumed, so review the settlement date {item['settlement_date']} "
            "before confirming; it is bound into the confirmation digest.")
    for facts in state["accounts"]:
        if not facts["ledger_linked"] and facts["ownership"] == OWNERSHIP_BUSINESS:
            notes.append(f"{facts['name']} is not yet linked to its ledger account "
                         f"{facts['ledger_code']}: the accepted chart links it at confirmation.")
    for key, checkpoint in state["checkpoints"].items():
        if checkpoint and checkpoint["closing_date"]:
            notes.append(f"Account {key} has a verified opening checkpoint revision "
                         f"{checkpoint['revision']} closing {checkpoint['closing_date']}; this "
                         "pairing posts after it.")
    return notes


def _recheck_notes(state) -> list:
    """Plain-language statement of what confirming does to a reviewed statement range.

    A reconciled range is never left claiming to be reviewed underneath a new
    settlement: confirming moves it to Needs Recheck with the prior review retained
    and records this settlement as a period impact over the dates it lands on.
    """
    affected = [item for item in state["rechecks"]
                if item["status"] == RECONCILIATION_RECONCILED]
    if not affected:
        return []
    detail = ", ".join(f"{item['name']} {item['period_start']}..{item['period_end']}"
                       for item in affected)
    return [f"Confirming this pairing moves the reviewed statement range {detail} to Needs "
            "Recheck with the prior review retained, and records this settlement as a period "
            "impact over both statement dates and the settlement date. A reconciled range is "
            "never left claiming to be reviewed underneath a new settlement."]


def _preview_payload(first, second, settlement, state, expected, notes) -> dict:
    ids = sorted([first.pk, second.pk])
    return {
        "movements": {
            str(movement.pk): {
                "id": movement.pk, "account": movement.account_id,
                "statement_date": movement.statement_date.isoformat(),
                "signed_cents": movement.amount_cents, "currency": movement.currency,
                "original_row": movement.original_row_id,
                "side": (RESOLUTION_SIDE_OUT if movement.pk == state["out"].pk
                         else RESOLUTION_SIDE_IN),
            } for movement in (first, second)
        },
        "named": {"first": ids[0], "second": ids[1]},
        "settlement": {
            "event_key": state["event_key"], "revision": state["revision"],
            "kind": MOVEMENT_RESOLUTION_TRANSFER,
            "settlement_date": settlement.isoformat(),
            "gross_cents": state["gross_cents"], "currency": state["currency"],
            "out_movement": state["out"].pk, "in_movement": state["in"].pk,
        },
        "mapping": {
            "name": state["mapping"], "adapter": ADAPTERS[state["mapping"]],
            "no_business_posting": state["no_business_posting"],
            "expected_lines": [dict(line) for line in expected],
        },
        "accounts": [dict(item) for item in state["accounts"]],
        "checkpoints": {key: (dict(value) if value else None)
                        for key, value in state["checkpoints"].items()},
        "periods": [dict(item) for item in state["periods"]],
        "sources": {str(key): [dict(row) for row in rows]
                    for key, rows in state["source_rows"].items()},
        "claims": dict(state["claims"]),
        "posting_lineage": [dict(item) for item in state["posting_lineage"]],
        "date_review": [dict(item) for item in state["date_review"]],
        "notes": list(notes),
    }


def _facts_digest(state, movement, side) -> str:
    return _digest({
        "movement": {"id": movement.pk, "account": movement.account_id,
                     "signed_cents": movement.amount_cents,
                     "statement_date": movement.statement_date.isoformat(),
                     "currency": movement.currency},
        "event": {"event_key": state["event_key"], "revision": state["revision"],
                  "gross_cents": state["gross_cents"], "currency": state["currency"],
                  "settlement_date": state["settlement_date"].isoformat(),
                  "out_account": state["out"].account_id,
                  "in_account": state["in"].account_id,
                  "mapping": state["mapping"],
                  "no_business_posting": state["no_business_posting"]},
        "kind": MOVEMENT_RESOLUTION_TRANSFER, "side": side,
    })


def _request_digest(*, first_movement_id, second_movement_id, settlement_date,
                    request_uuid, actor, reason, expected_digest) -> str:
    return _digest({
        "movements": sorted([first_movement_id, second_movement_id]),
        "settlement_date": settlement_date.isoformat(), "request": str(request_uuid),
        "actor": actor, "reason": reason, "preview_digest": expected_digest,
    })


def _digest(payload) -> str:
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()
# --- request validation and conflict classification ---------------------------

def _load_movement(movement_id) -> StatementMovement:
    movement = (StatementMovement.objects.select_related("account", "original_row")
                .filter(pk=movement_id).first())
    if movement is None:
        raise StatementTransferMovementMissing(
            f"No statement movement with id {movement_id!r}.")
    return movement


def _clean_settlement_date(settlement_date) -> date:
    """The separately reviewed settlement date: a real date, never inferred.

    Neither register side implies it — a card settlement posts on the day the money
    settled, not necessarily the day the transfer left the checking account — so the
    owner names it, and the preview preserves both original statement dates beside it.
    """
    if isinstance(settlement_date, date):
        return settlement_date
    if isinstance(settlement_date, str) and settlement_date.strip():
        try:
            return date.fromisoformat(settlement_date.strip())
        except ValueError:
            pass
    raise StatementTransferRequestError(
        "pairing two movements needs the settlement date the owner reviewed: a real date "
        "(YYYY-MM-DD) chosen deliberately, because both original statement dates are "
        "preserved and neither one is assumed to be the settlement date")


def _clean_request_id(request_id) -> uuid.UUID:
    if isinstance(request_id, uuid.UUID):
        return request_id
    if isinstance(request_id, str) and request_id.strip():
        try:
            return uuid.UUID(request_id.strip())
        except ValueError:
            pass
    raise StatementTransferRequestError(
        "confirming a pairing needs a request_id: a UUID that identifies this confirmation, "
        "so a retried request is recognised instead of applied twice")


def _clean_actor(actor) -> str:
    if not isinstance(actor, str) or not actor.strip():
        raise StatementTransferRequestError(
            "confirming a pairing needs the actual actor: who confirmed this settlement")
    name = actor.strip()
    if len(name) > MAX_ACTOR_LENGTH:
        raise StatementTransferRequestError(
            f"the actor name is too long ({len(name)} characters, max {MAX_ACTOR_LENGTH})")
    if any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise StatementTransferRequestError(
            "the actor name cannot contain control characters")
    return name


def _clean_reason(reason) -> str:
    if not isinstance(reason, str) or not reason.strip():
        raise StatementTransferRequestError(
            "confirming a pairing needs the owner's reason: a settlement is a deliberate "
            "decision, recorded in their own words")
    return reason.strip()


def _clean_digest(value, field: str) -> str:
    if (isinstance(value, str) and len(value) == DIGEST_LENGTH
            and all(char in "0123456789abcdef" for char in value)):
        return value
    raise StatementTransferRequestError(
        f"{field} must be the 64-character SHA-256 digest of the pairing this confirmation "
        "binds to")


def _is_movement_claim_collision(exc) -> bool:
    text = db_conflicts.error_chain_text(exc)
    return "unique" in text and all(column in text for column in MOVEMENT_CLAIM_COLUMNS)


def _is_request_claim_collision(exc) -> bool:
    text = db_conflicts.error_chain_text(exc)
    return "unique" in text and all(column in text for column in REQUEST_CLAIM_COLUMNS)


def _is_event_side_collision(exc) -> bool:
    text = db_conflicts.error_chain_text(exc)
    return "unique" in text and all(column in text for column in EVENT_SIDE_COLUMNS)


def _iso(value):
    if value is None or isinstance(value, str):
        return value
    return value.isoformat()