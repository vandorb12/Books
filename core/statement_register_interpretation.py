"""M6-002 (remediation): the owner's explicit choice between conflicting mappings.

One entry point, no UI, no ledger, no movements:

``select_import_interpretation(import_id, *, profile_id, actor, reason,
expected_signature, trusted_namespace=None)``
     Settle one real conflict — the exact same preserved statement bytes staged
     for the same account under two different effective mappings — by recording
     the owner's choice of which mapping reads those bytes. The choice is an
     append-only ``StatementInterpretationDecision`` bound to the exact preview
     the owner reviewed. It registers nothing: no movement, no provenance link,
     no posting, no checkpoint change. What it changes is only what the register
     preview says afterwards — the chosen mapping's import resolves normally,
     the rejected mapping's rows stay visible in Needs Review as the held
     rejected reading.

What is refused before anything is written
------------------------------------------
* No real conflict: one effective reading of these bytes on this account has
  nothing to settle.
* A selected mapping that is not one of the readings of *these exact bytes on
  this account* — another account's mapping, a mapping that never staged this
  file, or a staging that could not parse the file (file-level errors, or not
  one valid row). An invalid or empty reading can neither contaminate a valid
  import nor be chosen to settle one.
* Bytes whose facts are already registered under a different mapping: choosing
  another mapping would reinterpret an already-registered source, and
  reinterpreting a registered record is correction work, not a second choice.
  Bytes already registered under more than one mapping are ambiguous legacy
  data: they stay in Needs Review for that correction path instead of being
  settled here.
* A stale choice: the current preview of this import no longer matches the
  signature the owner reviewed, so what they approved is no longer what is on
  screen.
* A second, different choice for the same (account, exact bytes): the durable
  identity refuses it, and the recorded decision is what stands until a
  correction changes it.

Atomicity
---------
The decision row is inserted inside one transaction, and the preview it is bound
to is recomputed inside that transaction, so the choice describes the register
as it was at the moment of the write. A retry that repeats the same settled
identity returns the recorded decision instead of writing a second one; a
competing claim of that identity is recognised from the database's own refusal
through ``core.db_conflicts``, and a genuine SQLite serialization refusal is
retried against a freshly recomputed preview — never by rewriting a different
decision.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from django.conf import settings
from django.db import IntegrityError, OperationalError, transaction

from . import db_conflicts
from .models import (
    StatementInterpretationDecision,
    StatementMovement,
    StatementMovementSource,
)
from .statement_register import (
    _check_account,
    _clean_namespace,
    _load_import,
    conflicting_interpretations,
    preview_register_import,
)

SIGNATURE_LENGTH = 64
MAX_ACTOR_LENGTH = 150
MAX_REASON_LENGTH = 400
MAX_ATTEMPTS = 3

RETRY_BACKOFF_SECONDS = float(getattr(
    settings, "STATEMENT_REGISTER_RETRY_BACKOFF_SECONDS", 0.05))
RETRY_BACKOFF_MAX_SECONDS = float(getattr(
    settings, "STATEMENT_REGISTER_RETRY_BACKOFF_MAX_SECONDS", 0.25))

#: The one durable identity this command claims: one selected mapping per
#: (account, exact file bytes). Only a refusal of that claim is treated as a
#: competing settlement; any other integrity failure is raised unchanged.
DECISION_CLAIM_COLUMNS = (
    "ledger_statement_interpretation_decision.account_id",
    "ledger_statement_interpretation_decision.file_sha256",
    "ledger_statement_interpretation_decision.byte_length",
)


class InterpretationDecisionError(Exception):
    """Base for every mapping-settlement refusal."""


class InterpretationDecisionRequestError(InterpretationDecisionError):
    """The request itself is malformed: no actor, no reason, a signature that is
    not a SHA-256 hex digest, or a mapping not named by id."""


class InterpretationNoConflict(InterpretationDecisionError):
    """These exact bytes have one effective reading on this account: there is no
    conflicting interpretation to settle."""


class InterpretationProfileUnavailable(InterpretationDecisionError):
    """The chosen mapping is not an effective account-scoped reading of these
    exact bytes, so it cannot be the reading they are settled to."""


class InterpretationAlreadyRegistered(InterpretationDecisionError):
    """Movements or provenance already stand for these bytes under another
    mapping (or under more than one), so this choice would reinterpret a
    registered record instead of settling how it is read."""


class InterpretationAlreadySettled(InterpretationDecisionError):
    """These exact bytes already have a recorded mapping choice, and this request
    asks for a different one."""


class InterpretationStalePreview(InterpretationDecisionError):
    """This import no longer previews as the plan the owner reviewed, so the
    choice they approved no longer describes the register."""


class InterpretationDecisionRace(InterpretationDecisionError):
    """Concurrent writes kept refusing the same settlement; nothing was written
    and the owner should review the current preview."""


class _ClaimRace(Exception):
    """Internal signal: another settlement is claiming these bytes right now. It
    is never raised to the caller: the retry either reads the committed decision
    or settles them itself."""


@dataclass(frozen=True)
class InterpretationDecisionResult:
    """What one settlement recorded — or, on a repeat, what already stands."""

    decision_id: int
    account_id: int
    import_id: int
    profile_id: int
    mapping_hash: str
    file_sha256: str
    byte_length: int
    preview_signature: str
    actor: str
    reason: str
    replayed: bool
    settled_import_ids: tuple
    held_import_ids: tuple

    def as_dict(self) -> dict:
        return {
            "decision_id": self.decision_id,
            "account_id": self.account_id,
            "import_id": self.import_id,
            "profile_id": self.profile_id,
            "mapping_hash": self.mapping_hash,
            "file_sha256": self.file_sha256,
            "byte_length": self.byte_length,
            "preview_signature": self.preview_signature,
            "actor": self.actor,
            "reason": self.reason,
            "replayed": self.replayed,
            "settled_import_ids": list(self.settled_import_ids),
            "held_import_ids": list(self.held_import_ids),
        }


def select_import_interpretation(import_id, *, profile_id, actor, reason,
                                 expected_signature, trusted_namespace=None
                                 ) -> InterpretationDecisionResult:
    """Record the owner's choice of which mapping reads these exact bytes."""
    actor_name = _clean_actor(actor)
    reason_text = _clean_reason(reason)
    signature = _clean_signature(expected_signature)
    namespace = _clean_namespace(trusted_namespace)
    chosen_profile_id = _clean_profile_id(profile_id)

    last_error = None
    waited_seconds = 0.0
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return _settle_once(
                import_id, profile_id=chosen_profile_id, actor_name=actor_name,
                reason_text=reason_text, expected_signature=signature,
                namespace=namespace)
        except OperationalError as exc:
            if not db_conflicts.is_serialization_conflict(exc):
                raise
            last_error = exc
        except _ClaimRace as exc:
            last_error = exc
        except IntegrityError as exc:
            if not _is_decision_claim_collision(exc):
                raise
            last_error = exc

        if attempt < MAX_ATTEMPTS:
            delay = min(RETRY_BACKOFF_SECONDS * attempt, RETRY_BACKOFF_MAX_SECONDS)
            waited_seconds += delay
            time.sleep(delay)

    raise InterpretationDecisionRace(
        f"the mapping settlement for import {import_id} was refused "
        f"{MAX_ATTEMPTS} times by concurrent writes to this account's register, "
        f"after a bounded wait of {waited_seconds:.2f}s: nothing was recorded, so "
        "review the current preview and choose again."
    ) from last_error


# --- one unit of work ----------------------------------------------------------


def _settle_once(import_id, *, profile_id, actor_name, reason_text,
                 expected_signature, namespace) -> InterpretationDecisionResult:
    statement_import = _load_import(import_id)
    account = statement_import.profile.account
    _check_account(account)

    readings = conflicting_interpretations(statement_import)
    effective_profiles = {entry["profile"].pk for entry in readings if entry["effective"]}
    if len(effective_profiles) < 2:
        raise InterpretationNoConflict(
            f"import {import_id} has "
            f"{len(effective_profiles)} effective mapping reading these exact "
            f"{statement_import.byte_length} bytes on account '{account.name}': "
            "there is no conflicting interpretation to settle, and a mapping "
            "choice is only for bytes two valid readings disagree about.")

    chosen = next((entry for entry in readings if entry["profile"].pk == profile_id), None)
    if chosen is None:
        raise InterpretationProfileUnavailable(
            f"mapping version {profile_id} is not one of the mappings that staged "
            f"these exact bytes for account '{account.name}' "
            f"({sorted(entry['profile'].pk for entry in readings)}): only a "
            "reading of this file on this account can be chosen, and a mapping is "
            "never shared between accounts.")
    if not chosen["effective"]:
        raise InterpretationProfileUnavailable(
            f"mapping version {profile_id} could not read this file "
            f"({chosen['import'].original_filename}: "
            f"{chosen['valid_rows']} valid row(s)"
            f"{', file-level errors' if chosen['import'].file_errors else ''}): "
            "an interpretation that asserts no financial facts cannot be chosen "
            "to settle a conflict.")

    with transaction.atomic():
        # Recomputed inside the write transaction, exactly as a confirmation
        # does: the choice is bound to the register as it is at this moment, not
        # to a preview someone read before a competing write.
        preview = preview_register_import(import_id, trusted_namespace=namespace)
        if preview.signature != expected_signature:
            raise InterpretationStalePreview(
                f"import {import_id} no longer previews as the plan this choice "
                f"was asked to settle: expected signature {expected_signature}, "
                f"current preview is {preview.signature}. Review the current "
                "preview and choose the mapping there instead.")

        existing = StatementInterpretationDecision.objects.filter(
            account_id=account.pk,
            file_sha256=statement_import.file_sha256,
            byte_length=statement_import.byte_length).first()
        if existing is not None:
            if existing.profile_id != profile_id:
                raise InterpretationAlreadySettled(
                    f"these exact bytes already stand under mapping "
                    f"{existing.mapping_hash[:12]} (profile {existing.profile_id}), "
                    f"chosen by {existing.actor} in decision {existing.pk}: "
                    f"choosing mapping {chosen['profile'].mapping_hash[:12]} for "
                    "the same bytes is refused. Replacing a settled reading is a "
                    "correction, not a second choice.")
            return _result_from_decision(existing, replayed=True, readings=readings)

        _check_registered_evidence(
            statement_import, account, chosen["profile"], readings)

        decision = StatementInterpretationDecision(
            account=account,
            file_sha256=statement_import.file_sha256,
            byte_length=statement_import.byte_length,
            profile=chosen["profile"],
            statement_import=statement_import,
            mapping_hash=chosen["profile"].mapping_hash,
            preview_signature=expected_signature,
            actor=actor_name,
            reason=reason_text)
        decision.full_clean()
        try:
            decision.save()
        except IntegrityError as exc:
            if not _is_decision_claim_collision(exc):
                raise
            existing = StatementInterpretationDecision.objects.filter(
                account_id=account.pk,
                file_sha256=statement_import.file_sha256,
                byte_length=statement_import.byte_length).first()
            if existing is None:
                raise _ClaimRace(
                    f"these bytes are being settled by another decision right now"
                ) from exc
            if existing.profile_id != profile_id:
                raise InterpretationAlreadySettled(
                    f"these exact bytes were settled by decision {existing.pk} "
                    f"under mapping {existing.mapping_hash[:12]} while this choice "
                    "was being written: the recorded decision stands.") from exc
            return _result_from_decision(existing, replayed=True, readings=readings)

        return _result_from_decision(decision, replayed=False, readings=readings)


def _check_registered_evidence(statement_import, account, profile, readings) -> None:
    """Refuse a choice that would reinterpret bytes this register already holds.

    Movements and provenance already standing for these exact bytes were made
    from a particular mapping's rows. Only that same mapping may be settled:
    choosing another one would mean the same bytes are, at the same time,
    registered facts under one reading and Needs Review under another. Bytes
    already registered under more than one mapping are ambiguous legacy data
    and stay in Needs Review for the correction path.
    """
    same_byte_imports = [entry["import"].pk for entry in readings]
    registered: dict = {}
    for movement in (StatementMovement.objects
                     .filter(account_id=account.pk,
                             original_row__statement_import_id__in=same_byte_imports)
                     .select_related("original_row__statement_import__profile")):
        profile_id = movement.original_row.statement_import.profile_id
        entry = registered.setdefault(profile_id, {"movements": 0, "sources": 0})
        entry["movements"] += 1
    for source in (StatementMovementSource.objects
                   .filter(movement__account_id=account.pk,
                           source_row__statement_import_id__in=same_byte_imports)
                   .select_related("source_row__statement_import")):
        profile_id = source.source_row.statement_import.profile_id
        entry = registered.setdefault(profile_id, {"movements": 0, "sources": 0})
        entry["sources"] += 1

    if not registered:
        return
    if profile.pk not in registered:
        standing = ", ".join(
            f"profile {profile_id} ({counts['movements']} movement(s), "
            f"{counts['sources']} provenance link(s))"
            for profile_id, counts in sorted(registered.items()))
        raise InterpretationAlreadyRegistered(
            f"this account's register already holds facts registered from these "
            f"exact bytes under another mapping: {standing}. Choosing mapping "
            f"{profile.mapping_hash[:12]} (profile {profile.pk}) would leave an "
            "already-registered source explained by a reading it was not "
            "registered from, so it stays in Needs Review until a correction path "
            "can restate the registered record.")
    if len(registered) > 1:
        standing = ", ".join(f"profile {profile_id}" for profile_id in sorted(registered))
        raise InterpretationAlreadyRegistered(
            f"these exact bytes are already registered on this account under more "
            f"than one mapping ({standing}), so which reading its registered facts "
            "came from is not something a new choice can decide. It stays in "
            "Needs Review for the correction path.")


def _result_from_decision(decision, *, replayed, readings) -> InterpretationDecisionResult:
    return InterpretationDecisionResult(
        decision_id=decision.pk,
        account_id=decision.account_id,
        import_id=decision.statement_import_id,
        profile_id=decision.profile_id,
        mapping_hash=decision.mapping_hash,
        file_sha256=decision.file_sha256,
        byte_length=decision.byte_length,
        preview_signature=decision.preview_signature,
        actor=decision.actor,
        reason=decision.reason,
        replayed=replayed,
        settled_import_ids=tuple(
            entry["import"].pk for entry in readings
            if entry["profile"].pk == decision.profile_id),
        held_import_ids=tuple(
            entry["import"].pk for entry in readings
            if entry["effective"] and entry["profile"].pk != decision.profile_id),
    )


# --- request validation --------------------------------------------------------


def _clean_actor(actor) -> str:
    if not isinstance(actor, str) or not actor.strip():
        raise InterpretationDecisionRequestError(
            "settling a conflicting interpretation needs the actual actor: who "
            "made this choice")
    name = actor.strip()
    if len(name) > MAX_ACTOR_LENGTH:
        raise InterpretationDecisionRequestError(
            f"the actor name is too long ({len(name)} characters, max "
            f"{MAX_ACTOR_LENGTH})")
    if any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise InterpretationDecisionRequestError(
            "the actor name cannot contain control characters")
    return name


def _clean_reason(reason) -> str:
    if not isinstance(reason, str) or not reason.strip():
        raise InterpretationDecisionRequestError(
            "settling a conflicting interpretation needs the owner's stated "
            "reason: why this mapping reads these bytes")
    text = reason.strip()
    if len(text) > MAX_REASON_LENGTH:
        raise InterpretationDecisionRequestError(
            f"the reason is too long ({len(text)} characters, max "
            f"{MAX_REASON_LENGTH})")
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise InterpretationDecisionRequestError(
            "the reason cannot contain control characters")
    return text


def _clean_signature(value) -> str:
    if (isinstance(value, str) and len(value) == SIGNATURE_LENGTH
            and all(char in "0123456789abcdef" for char in value)):
        return value
    raise InterpretationDecisionRequestError(
        "settling a conflicting interpretation needs the 64-character SHA-256 "
        "fingerprint of the preview the owner reviewed, so the choice is bound to "
        "the exact plan they were shown")


def _clean_profile_id(profile_id) -> int:
    if isinstance(profile_id, bool) or not isinstance(profile_id, int):
        raise InterpretationDecisionRequestError(
            "the chosen mapping must be named by its mapping-version id")
    return profile_id


# --- conflict classification (shared SQLite helper) ----------------------------


def _is_decision_claim_collision(exc) -> bool:
    """True only when the refused write is this file's own settlement claim."""
    text = db_conflicts.error_chain_text(exc)
    return "unique" in text and all(column in text for column in DECISION_CLAIM_COLUMNS)
