"""M6-002 (second half): the atomic, idempotent register confirmation.

One entry point, no UI, no ledger:

``confirm_register_import(import_id, *, request_id, actor, expected_signature,
trusted_namespace=None, resolutions=None)``
    Re-read the staged import, recompute the register preview inside the write
    transaction, refuse anything that no longer matches the preview the owner
    reviewed (``expected_signature``), apply the owner's explicit overlap
    decisions, and write every accepted row in one unit of work:

    * a safe new movement gets its canonical ``StatementMovement`` plus its
      ``original`` source link;
    * an exact same-byte/ordinal replay, or a row whose reviewed trusted id
      matches the movement that already carries that id, adds a provenance
      source row and creates no movement;
    * a weak-overlap row is only touched when the owner explicitly chose one
      of the listed candidate movements as a duplicate (``owner_duplicate``
      source, with the stated reason) or confirmed it as a distinct new
      movement (with the stated reason);
    * unresolved, invalid, incompatible-id, conflicting-interpretation and
      locked rows are left exactly as they are, and recorded as untouched.

What this command never does
----------------------------
It never posts to the ledger, never creates a journal entry or posting record,
never moves money between accounts, never recounts a checkpoint, and never
classifies a row as business or personal. Pre-anchor rows keep their full
original statement date and evidence here; the historical ledger path belongs to
the cutover/backfill milestones. A new movement inside a formally locked
checkpoint stays refused, because the preview reports such a row as
``locked_range`` and no resolution is accepted for it.

Idempotency and races
---------------------
The confirmation claims its ``request_id`` by inserting the durable
``StatementRegisterConfirmation`` receipt first, inside the same transaction as
the writes. A retry with the same request id and the same input signature
(actor, request, preview signature, reviewed namespace, resolutions) returns the
recorded outcome without applying anything again; the same request id with a
different payload is refused, because one request cannot mean two different
things. If the database refuses the write because another committed write made
this transaction's read snapshot stale, or because a competing command already
claimed one of the register identities this confirmation needs, the whole unit
rolls back and is retried against a freshly recomputed preview — never by
rewriting a different decision. Each retry waits a short bounded moment first, so
a competing transaction that has not committed yet is not raced by three
instantaneous attempts. If the register changed under the confirmation, the
recomputed signature no longer matches and the confirmation is refused as stale
instead.

Resolution shape
----------------
``resolutions`` maps a preview ``decision_id`` to exactly
``{"action": "link_duplicate" | "new_movement", "movement_id": <candidate id or
None>, "reason": <non-empty text>}``. A resolution for a decision that is not in
this preview, for a decision that does not accept one, or naming a movement that
this decision was not offered as a candidate (including another account's
movement) is rejected before anything is written.

Reuse note
----------
The account-scope, namespace and import-loading rules are the preview's rules,
so they are imported from ``core.statement_register`` rather than restated. The
SQLite conflict classification is the shared one in ``core.db_conflicts``.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, transaction

from . import db_conflicts
from .models import (
    CURRENCY_USD,
    MOVEMENT_SOURCE_ORIGINAL,
    MOVEMENT_SOURCE_OWNER_DUPLICATE,
    MOVEMENT_SOURCE_REIMPORT,
    MOVEMENT_SOURCE_TRUSTED_ID,
    StatementMovement,
    StatementMovementSource,
    StatementRegisterConfirmation,
)
from .statement_register import (
    DISPOSITION_LINKED,
    DISPOSITION_LOCKED,
    DISPOSITION_NEW,
    DISPOSITION_OVERLAP,
    DISPOSITION_REPLAY,
    DISPOSITION_REVIEW,
    DISPOSITION_TRUSTED,
    _check_account,
    _clean_namespace,
    _load_import,
    preview_register_import,
)

ACTION_LINK_DUPLICATE = "link_duplicate"
ACTION_NEW_MOVEMENT = "new_movement"
RESOLUTION_ACTIONS = (ACTION_LINK_DUPLICATE, ACTION_NEW_MOVEMENT)
RESOLUTION_KEYS = frozenset({"action", "movement_id", "reason"})

SIGNATURE_LENGTH = 64
MAX_ACTOR_LENGTH = 150
MAX_ATTEMPTS = 3

# SQLite in WAL mode lets one writer hold the write lock while the others are
# refused. Three immediate retries can all run inside the same instant the
# competing transaction has yet to commit, so every attempt fails for a reason
# that a short wait would have cleared. The wait is deliberately short and
# bounded: it never turns a refused write into an unbounded queue, and it only
# ever happens on a classified serialization conflict or a competing claim of
# the same request (see the retry loop in ``confirm_register_import``).
RETRY_BACKOFF_SECONDS = float(getattr(
    settings, "STATEMENT_REGISTER_RETRY_BACKOFF_SECONDS", 0.05))
RETRY_BACKOFF_MAX_SECONDS = float(getattr(
    settings, "STATEMENT_REGISTER_RETRY_BACKOFF_MAX_SECONDS", 0.25))

# The only uniqueness that identifies a replayed claim of this same request.
REQUEST_CLAIM_COLUMNS = ("ledger_statement_register_confirmation.request_id",)
# The register identities a competing confirmation can legitimately claim first:
# one movement per canonical row, one source link per occurrence row, and one
# movement per trusted (account, namespace, id).
EXPECTED_REGISTER_TABLES = (
    "ledger_statement_movement",
    "ledger_statement_movement_source",
)


class RegisterConfirmationError(Exception):
    """Base for every register-confirmation refusal."""


class RegisterConfirmationRequestError(RegisterConfirmationError):
    """The request itself is malformed: no request id, no actor, a signature
    that is not a SHA-256 hex digest, or a resolution payload of the wrong shape."""


class RegisterConfirmationResolutionError(RegisterConfirmationError):
    """A resolution names a decision that is not in this preview, a decision
    that accepts no resolution here, or a movement this decision was not offered."""


class RegisterConfirmationStalePreview(RegisterConfirmationError):
    """The register no longer matches the preview this confirmation was asked to
    apply, so the owner must review the current preview instead."""


class RegisterConfirmationReplayConflict(RegisterConfirmationError):
    """This request id was already confirmed with a different payload."""


class RegisterConfirmationRace(RegisterConfirmationError):
    """Concurrent writes kept refusing the same unit of work; nothing was
    written and the owner should review the current preview."""


class _ClaimRace(Exception):
    """Internal signal: another confirmation is claiming this request id at this
    very moment. It is never raised to the caller — it means 'run the whole unit
    again against a fresh preview', where the retry either finds the committed
    receipt or applies the plan itself."""


@dataclass(frozen=True)
class RegisterConfirmationResult:
    """What one confirmation did — or, on a replay, what it already did."""

    receipt_id: int
    request_id: str
    import_id: int
    account_id: int
    preview_signature: str
    input_signature: str
    replayed: bool
    movements_created: tuple
    sources_added: tuple
    untouched: tuple
    counts: dict
    new_movement_count: int
    new_movement_total_cents: int

    def created_movement_ids(self) -> tuple:
        return tuple(entry["movement_id"] for entry in self.movements_created)

    def as_dict(self) -> dict:
        return {
            "receipt_id": self.receipt_id,
            "request_id": self.request_id,
            "import_id": self.import_id,
            "account_id": self.account_id,
            "preview_signature": self.preview_signature,
            "input_signature": self.input_signature,
            "replayed": self.replayed,
            "movements_created": [dict(e) for e in self.movements_created],
            "sources_added": [dict(e) for e in self.sources_added],
            "untouched": [dict(e) for e in self.untouched],
            "counts": dict(self.counts),
            "new_movement_count": self.new_movement_count,
            "new_movement_total_cents": self.new_movement_total_cents,
        }


def confirm_register_import(import_id, *, request_id, actor, expected_signature,
                            trusted_namespace=None, resolutions=None
                            ) -> RegisterConfirmationResult:
    """Resolve one staged import against one reviewed preview, in one write unit."""
    request_uuid = _clean_request_id(request_id)
    actor_name = _clean_actor(actor)
    signature = _clean_signature(expected_signature, "expected_signature")
    namespace = _clean_namespace(trusted_namespace)
    owner_resolutions = _clean_resolutions(resolutions)

    last_error = None
    waited_seconds = 0.0
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return _confirm_once(
                import_id, request_uuid=request_uuid, actor_name=actor_name,
                expected_signature=signature, namespace=namespace,
                owner_resolutions=owner_resolutions)
        except OperationalError as exc:
            # The shared helper is the authority: only a genuine SQLite
            # serialization refusal is retried; anything else is raised as what
            # it is, so a real defect is never dressed up as a race.
            if not db_conflicts.is_serialization_conflict(exc):
                raise
            last_error = exc
        except _ClaimRace as exc:
            # Another confirmation is writing this same request right now. Run
            # the unit again: the retry reads the committed receipt instead of
            # applying anything a second time.
            last_error = exc
        except IntegrityError as exc:
            # Only the register identities this confirmation legitimately needs
            # are treated as a competing claim; any other integrity failure is a
            # different kind of problem and is raised unchanged.
            if not _is_expected_register_collision(exc):
                raise
            last_error = exc

        if attempt < MAX_ATTEMPTS:
            # A classified refusal only: give the competing transaction a short,
            # bounded moment to commit before trying the same plan again.
            delay = min(RETRY_BACKOFF_SECONDS * attempt, RETRY_BACKOFF_MAX_SECONDS)
            waited_seconds += delay
            time.sleep(delay)

    raise RegisterConfirmationRace(
        f"the register confirmation for request {request_uuid} was refused "
        f"{MAX_ATTEMPTS} times by concurrent writes to this account's register, "
        f"after a bounded wait of {waited_seconds:.2f}s: nothing was written, so "
        "review the current preview and confirm it again."
    ) from last_error


# --- one unit of work --------------------------------------------------------


def _confirm_once(import_id, *, request_uuid, actor_name, expected_signature,
                  namespace, owner_resolutions) -> RegisterConfirmationResult:
    statement_import = _load_import(import_id)
    account = statement_import.profile.account
    _check_account(account)
    input_signature = _input_signature(
        import_id=import_id, request_uuid=request_uuid, actor=actor_name,
        preview_signature=expected_signature, namespace=namespace,
        resolutions=owner_resolutions)

    # A request that already has a receipt is answered from that receipt, before
    # anything is re-previewed: the first confirmation itself changes what this
    # import now previews as, so a retry must be recognised by its own recorded
    # input rather than by a preview that no longer exists.
    existing = StatementRegisterConfirmation.objects.filter(
        request_id=request_uuid).first()
    if existing is not None:
        return _replay_or_refuse(existing, request_uuid=request_uuid,
                                 input_signature=input_signature)

    with transaction.atomic():
        # The preview is recomputed here, inside the write transaction, so the
        # confirmation is bound to the state the owner reviewed and not to a
        # plan someone else's preview described before a competing write.
        preview = preview_register_import(import_id, trusted_namespace=namespace)
        if preview.signature != expected_signature:
            raise RegisterConfirmationStalePreview(
                f"import {import_id} no longer previews as the plan this "
                f"confirmation was asked to apply: expected signature "
                f"{expected_signature}, current preview is {preview.signature}. "
                "Review the current preview and confirm that one instead.")

        plan = _build_plan(preview, owner_resolutions)

        try:
            with transaction.atomic():
                receipt = StatementRegisterConfirmation.objects.create(
                    request_id=request_uuid, statement_import=statement_import,
                    account=account, actor=actor_name,
                    preview_signature=expected_signature,
                    input_signature=input_signature,
                    trusted_namespace=namespace,
                    resolutions=plan["resolutions"], outcome={})
        except IntegrityError as exc:
            if not _is_request_claim_collision(exc):
                raise
            existing = StatementRegisterConfirmation.objects.filter(
                request_id=request_uuid).first()
            if existing is None:
                # Another confirmation is claiming this request right now: the
                # safe answer is to try the whole unit again against a fresh
                # preview, never to apply it twice.
                raise _ClaimRace(
                    f"request {request_uuid} is being claimed by another "
                    "confirmation right now") from exc
            return _replay_or_refuse(existing, request_uuid=request_uuid,
                                     input_signature=input_signature)

        rows_by_id = {row.pk: row for row in statement_import.rows.all()}
        outcome = _apply_plan(plan, rows_by_id, account, actor_name, namespace)
        receipt.outcome = outcome
        receipt.save(update_fields=["outcome"])
        return _result_from_receipt(receipt, replayed=False)


def _replay_or_refuse(existing, *, request_uuid, input_signature
                      ) -> RegisterConfirmationResult:
    if existing.input_signature != input_signature:
        raise RegisterConfirmationReplayConflict(
            f"request {request_uuid} was already confirmed with a different "
            f"payload (recorded input signature {existing.input_signature}, this "
            "one is different): one request id cannot mean two different "
            "confirmations.")
    return _result_from_receipt(existing, replayed=True)


def _build_plan(preview, owner_resolutions) -> dict:
    """Validate every resolution against this exact preview, then turn the
    accepted proposals into the writes this confirmation will perform."""
    decisions_by_id = {d.decision_id: d for d in preview.decisions}
    for decision_id, resolution in owner_resolutions.items():
        decision = decisions_by_id.get(decision_id)
        if decision is None:
            raise RegisterConfirmationResolutionError(
                f"the resolution names decision {decision_id!r}, which is not a "
                f"decision of the current preview of import {preview.import_id}: "
                "resolutions belong to the preview being confirmed.")
        if decision.disposition != DISPOSITION_OVERLAP:
            raise RegisterConfirmationResolutionError(
                f"the {decision.disposition} decision for row {decision.ordinal} "
                f"({decision.reason_code}) accepts no resolution here: only a "
                "weak-overlap row may be linked to a listed movement or confirmed "
                "as a distinct new movement, while unresolved, invalid, "
                "incompatible-id and locked rows stay untouched.")
        action = resolution["action"]
        if action not in RESOLUTION_ACTIONS:
            raise RegisterConfirmationResolutionError(
                f"the resolution for row {decision.ordinal} has action "
                f"{action!r}; use {ACTION_LINK_DUPLICATE} to choose one listed "
                f"movement as a duplicate, or {ACTION_NEW_MOVEMENT} to confirm a "
                "distinct new movement.")
        if not resolution["reason"]:
            raise RegisterConfirmationResolutionError(
                f"the {action} decision for row {decision.ordinal} must state the "
                "owner's reason, so the register can explain itself later.")
        movement_id = resolution["movement_id"]
        if action == ACTION_LINK_DUPLICATE:
            if movement_id not in decision.candidate_movement_ids:
                raise RegisterConfirmationResolutionError(
                    f"the resolution for row {decision.ordinal} names movement "
                    f"{movement_id!r}, which is not one of the candidates "
                    f"{list(decision.candidate_movement_ids)} this decision was "
                    "made against: another account's movement, or one this "
                    "preview never listed, cannot be linked.")
        elif movement_id is not None:
            raise RegisterConfirmationResolutionError(
                f"the {ACTION_NEW_MOVEMENT} decision for row {decision.ordinal} "
                "cannot also name a movement to link: it confirms this row as its "
                "own new movement.")

    actions, untouched = [], []
    for decision in preview.decisions:
        resolution = owner_resolutions.get(decision.decision_id)
        if decision.disposition == DISPOSITION_NEW:
            actions.append({
                "decision": decision, "creates_movement": True,
                "movement_id": None, "kind": MOVEMENT_SOURCE_ORIGINAL,
                "reason": decision.reason,
            })
        elif decision.disposition == DISPOSITION_REPLAY:
            actions.append({
                "decision": decision, "creates_movement": False,
                "movement_id": decision.candidate_movement_ids[0],
                "kind": MOVEMENT_SOURCE_REIMPORT, "reason": decision.reason,
            })
        elif decision.disposition == DISPOSITION_TRUSTED:
            actions.append({
                "decision": decision, "creates_movement": False,
                "movement_id": decision.candidate_movement_ids[0],
                "kind": MOVEMENT_SOURCE_TRUSTED_ID, "reason": decision.reason,
            })
        elif decision.disposition == DISPOSITION_OVERLAP and resolution is not None:
            if resolution["action"] == ACTION_LINK_DUPLICATE:
                actions.append({
                    "decision": decision, "creates_movement": False,
                    "movement_id": resolution["movement_id"],
                    "kind": MOVEMENT_SOURCE_OWNER_DUPLICATE,
                    "reason": resolution["reason"],
                })
            else:
                actions.append({
                    "decision": decision, "creates_movement": True,
                    "movement_id": None, "kind": MOVEMENT_SOURCE_ORIGINAL,
                    "reason": resolution["reason"],
                })
        else:
            untouched.append({
                "row_id": decision.row_id,
                "ordinal": decision.ordinal,
                "decision_id": decision.decision_id,
                "disposition": decision.disposition,
                "reason_code": decision.reason_code,
                "reason": decision.reason,
            })
    return {"actions": actions, "untouched": untouched,
            "resolutions": dict(owner_resolutions)}


def _apply_plan(plan, rows_by_id, account, actor_name, namespace) -> dict:
    """Write the accepted movements and provenance links, and record what was
    deliberately left untouched."""
    movements_created, sources_added = [], []
    for action in plan["actions"]:
        decision = action["decision"]
        row = rows_by_id[decision.row_id]
        if action["creates_movement"]:
            trusted_id = row.external_id if (namespace and row.external_id) else None
            movement = StatementMovement(
                account=account, original_row=row,
                statement_date=row.statement_date,
                amount_cents=row.amount_cents,
                currency=row.currency or CURRENCY_USD,
                description=row.description or "",
                external_namespace=namespace if trusted_id else None,
                external_id=trusted_id,
                actor=actor_name)
            movement.full_clean()
            movement.save()
            movements_created.append({
                "movement_id": movement.pk,
                "row_id": row.pk,
                "ordinal": row.ordinal,
                "statement_date": movement.statement_date.isoformat(),
                "amount_cents": movement.amount_cents,
                "currency": movement.currency,
                "external_id": movement.external_id,
                "reason": action["reason"],
            })
        else:
            movement = StatementMovement.objects.filter(
                pk=action["movement_id"], account_id=account.pk).first()
            if movement is None:
                raise RegisterConfirmationStalePreview(
                    f"movement {action['movement_id']} is no longer a movement of "
                    f"account {account.pk}, so the candidate this decision was "
                    "made against is gone: review the current preview.")
        source = StatementMovementSource(
            movement=movement, source_row=row, kind=action["kind"],
            actor=actor_name, reason=action["reason"])
        source.full_clean()
        source.save()
        sources_added.append({
            "source_id": source.pk,
            "row_id": row.pk,
            "ordinal": row.ordinal,
            "movement_id": movement.pk,
            "kind": action["kind"],
        })

    untouched_by_disposition: dict = {}
    for entry in plan["untouched"]:
        untouched_by_disposition[entry["disposition"]] = (
            untouched_by_disposition.get(entry["disposition"], 0) + 1)
    return {
        "movements_created": movements_created,
        "sources_added": sources_added,
        "untouched": plan["untouched"],
        "movement_count": len(movements_created),
        "movement_total_cents": sum(e["amount_cents"] for e in movements_created),
        "counts": {
            "movements_created": len(movements_created),
            "sources_added": len(sources_added),
            "untouched": len(plan["untouched"]),
            "untouched_by_disposition": untouched_by_disposition,
        },
    }


def _result_from_receipt(receipt, *, replayed) -> RegisterConfirmationResult:
    outcome = receipt.outcome or {}
    return RegisterConfirmationResult(
        receipt_id=receipt.pk,
        request_id=str(receipt.request_id),
        import_id=receipt.statement_import_id,
        account_id=receipt.account_id,
        preview_signature=receipt.preview_signature,
        input_signature=receipt.input_signature,
        replayed=replayed,
        movements_created=tuple(outcome.get("movements_created", ())),
        sources_added=tuple(outcome.get("sources_added", ())),
        untouched=tuple(outcome.get("untouched", ())),
        counts=dict(outcome.get("counts", {})),
        new_movement_count=outcome.get("movement_count", 0),
        new_movement_total_cents=outcome.get("movement_total_cents", 0),
    )


# --- request validation ------------------------------------------------------


def _clean_request_id(request_id) -> uuid.UUID:
    if isinstance(request_id, uuid.UUID):
        return request_id
    if isinstance(request_id, str) and request_id.strip():
        try:
            return uuid.UUID(request_id.strip())
        except ValueError:
            pass
    raise RegisterConfirmationRequestError(
        "confirming a register import needs a request_id: a UUID that identifies "
        "this confirmation, so a retried request is recognised instead of applied "
        "twice")


def _clean_actor(actor) -> str:
    if not isinstance(actor, str) or not actor.strip():
        raise RegisterConfirmationRequestError(
            "confirming a register import needs the actual actor: who made this "
            "confirmation")
    name = actor.strip()
    if len(name) > MAX_ACTOR_LENGTH:
        raise RegisterConfirmationRequestError(
            f"the actor name is too long ({len(name)} characters, max "
            f"{MAX_ACTOR_LENGTH})")
    if any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise RegisterConfirmationRequestError(
            "the actor name cannot contain control characters")
    return name


def _clean_signature(value, field: str) -> str:
    if (isinstance(value, str) and len(value) == SIGNATURE_LENGTH
            and all(char in "0123456789abcdef" for char in value)):
        return value
    raise RegisterConfirmationRequestError(
        f"{field} must be the 64-character SHA-256 fingerprint of the preview "
        "this confirmation binds to")


def _clean_resolutions(resolutions) -> dict:
    if resolutions is None:
        return {}
    if not isinstance(resolutions, dict):
        raise RegisterConfirmationRequestError(
            "resolutions must map each preview decision_id to the owner's "
            "explicit decision for that row")
    cleaned: dict = {}
    for key, value in resolutions.items():
        if not isinstance(key, str) or not key.strip():
            raise RegisterConfirmationRequestError(
                "every resolution is named by the decision_id it resolves")
        if not isinstance(value, dict):
            raise RegisterConfirmationRequestError(
                f"the resolution for {key!r} must name an action, and optionally "
                "the candidate movement it links to and the owner's reason")
        unknown = set(value) - RESOLUTION_KEYS
        if unknown:
            raise RegisterConfirmationRequestError(
                f"the resolution for {key!r} carries facts this command cannot "
                f"act on: {sorted(unknown)}")
        movement_id = value.get("movement_id")
        if movement_id is not None and (isinstance(movement_id, bool)
                                        or not isinstance(movement_id, int)):
            raise RegisterConfirmationRequestError(
                f"the resolution for {key!r} must name the candidate movement by "
                "its id")
        reason = value.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise RegisterConfirmationRequestError(
                f"the reason for {key!r} must be the owner's own words")
        cleaned[key.strip()] = {
            "action": value.get("action"),
            "movement_id": movement_id,
            "reason": (reason or "").strip(),
        }
    return cleaned


def _input_signature(*, import_id, request_uuid, actor, preview_signature,
                     namespace, resolutions) -> str:
    """What a replay is allowed to repeat, and what a changed payload is refused
    for: the whole accepted request, canonically ordered."""
    payload = json.dumps(
        {
            "import": import_id,
            "request": str(request_uuid),
            "actor": actor,
            "preview_signature": preview_signature,
            "namespace": namespace,
            "resolutions": resolutions,
        },
        sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


# --- conflict classification (shared SQLite helper) --------------------------


def _is_request_claim_collision(exc) -> bool:
    """True only when the refused write is this request's own receipt claim."""
    text = db_conflicts.error_chain_text(exc)
    return "unique" in text and all(column in text for column in REQUEST_CLAIM_COLUMNS)


def _is_expected_register_collision(exc) -> bool:
    """True only when a competing command claimed a register identity this
    confirmation needs: the canonical row of a movement, an occurrence's source
    link, or the trusted (account, namespace, id) identity."""
    if db_conflicts.is_serialization_conflict(exc):
        return False
    text = db_conflicts.error_chain_text(exc)
    return "unique" in text and any(table in text for table in EXPECTED_REGISTER_TABLES)
