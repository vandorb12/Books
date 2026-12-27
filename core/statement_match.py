"""M6-003 (evidence-only slice): confirm one register movement as one
already-recorded economic event, and attach statement-row evidence to that
event's exact reviewed posting revision.

Two public entry points, no UI, no endpoints, no transfers:

``prepare_existing_match(movement_id, kind, source_id)``
    Read the movement's existing-event candidates through
    ``statement_match_candidates.find_existing_candidates``, select the one the
    owner is looking at, and return it with a digest binding the movement, the
    candidate's normalized facts, the posting identity and lineage, the current
    claims, and this movement's accepted source rows. Only a compatible candidate
    is selectable; several agreeing candidates stay selectable individually, and
    nothing here chooses for the owner.

``confirm_existing_match(movement_id, kind, source_id, *, request_id, actor,
reason, expected_digest)``
    Re-derive that exact state inside one transaction, refuse anything that moved,
    record one ``StatementMovementResolution`` claim, and attach every currently
    accepted statement source row of the movement through
    ``posting.link_evidence``. No journal, posting, receipt, expense, refund or
    period row is created or edited, and the movement, its source rows and the
    posting are never mutated.

Claims are exclusive in the database: one movement holds one claim and one
``(event_key, side)`` holds one claim, so a second register movement cannot claim
the same settlement side. CSV evidence already attached to a row belonging to a
different movement is a review conflict, never a duplicate claim. Extra imports
can already corroborate a movement through ``StatementMovementSource`` provenance;
every accepted occurrence is attached, and a repeated attach is idempotent.

Still OPEN here: institution-specific candidate windows (a date difference is
reported in the preview and bound into the digest, never tolerated), the paired
transfer command (``kind=transfer``, ``side=out/in`` are reserved for it), and how
a wrong claim is corrected.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass

from django.conf import settings
from django.db import IntegrityError, OperationalError, transaction

from . import db_conflicts, posting
from .models import (
    MOVEMENT_RESOLUTION_EXISTING,
    MOVEMENT_RESOLUTION_TRANSFER,
    RESOLUTION_SIDE_SINGLE,
    EvidenceLink,
    PostingRecord,
    StatementImportRow,
    StatementMovement,
    StatementMovementResolution,
    StatementMovementSource,
)
from .statement_match_candidates import find_existing_candidates

DIGEST_LENGTH = 64
MAX_ACTOR_LENGTH = 150
MAX_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = float(getattr(
    settings, "STATEMENT_MATCH_RETRY_BACKOFF_SECONDS", 0.05))
RETRY_BACKOFF_MAX_SECONDS = float(getattr(
    settings, "STATEMENT_MATCH_RETRY_BACKOFF_MAX_SECONDS", 0.25))

RESOLUTION_TABLE = "ledger_statement_movement_resolution"
REQUEST_CLAIM_COLUMNS = (f"{RESOLUTION_TABLE}.request_id", f"{RESOLUTION_TABLE}.side")
EVENT_SIDE_COLUMNS = (f"{RESOLUTION_TABLE}.event_key", f"{RESOLUTION_TABLE}.side")


class StatementMatchError(Exception):
    """Base for every existing-match refusal."""


class StatementMatchRequestError(StatementMatchError):
    """The request is malformed, names a resolution kind this slice does not write,
    or names a source id this movement's candidates cannot identify."""


class StatementMatchMovementMissing(StatementMatchError):
    """No register movement has that id."""


class StatementMatchIncompatible(StatementMatchError):
    """The chosen candidate is not a compatible, currently posted event."""


class StatementMatchClaimConflict(StatementMatchError):
    """This movement is already resolved, this settlement side is already claimed,
    or statement evidence already links this event to another movement's row."""


class StatementMatchStalePreview(StatementMatchError):
    """The candidates, posting lineage, claims or source rows no longer match the
    digest the owner reviewed."""


class StatementMatchReplayConflict(StatementMatchError):
    """This request id already confirmed something else."""


class StatementMatchRace(StatementMatchError):
    """Concurrent writes kept refusing this unit of work; nothing was written."""


@dataclass(frozen=True)
class ExistingMatchPreview:
    """What the owner reviews before confirming one movement as one event."""

    movement_id: int
    account_id: int
    kind: str
    side: str
    source_id: int
    source_kind: str
    event_key: str
    revision: int
    revisions: tuple
    posting_status: str
    candidate: object
    alternatives: tuple
    source_rows: tuple
    claims: dict
    date_review: tuple
    notes: tuple
    digest: str

    def as_dict(self) -> dict:
        return {
            "movement_id": self.movement_id, "account_id": self.account_id,
            "kind": self.kind, "side": self.side, "source_id": self.source_id,
            "source_kind": self.source_kind, "event_key": self.event_key,
            "revision": self.revision, "revisions": list(self.revisions),
            "posting_status": self.posting_status,
            "alternatives": [dict(item) for item in self.alternatives],
            "source_rows": [dict(item) for item in self.source_rows],
            "claims": dict(self.claims),
            "date_review": [dict(item) for item in self.date_review],
            "notes": list(self.notes), "digest": self.digest,
        }


@dataclass(frozen=True)
class ExistingMatchResult:
    """What one confirmation did — or, on a replay, what it already did."""

    resolution_id: int
    request_id: str
    movement_id: int
    kind: str
    side: str
    event_key: str
    revision: int
    posting_record_id: int
    preview_digest: str
    request_digest: str
    facts_digest: str
    evidence_refs: tuple
    attached_rows: tuple
    replayed: bool

    def as_dict(self) -> dict:
        return {
            "resolution_id": self.resolution_id, "request_id": self.request_id,
            "movement_id": self.movement_id, "kind": self.kind, "side": self.side,
            "event_key": self.event_key, "revision": self.revision,
            "posting_record_id": self.posting_record_id,
            "preview_digest": self.preview_digest,
            "request_digest": self.request_digest,
            "facts_digest": self.facts_digest,
            "evidence_refs": [dict(ref) for ref in self.evidence_refs],
            "attached_rows": list(self.attached_rows), "replayed": self.replayed,
        }


# --- public entry points ------------------------------------------------------

def prepare_existing_match(movement_id, kind, source_id, *, source_kind=None
                           ) -> ExistingMatchPreview:
    """Return the chosen existing-event candidate with its review digest."""
    kind_name = _clean_kind(kind)
    movement = _load_movement(movement_id)
    state = _read_state(movement, source_id, source_kind)
    return _preview(movement, kind_name, state)


def confirm_existing_match(movement_id, kind, source_id, *, request_id, actor,
                           reason, expected_digest, source_kind=None
                           ) -> ExistingMatchResult:
    """Confirm one movement as one recorded event and link its statement rows."""
    kind_name = _clean_kind(kind)
    request_uuid = _clean_request_id(request_id)
    actor_name = _clean_actor(actor)
    reason_text = _clean_reason(reason)
    digest = _clean_digest(expected_digest, "expected_digest")
    request_digest = _request_digest(
        movement_id=movement_id, kind=kind_name, source_id=source_id,
        source_kind=source_kind, request_uuid=request_uuid, actor=actor_name,
        reason=reason_text, expected_digest=digest)

    last_error = None
    waited = 0.0
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return _confirm_once(
                movement_id, kind_name, source_id, source_kind,
                request_uuid=request_uuid, actor_name=actor_name,
                reason_text=reason_text, expected_digest=digest,
                request_digest=request_digest)
        except OperationalError as exc:
            if not db_conflicts.is_serialization_conflict(exc):
                raise
            last_error = exc
        except IntegrityError as exc:
            if not (_is_request_claim_collision(exc) or _is_event_side_collision(exc)):
                raise
            last_error = exc
        if attempt < MAX_ATTEMPTS:
            delay = min(RETRY_BACKOFF_SECONDS * attempt, RETRY_BACKOFF_MAX_SECONDS)
            waited += delay
            time.sleep(delay)

    raise StatementMatchRace(
        f"the existing-event confirmation for request {request_uuid} was refused "
        f"{MAX_ATTEMPTS} times by concurrent writes to this register, after a "
        f"bounded wait of {waited:.2f}s: nothing was written, so review the current "
        "candidates and confirm them again.") from last_error


# --- one unit of work ---------------------------------------------------------

def _confirm_once(movement_id, kind_name, source_id, source_kind, *, request_uuid,
                   actor_name, reason_text, expected_digest, request_digest
                   ) -> ExistingMatchResult:
    with transaction.atomic():
        # A request that already has a claim is answered from that claim before
        # anything else is re-read: the first confirmation changes what this
        # movement now previews as, so a retry is recognised by its own recorded
        # request digest. Every claim under this request id is read, whichever
        # command wrote it: a paired transfer claims its sides 'out'/'in', and a
        # request id that already means a transfer can never mean a match too.
        recorded = list(StatementMovementResolution.objects.filter(
            request_id=request_uuid).order_by("side", "id"))
        if recorded:
            return _replay_or_refuse(recorded, request_uuid=request_uuid,
                                     request_digest=request_digest)
        movement = _load_movement(movement_id)

        state = _read_state(movement, source_id, source_kind)
        preview = _preview(movement, kind_name, state)
        if preview.digest != expected_digest:
            raise StatementMatchStalePreview(
                f"movement {movement_id} no longer previews as the match this "
                f"confirmation was asked to apply: expected digest "
                f"{expected_digest}, the current preview is {preview.digest}. "
                "Review the current candidates and confirm that digest instead.")

        # Claim uniqueness is decided by the database inside this transaction. A
        # lost claim rolls the whole unit back, and the error reaches the caller,
        # which classifies the expected request or event-side collision and
        # retries: the lookup above then replays the claim the winner committed,
        # or the re-read reports the conflict as what it is.
        resolution = StatementMovementResolution.objects.create(
            movement=movement, kind=kind_name, side=RESOLUTION_SIDE_SINGLE,
            event_key=state["candidate"].event_key,
            revision=state["candidate"].revision, posting=state["posting"],
            request_id=request_uuid, actor=actor_name, reason=reason_text,
            preview_digest=preview.digest, request_digest=request_digest,
            facts_digest=_facts_digest(movement, kind_name, state))

        refs = tuple({"kind": "csv_row", "ref": str(item["row"])}
                     for item in state["source_rows"])
        for ref in refs:
            # One link per accepted occurrence, individually. A failed link
            # aborts the whole unit: the claim is never left claiming an event
            # whose statement rows were not attached.
            posting.link_evidence(resolution.event_key, resolution.revision, ref)

        return _result(resolution, attached=tuple(
            item["row"] for item in state["source_rows"]), replayed=False)


def _replay_or_refuse(recorded, *, request_uuid, request_digest) -> ExistingMatchResult:
    """Answer a repeated request from its recorded claim, or refuse what it cannot mean.

    A match claims side ``single``; a paired transfer claims sides ``out`` and
    ``in`` under the same request id. Because uniqueness is per ``(request_id,
    side)``, only this read can tell the kinds apart: a request id that already
    confirmed a transfer (or any other kind) is refused, never silently given a
    second, differently-shaped claim.
    """
    ours = [row for row in recorded if row.kind == MOVEMENT_RESOLUTION_EXISTING]
    if ours and all(row.request_digest == request_digest for row in ours):
        return _result(ours[0], attached=(), replayed=True)
    other = [row for row in recorded if row.kind != MOVEMENT_RESOLUTION_EXISTING]
    if other and not ours:
        label = ("paired transfer" if other[0].kind == MOVEMENT_RESOLUTION_TRANSFER
                 else f"{other[0].kind} resolution")
        raise StatementMatchReplayConflict(
            f"request {request_uuid} already confirmed a {label} "
            f"(movement {other[0].movement_id} as {other[0].event_key} revision "
            f"{other[0].revision}): one request id cannot mean both a match and a "
            "paired transfer, so this match needs its own request id.")
    raise StatementMatchReplayConflict(
        f"request {request_uuid} already confirmed something else (recorded request "
        f"digest {recorded[0].request_digest}, this one is different): one request id "
        "cannot mean two different matches.")


def _result(resolution, *, attached, replayed) -> ExistingMatchResult:
    refs = EvidenceLink.objects.filter(
        posting_record_id=resolution.posting_id).order_by("created_at", "id")
    return ExistingMatchResult(
        resolution_id=resolution.pk, request_id=str(resolution.request_id),
        movement_id=resolution.movement_id, kind=resolution.kind,
        side=resolution.side, event_key=resolution.event_key,
        revision=resolution.revision, posting_record_id=resolution.posting_id,
        preview_digest=resolution.preview_digest,
        request_digest=resolution.request_digest,
        facts_digest=resolution.facts_digest,
        evidence_refs=tuple({"kind": link.kind, "ref": link.ref} for link in refs),
        attached_rows=attached, replayed=replayed)


# --- the reviewed state and its digest ----------------------------------------

def _read_state(movement, source_id, source_kind) -> dict:
    candidates = find_existing_candidates(movement.pk)
    candidate = _select_candidate(candidates, source_id, source_kind)
    if candidate is None:
        raise StatementMatchRequestError(
            f"movement {movement.pk} has no existing-event candidate with source "
            f"id {source_id!r}: confirm only a candidate this movement was actually "
            "shown. A source that is not a candidate is never matched.")
    if not candidate.compatible:
        raise StatementMatchIncompatible(
            f"{candidate.source_label} is not a selectable match for movement "
            f"{movement.pk}: " + " ".join(
                list(candidate.conflicts) + list(candidate.blockers)))
    if candidate.event_key is None or candidate.revision is None:
        raise StatementMatchIncompatible(
            f"{candidate.source_label} carries no posted event revision to attach "
            "statement evidence to.")

    own_claim = StatementMovementResolution.objects.filter(movement=movement).first()
    if own_claim is not None:
        raise StatementMatchClaimConflict(
            f"movement {movement.pk} is already resolved as "
            f"{own_claim.event_key} revision {own_claim.revision} by request "
            f"{own_claim.request_id}: a movement has one current claim, so review "
            "that claim instead of resolving it a second time.")
    event_claim = StatementMovementResolution.objects.filter(
        event_key=candidate.event_key, side=RESOLUTION_SIDE_SINGLE).first()
    if event_claim is not None:
        raise StatementMatchClaimConflict(
            f"event {candidate.event_key} already resolves movement "
            f"{event_claim.movement_id}, a different register movement: two distinct "
            "movements cannot both claim one settlement side.")

    chain = list(PostingRecord.objects.filter(
        event_key=candidate.event_key).order_by("revision"))
    posting_record = next(
        (record for record in chain if record.revision == candidate.revision), None)
    if posting_record is None:
        raise StatementMatchStalePreview(
            f"posting {candidate.event_key} revision {candidate.revision} is no "
            "longer recorded: review the current posting lineage instead.")

    linked_rows, foreign_rows = _csv_evidence_movements(chain, movement)
    if foreign_rows:
        raise StatementMatchClaimConflict(
            f"event {candidate.event_key} already carries statement-row evidence "
            f"belonging to another movement ({', '.join(foreign_rows)}): that is a "
            "review conflict between two register movements, never a claim to reuse.")

    source_rows = _accepted_source_rows(movement)
    return {
        "candidate": candidate,
        "candidates": candidates,
        "posting": posting_record,
        "chain": chain,
        "linked_rows": linked_rows,
        "foreign_rows": foreign_rows,
        "source_rows": source_rows,
    }


def _preview(movement, kind_name, state) -> ExistingMatchPreview:
    candidate = state["candidate"]
    alternatives = tuple(
        {"kind": other.kind, "source_id": other.source_id,
         "event_key": other.event_key, "compatible": other.compatible}
        for other in state["candidates"])
    claims = {
        "movement_claim": None,
        "event_claim": None,
        "linked_rows": [str(row) for row in state["linked_rows"]],
        "foreign_rows": list(state["foreign_rows"]),
    }
    date_review = _date_review(movement, candidate)
    notes = list(candidate.notes)
    if candidate.ambiguous:
        notes.append("Several distinct events agree with this movement exactly: the "
                     "confirmation binds to the one candidate named here, and nothing "
                     "selects for the owner.")
    for item in date_review:
        notes.append(
            f"The {item['fact']} date {item['recorded']} differs from the statement "
            f"date {item['statement_date']}: no tolerance is assumed, so review the "
            f"recorded date {item['recorded']} before confirming; the difference is "
            "bound into the confirmation digest.")
    payload = _preview_payload(movement, kind_name, state, alternatives, claims,
                               date_review)
    return ExistingMatchPreview(
        movement_id=movement.pk, account_id=movement.account_id, kind=kind_name,
        side=RESOLUTION_SIDE_SINGLE, source_id=candidate.source_id,
        source_kind=candidate.kind, event_key=candidate.event_key,
        revision=candidate.revision, revisions=candidate.revisions,
        posting_status=candidate.posting_status, candidate=candidate,
        alternatives=alternatives, source_rows=tuple(state["source_rows"]),
        claims=claims, date_review=date_review, notes=tuple(notes),
        digest=_digest(payload))


def _preview_payload(movement, kind_name, state, alternatives, claims, date_review
                     ) -> dict:
    candidate = state["candidate"]
    return {
        "movement": {
            "id": movement.pk, "account": movement.account_id,
            "statement_date": movement.statement_date.isoformat(),
            "signed_cents": movement.amount_cents, "currency": movement.currency,
            "original_row": movement.original_row_id,
        },
        "resolution": {"kind": kind_name, "side": RESOLUTION_SIDE_SINGLE},
        "candidate": {
            "kind": candidate.kind, "source_id": candidate.source_id,
            "account": candidate.account_id, "currency": candidate.currency,
            "gross_cents": candidate.gross_cents,
            "signed_cents": candidate.signed_cents, "direction": candidate.direction,
            "economic_date": _iso(candidate.economic_date),
            "recorded_statement_date": _iso(candidate.recorded_statement_date),
            "match_date": _iso(candidate.match_date),
            "event_key": candidate.event_key, "revision": candidate.revision,
            "revisions": list(candidate.revisions),
            "posting_status": candidate.posting_status,
            "compatible": candidate.compatible, "ambiguous": candidate.ambiguous,
            "conflicts": list(candidate.conflicts),
            "blockers": list(candidate.blockers), "notes": list(candidate.notes),
            "corroborated_by": candidate.lineage.get("corroborated_by", []),
        },
        "posting": [
            {
                "revision": record.revision, "status": record.status,
                "entry_id": record.entry_id,
                "evidence_refs": sorted(
                    f"{link.kind}:{link.ref}"
                    for link in EvidenceLink.objects.filter(posting_record=record)),
            } for record in state["chain"]
        ],
        "claims": claims,
        "sources": list(state["source_rows"]),
        "date_review": [dict(item) for item in date_review],
        "reviewed_candidates": [dict(item) for item in alternatives],
    }


def _facts_digest(movement, kind_name, state) -> str:
    candidate = state["candidate"]
    return _digest({
        "movement": {"id": movement.pk, "signed_cents": movement.amount_cents,
                     "statement_date": movement.statement_date.isoformat(),
                     "currency": movement.currency,
                     "account": movement.account_id},
        "event": {"event_key": candidate.event_key, "revision": candidate.revision,
                  "account": candidate.account_id, "currency": candidate.currency,
                  "gross_cents": candidate.gross_cents,
                  "direction": candidate.direction,
                  "economic_date": _iso(candidate.economic_date)},
        "source": {"kind": candidate.kind, "id": candidate.source_id},
        "kind": kind_name, "side": RESOLUTION_SIDE_SINGLE,
    })


def _request_digest(*, movement_id, kind, source_id, source_kind, request_uuid,
                    actor, reason, expected_digest) -> str:
    return _digest({
        "movement": movement_id, "kind": kind, "source_id": source_id,
        "source_kind": source_kind, "request": str(request_uuid), "actor": actor,
        "reason": reason, "preview_digest": expected_digest,
    })


def _digest(payload) -> str:
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


# --- the reviewed state, read -------------------------------------------------

def _select_candidate(candidates, source_id, source_kind):
    """The one candidate the owner is pointing at, by its recorded source identity.

    A merged candidate also names the corroborating identities of the same event,
    so either identity selects it. A bare source id shared by two different source
    families is refused rather than guessed at: name it with ``source_kind``.
    """
    if source_kind is not None and not any(
            source_kind == candidate.kind for candidate in candidates):
        raise StatementMatchRequestError(
            f"source_kind {source_kind!r} is not one of the candidate kinds shown "
            f"for this movement: {sorted({c.kind for c in candidates})}")
    matches = []
    for candidate in candidates:
        identities = {(candidate.kind, candidate.source_id)}
        for entry in candidate.lineage.get("corroborated_by", []):
            identities.add((entry["kind"], entry["source_id"]))
        if source_kind is not None:
            if (source_kind, source_id) in identities:
                return candidate
        elif any(sid == source_id for _kind, sid in identities):
            matches.append(candidate)
    if len(matches) > 1:
        raise StatementMatchRequestError(
            f"source id {source_id} names {len(matches)} different candidates for "
            "this movement; confirm one of them by also passing its source_kind "
            "instead of guessing which record was meant.")
    return matches[0] if matches else None


def _csv_evidence_movements(chain, movement):
    """Which movements the statement-row evidence on this event already names."""
    linked, foreign = [], []
    rows = {}
    for link in EvidenceLink.objects.filter(
            posting_record__in=chain, kind="csv_row").order_by("id"):
        row = None
        if link.ref.isdigit():
            row = rows.get(int(link.ref))
            if row is None:
                found = StatementImportRow.objects.filter(pk=int(link.ref)).first()
                row = found if found is not None else False
                rows[int(link.ref)] = row
        if row is False:
            foreign.append(f"{link.ref} (no register row of this book)")
            continue
        owner_id = _row_movement_id(row)
        if owner_id == movement.pk:
            linked.append(row.pk)
        else:
            foreign.append(f"row {row.pk} of movement "
                           f"{owner_id if owner_id is not None else 'unregistered'}")
    return linked, foreign


def _row_movement_id(row):
    movement = StatementMovement.objects.filter(original_row_id=row.pk).first()
    if movement is not None:
        return movement.pk
    source = StatementMovementSource.objects.filter(source_row_id=row.pk).first()
    return source.movement_id if source is not None else None


def _accepted_source_rows(movement):
    """Every accepted occurrence of this movement, canonical row first."""
    rows = [{"row": movement.original_row_id, "kind": "original"}]
    for source in StatementMovementSource.objects.filter(
            movement=movement).select_related("source_row").order_by("id"):
        if source.source_row_id != movement.original_row_id:
            rows.append({"row": source.source_row_id, "kind": source.kind})
    return rows


def _date_review(movement, candidate):
    """Every recorded date that differs from the statement date. No window, no
    tolerance: the difference is reported in the preview and bound into the
    digest. One entry per differing date, so a source whose statement-side date
    falls back to its economic date is reviewed once, not twice."""
    reviewed = []
    seen = set()
    for label, value in (("economic", candidate.economic_date),
                         ("statement-side", candidate.match_date)):
        if value is None or value == movement.statement_date or value in seen:
            continue
        seen.add(value)
        reviewed.append({"fact": label, "recorded": value.isoformat(),
                         "statement_date": movement.statement_date.isoformat()})
    return tuple(reviewed)


# --- request validation and conflict classification ---------------------------

def _load_movement(movement_id) -> StatementMovement:
    movement = (StatementMovement.objects.select_related("account", "original_row")
                .filter(pk=movement_id).first())
    if movement is None:
        raise StatementMatchMovementMissing(
            f"No statement movement with id {movement_id!r}.")
    return movement


def _clean_kind(kind) -> str:
    if kind == MOVEMENT_RESOLUTION_EXISTING:
        return kind
    if kind == MOVEMENT_RESOLUTION_TRANSFER:
        raise StatementMatchRequestError(
            "a paired transfer resolution is not written by this slice: transfer "
            "pairing needs both register movements and its own reviewed settlement "
            "command, which arrives in a later M6-003 slice.")
    raise StatementMatchRequestError(
        f"kind must be {MOVEMENT_RESOLUTION_EXISTING!r} for an existing-event match "
        f"(got {kind!r}); {MOVEMENT_RESOLUTION_TRANSFER!r} belongs to the later "
        "transfer command.")


def _clean_request_id(request_id) -> uuid.UUID:
    if isinstance(request_id, uuid.UUID):
        return request_id
    if isinstance(request_id, str) and request_id.strip():
        try:
            return uuid.UUID(request_id.strip())
        except ValueError:
            pass
    raise StatementMatchRequestError(
        "confirming a match needs a request_id: a UUID that identifies this "
        "confirmation, so a retried request is recognised instead of applied twice")


def _clean_actor(actor) -> str:
    if not isinstance(actor, str) or not actor.strip():
        raise StatementMatchRequestError(
            "confirming a match needs the actual actor: who confirmed this movement")
    name = actor.strip()
    if len(name) > MAX_ACTOR_LENGTH:
        raise StatementMatchRequestError(
            f"the actor name is too long ({len(name)} characters, max "
            f"{MAX_ACTOR_LENGTH})")
    if any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise StatementMatchRequestError(
            "the actor name cannot contain control characters")
    return name


def _clean_reason(reason) -> str:
    if not isinstance(reason, str) or not reason.strip():
        raise StatementMatchRequestError(
            "confirming a match needs the owner's reason: a match is a deliberate "
            "decision, recorded in their own words")
    return reason.strip()


def _clean_digest(value, field: str) -> str:
    if (isinstance(value, str) and len(value) == DIGEST_LENGTH
            and all(char in "0123456789abcdef" for char in value)):
        return value
    raise StatementMatchRequestError(
        f"{field} must be the 64-character SHA-256 digest of the preview this "
        "confirmation binds to")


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
