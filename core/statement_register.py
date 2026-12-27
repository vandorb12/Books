"""M6-002 (first half): read-only register-identity preview.

One entry point, no UI, no writes, no ledger:

``preview_register_import(import_id, *, trusted_namespace=None)``
    Read one staged ``StatementImport`` and its previewed rows, compare them
    with what this account's register already holds, and return an immutable
    ``RegisterPreview`` holding exactly one typed proposal per staged row.
    Nothing is created, edited, merged or deleted: the later atomic
    confirmation consumes these proposals and binds them to this exact
    preview state (``RegisterPreview.signature`` and each
    ``RowDecision.decision_id``).

What each row can be proposed as
--------------------------------
* ``linked`` — the row is already the accepted source of a movement (or an
  accepted occurrence of one): already reviewed, nothing new to do.
* ``new_movement`` — accepted-safe first occurrence, including a repeat that
  looks identical to another row of the same file: within one file, two
  identical-looking rows are two occurrences, and the file order is the only
  evidence there is. No weak fingerprint is ever used as a uniqueness key.
* ``byte_replay`` — the same file bytes, the same account and the same
  effective mapping version, matched by record ordinal to an existing
  movement: this is the same economic event seen again, so it adds provenance
  instead of a second movement.
* ``trusted_id_match`` — an external id matched only when a reviewed
  namespace was supplied for this account and the date, cents and currency
  agree with the movement that already carries that id.
* ``overlap_review`` — the same date, cents and currency already appear in
  another statement file of this account. This is a flag, never a decision:
  only the owner can tell a duplicate from a second purchase.
* ``needs_review`` — evidence that contradicts itself: a trusted id whose
  financial facts disagree, a trusted id that appears on more than one row of
  this file, a row whose byte replay and trusted id name different movements,
  the same bytes staged under two different account-scoped mappings, a replay
  that matches more than one movement, or a row already bound to more than one
  movement. Once the owner has settled one mapping for those exact bytes, the
  other mapping's rows stay here as the held rejected reading: their original
  bytes and rows remain visible, and nothing is registered for them.
* ``locked_range`` — a row whose date falls inside a formally locked
  reconciliation checkpoint of this account: a new movement is refused and
  the resolution state is surfaced instead.
* ``invalid_source`` — a file with file-level parse errors, or a row the
  parser could not validate. It is never register activity.

Trust rules
-----------
``trusted_namespace`` is the reviewed prospective input for this account: an
absent namespace means every external id stays untrusted and is carried for
reading only. An id is never trusted across accounts, and no case is guessed
when there is no evidence for it. A stable id names one economic event, so an
id that appears on more than one row of the same file names no row: those rows
stay in Needs Review even when their amounts match, and none of them may be
proposed as a new movement. Browser ownership proof and the evidence audit
belong to the confirmation step, which re-runs this preview.

Evidence order
--------------
A strong existing link — an exact same-byte/ordinal replay, or a compatible
trusted id — adds provenance to a movement this account already holds. It
changes evidence only, never the movement count, so it is resolved before the
formal-lock check. What a formally locked range refuses is a *new* movement,
and a row whose two strong links disagree about which movement it belongs to
is reported as a conflict rather than guessed.

What the signature binds
------------------------
``RegisterPreview.signature`` covers the staged bytes, the mapping version and
its hash, the account's type/ownership/currency, the reviewed namespace, and
every decision's normalized row facts (date, cents, currency, external id,
description, parser errors). Two previews with the same decision ids but
different source facts therefore produce different signatures, and a
confirmation cannot bind to a stale plan.

A validated zero-amount row is a real no-balance-change source: it is kept and
proposed as a movement with ``amount_cents == 0``, never discarded.

Signs
-----
A movement records the account's own balance direction: change in funds held
for checking and savings, change in the amount owed for a card. This preview
never projects a card movement into cash direction and never adds amounts
across accounts; that arithmetic belongs to confirmation and reconciliation.

Batching
--------
Every existing fact is loaded in one account-scoped query per fact family
(movements, accepted sources, same-byte imports, their rows, locked
checkpoints, foreign id uses), never one lookup per raw row.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date

from .statement_imports import SUPPORTED_BALANCE_TYPES
from .models import (
    CURRENCY_USD,
    MOVEMENT_SOURCE_ORIGINAL,
    MOVEMENT_SOURCE_REIMPORT,
    MOVEMENT_SOURCE_TRUSTED_ID,
    RECONCILIATION_LOCKED,
    StatementImport,
    StatementImportRow,
    StatementInterpretationDecision,
    StatementMovement,
    StatementMovementSource,
    StatementReconciliation,
)

DISPOSITION_LINKED = "linked"
DISPOSITION_NEW = "new_movement"
DISPOSITION_REPLAY = "byte_replay"
DISPOSITION_TRUSTED = "trusted_id_match"
DISPOSITION_OVERLAP = "overlap_review"
DISPOSITION_REVIEW = "needs_review"
DISPOSITION_LOCKED = "locked_range"
DISPOSITION_INVALID = "invalid_source"
DISPOSITIONS = (
    DISPOSITION_LINKED, DISPOSITION_NEW, DISPOSITION_REPLAY, DISPOSITION_TRUSTED,
    DISPOSITION_OVERLAP, DISPOSITION_REVIEW, DISPOSITION_LOCKED, DISPOSITION_INVALID,
)

MAX_NAMESPACE_LENGTH = 64
DECISION_ID_LENGTH = 16


class RegisterPreviewError(Exception):
    """Base for every register-preview refusal."""


class RegisterImportMissing(RegisterPreviewError):
    """No staged statement import with that id."""


class RegisterAccountError(RegisterPreviewError):
    """The import's account is inactive, not USD, or has no defined balance
    direction, so its register cannot be read."""


class RegisterNamespaceError(RegisterPreviewError):
    """The reviewed namespace is malformed; omit it to leave ids untrusted."""


@dataclass(frozen=True)
class RowDecision:
    """One immutable proposal for one staged row, enough to bind a confirm."""

    decision_id: str
    row_id: int
    ordinal: int
    disposition: str
    reason_code: str
    reason: str
    candidate_movement_ids: tuple
    source_kind: str | None
    creates_movement: bool
    statement_date: date | None
    amount_cents: int | None
    currency: str
    external_id: str | None
    description: str | None
    row_errors: tuple

    def as_dict(self) -> dict:
        return {
            "decision_id": self.decision_id,
            "row_id": self.row_id,
            "ordinal": self.ordinal,
            "disposition": self.disposition,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "candidate_movement_ids": list(self.candidate_movement_ids),
            "source_kind": self.source_kind,
            "creates_movement": self.creates_movement,
            "statement_date": self.statement_date.isoformat() if self.statement_date else None,
            "amount_cents": self.amount_cents,
            "currency": self.currency,
            "external_id": self.external_id,
            "description": self.description,
            "row_errors": list(self.row_errors),
        }


@dataclass(frozen=True)
class RegisterPreview:
    """The immutable plan one staged import resolves to, right now."""

    import_id: int
    request_id: str
    account_id: int
    profile_id: int
    mapping_hash: str
    original_filename: str
    file_sha256: str
    byte_length: int
    trusted_namespace: str | None
    decisions: tuple
    counts: dict
    proposed_new_movement_count: int
    proposed_new_movement_total_cents: int
    signature: str

    def by_disposition(self, disposition: str) -> tuple:
        return tuple(d for d in self.decisions if d.disposition == disposition)

    def decision_for(self, ordinal: int) -> RowDecision | None:
        return next((d for d in self.decisions if d.ordinal == ordinal), None)

    def as_dict(self) -> dict:
        return {
            "import_id": self.import_id,
            "request_id": self.request_id,
            "account_id": self.account_id,
            "profile_id": self.profile_id,
            "mapping_hash": self.mapping_hash,
            "original_filename": self.original_filename,
            "file_sha256": self.file_sha256,
            "byte_length": self.byte_length,
            "trusted_namespace": self.trusted_namespace,
            "decisions": [d.as_dict() for d in self.decisions],
            "counts": dict(self.counts),
            "proposed_new_movement_count": self.proposed_new_movement_count,
            "proposed_new_movement_total_cents": self.proposed_new_movement_total_cents,
            "signature": self.signature,
        }


def preview_register_import(import_id, *, trusted_namespace=None) -> RegisterPreview:
    """Resolve one staged import into typed, read-only register proposals."""
    statement_import = _load_import(import_id)
    account = statement_import.profile.account
    _check_account(account)
    namespace = _clean_namespace(trusted_namespace)

    rows = list(statement_import.rows.order_by("ordinal"))
    file_errors = tuple(statement_import.file_errors or ())

    # --- account-scoped facts, one batch query per fact family --------------
    movements = list(
        StatementMovement.objects
        .filter(account_id=account.pk)
        .select_related("original_row", "original_row__statement_import")
        .order_by("id"))
    movement_ids_by_row: dict = {}
    trusted_movements: dict = {}
    register_facts: dict = {}
    for movement in movements:
        movement_ids_by_row.setdefault(movement.original_row_id, set()).add(movement.pk)
        if movement.external_namespace and movement.external_id:
            trusted_movements[(movement.external_namespace, movement.external_id)] = movement
        origin = movement.original_row.statement_import
        if origin.pk != statement_import.pk and origin.file_sha256 != statement_import.file_sha256:
            register_facts.setdefault(
                _fact_key(movement.statement_date, movement.amount_cents,
                          movement.currency),
                []).append(movement.pk)
    for source_row_id, movement_id in StatementMovementSource.objects.filter(
            movement__account_id=account.pk).values_list("source_row_id", "movement_id"):
        movement_ids_by_row.setdefault(source_row_id, set()).add(movement_id)

    same_byte_imports = list(
        StatementImport.objects
        .filter(profile__account_id=account.pk,
                file_sha256=statement_import.file_sha256,
                byte_length=statement_import.byte_length)
        .exclude(pk=statement_import.pk)
        .select_related("profile").order_by("id"))
    rows_by_import_ordinal: dict = {}
    rows_by_import: dict = {}
    if same_byte_imports:
        for row in StatementImportRow.objects.filter(
                statement_import_id__in=[i.pk for i in same_byte_imports]
        ).order_by("statement_import_id", "ordinal"):
            rows_by_import_ordinal[(row.statement_import_id, row.ordinal)] = row
            rows_by_import.setdefault(row.statement_import_id, []).append(row)
    # A staged file that could not be read at all (file-level parse errors, or
    # not one valid row) is recorded history, not a competing reading of these
    # bytes: it neither conflicts with a valid import of the same file nor can
    # it be chosen to settle one.
    competing = [i for i in same_byte_imports if _effective_reading(i, rows_by_import)]
    same_mapping_ids = [i.pk for i in competing
                        if i.profile_id == statement_import.profile_id]
    other_mapping_ids = [i.pk for i in competing
                         if i.profile_id != statement_import.profile_id]
    settled = StatementInterpretationDecision.objects.filter(
        account_id=account.pk,
        file_sha256=statement_import.file_sha256,
        byte_length=statement_import.byte_length).first()
    if settled is not None and statement_import.profile_id == settled.profile_id:
        # These bytes have a settled reading, and this import is read under it:
        # the other mappings no longer hold this plan in Needs Review, so its
        # rows resolve on their own evidence.
        other_mapping_ids = []

    locked_ranges = [
        (checkpoint.pk, checkpoint.period_start, checkpoint.period_end)
        for checkpoint in StatementReconciliation.objects.filter(
            account_id=account.pk, status=RECONCILIATION_LOCKED).order_by("period_start", "id")]

    foreign_ids = set()
    if namespace:
        staged_ids = [row.external_id for row in rows if row.external_id]
        if staged_ids:
            foreign_ids = set(
                StatementMovement.objects
                .filter(external_namespace=namespace, external_id__in=staged_ids)
                .exclude(account_id=account.pk)
                .values_list("external_id", flat=True))

    valid_fact_counts: dict = {}
    trusted_id_counts: dict = {}
    for row in rows:
        if _row_problem(row, file_errors) is None:
            key = _fact_key(row.statement_date, row.amount_cents, row.currency)
            valid_fact_counts[key] = valid_fact_counts.get(key, 0) + 1
            if namespace and row.external_id:
                trusted_id_counts[row.external_id] = (
                    trusted_id_counts.get(row.external_id, 0) + 1)

    # --- one decision per staged row, in file order ---------------------------
    decisions = []
    for row in rows:
        decisions.append(_decide_row(
            row, statement_import, file_errors, movement_ids_by_row,
            trusted_movements, register_facts, rows_by_import_ordinal,
            same_mapping_ids, other_mapping_ids, locked_ranges, foreign_ids,
            valid_fact_counts, trusted_id_counts, namespace, settled))

    counts = {name: sum(1 for d in decisions if d.disposition == name)
              for name in DISPOSITIONS
              if any(d.disposition == name for d in decisions)}
    new_decisions = [d for d in decisions if d.creates_movement]
    signature = hashlib.sha256(json.dumps(
        {
            "import": statement_import.pk,
            "file_sha256": statement_import.file_sha256,
            "byte_length": statement_import.byte_length,
            "profile": statement_import.profile_id,
            "mapping_hash": statement_import.profile.mapping_hash,
            "account": {
                "id": account.pk,
                "type": account.account_type,
                "ownership": account.ownership,
                "currency": account.currency,
            },
            "namespace": namespace,
            "decisions": [[d.decision_id, d.disposition, d.reason_code,
                           list(d.candidate_movement_ids), _decision_facts(d)]
                          for d in decisions],
        },
        sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()

    return RegisterPreview(
        import_id=statement_import.pk,
        request_id=str(statement_import.request_id),
        account_id=account.pk,
        profile_id=statement_import.profile_id,
        mapping_hash=statement_import.profile.mapping_hash,
        original_filename=statement_import.original_filename,
        file_sha256=statement_import.file_sha256,
        byte_length=statement_import.byte_length,
        trusted_namespace=namespace,
        decisions=tuple(decisions),
        counts=counts,
        proposed_new_movement_count=len(new_decisions),
        proposed_new_movement_total_cents=sum(d.amount_cents for d in new_decisions),
        signature=signature,
    )


# --- internals ---------------------------------------------------------------


def _decide_row(row, statement_import, file_errors, movement_ids_by_row,
                trusted_movements, register_facts, rows_by_import_ordinal,
                same_mapping_ids, other_mapping_ids, locked_ranges, foreign_ids,
                valid_fact_counts, trusted_id_counts, namespace, settled) -> RowDecision:
    def build(disposition, reason_code, reason, candidates=(), source_kind=None,
              creates=False) -> RowDecision:
        return RowDecision(
            decision_id=_decision_id(statement_import, row, disposition,
                                     reason_code, candidates),
            row_id=row.pk,
            ordinal=row.ordinal,
            disposition=disposition,
            reason_code=reason_code,
            reason=reason,
            candidate_movement_ids=tuple(candidates),
            source_kind=source_kind,
            creates_movement=creates,
            statement_date=row.statement_date,
            amount_cents=row.amount_cents,
            currency=row.currency or CURRENCY_USD,
            external_id=row.external_id,
            description=row.description,
            row_errors=tuple(row.errors or ()),
        )

    problem = _row_problem(row, file_errors)
    if problem is not None:
        reason_code, reason = problem
        return build(DISPOSITION_INVALID, reason_code, reason)

    fact_key = _fact_key(row.statement_date, row.amount_cents, row.currency)
    bound = sorted(movement_ids_by_row.get(row.pk, ()))
    if len(bound) > 1:
        return build(
            DISPOSITION_REVIEW, "row_bound_to_multiple_movements",
            f"this row is already bound to movements {bound}, which cannot both "
            "be right: review the register before confirming anything.",
            tuple(bound))
    if bound:
        return build(
            DISPOSITION_LINKED, "already_reviewed",
            f"already reviewed: this row is an accepted source of movement "
            f"{bound[0]}, so nothing new is proposed for it.",
            tuple(bound))

    if settled is not None and statement_import.profile_id != settled.profile_id:
        candidates = tuple(sorted(_bound_candidates(
            other_mapping_ids, row.ordinal, rows_by_import_ordinal, movement_ids_by_row)))
        return build(
            DISPOSITION_REVIEW, "interpretation_not_selected",
            f"the owner already settled how these exact bytes are read on this "
            f"account: decision {settled.pk} chose mapping "
            f"{settled.mapping_hash[:12]} (profile {settled.profile_id}), and this "
            f"file was staged under mapping "
            f"{statement_import.profile.mapping_hash[:12]} "
            f"(profile {statement_import.profile_id}). These rows are kept and "
            "shown as the rejected reading, and nothing is registered for them: "
            "replacing a settled reading is correction work, not a second choice.",
            candidates)

    if other_mapping_ids:
        candidates = tuple(sorted(_bound_candidates(
            other_mapping_ids, row.ordinal, rows_by_import_ordinal, movement_ids_by_row)))
        return build(
            DISPOSITION_REVIEW, "same_bytes_different_mapping",
            "the exact same bytes were also staged for this account under a "
            f"different column mapping (imports {other_mapping_ids}): two active "
            "interpretations of one file need an explicit owner decision before "
            "either one is registered.",
            candidates)

    replay_candidates = sorted(_bound_candidates(
        same_mapping_ids, row.ordinal, rows_by_import_ordinal, movement_ids_by_row))
    if len(replay_candidates) > 1:
        return build(
            DISPOSITION_REVIEW, "replay_matches_multiple_movements",
            f"this file's exact bytes replay to more than one movement "
            f"({replay_candidates}) at this record position, so which movement "
            "this occurrence belongs to must be decided by the owner.",
            tuple(replay_candidates))

    trusted_movement = None
    if namespace and row.external_id:
        trusted_movement = trusted_movements.get((namespace, row.external_id))
    facts_agree = (
        trusted_movement is not None
        and (row.statement_date, row.amount_cents, row.currency or CURRENCY_USD)
        == _movement_facts(trusted_movement))

    overlap_candidates = sorted(register_facts.get(fact_key, ()))

    # Strong existing links first: an exact same-byte/ordinal replay or a
    # compatible trusted id adds provenance to a movement this account already
    # holds, so it changes evidence only and is not hidden by a formal lock.
    if replay_candidates:
        if trusted_movement is not None and trusted_movement.pk != replay_candidates[0]:
            return build(
                DISPOSITION_REVIEW, "replay_and_trusted_id_disagree",
                f"this record position replays movement {replay_candidates[0]}, "
                f"while the trusted id {row.external_id!r} names movement "
                f"{trusted_movement.pk}: the two strong links disagree about "
                "which movement this occurrence belongs to, so it stays in "
                "Needs Review instead of one of them being picked.",
                tuple(sorted(set(replay_candidates) | {trusted_movement.pk})))
        return build(
            DISPOSITION_REPLAY, "exact_file_replay",
            "the same file bytes under the same account mapping already "
            f"registered this record position as movement {replay_candidates[0]}: "
            "this occurrence is kept as provenance, not as a second movement.",
            tuple(replay_candidates), MOVEMENT_SOURCE_REIMPORT)

    if trusted_movement is not None and not facts_agree:
        return build(
            DISPOSITION_REVIEW, "trusted_id_conflict",
            f"the trusted id {row.external_id!r} already belongs to movement "
            f"{trusted_movement.pk} with different date, cents or currency: the "
            "id and the file cannot both be taken at face value, so this row "
            "stays in Needs Review.",
            (trusted_movement.pk,))

    if namespace and row.external_id and trusted_id_counts.get(row.external_id, 0) > 1:
        candidates = sorted({trusted_movement.pk} if trusted_movement else set())
        return build(
            DISPOSITION_REVIEW, "repeated_trusted_id_in_one_file",
            f"the trusted id {row.external_id!r} appears on "
            f"{trusted_id_counts[row.external_id]} rows of this one file: a "
            "stable id names one economic event, so which row it names is not "
            "known here and none of these rows may be registered as new "
            "movements, even when their amounts match."
            + (f" The id already names movement {trusted_movement.pk}." if candidates else ""),
            tuple(candidates))

    if trusted_movement is not None:
        return build(
            DISPOSITION_TRUSTED, "trusted_id_matches_facts",
            f"the reviewed id namespace {namespace!r} matches movement "
            f"{trusted_movement.pk}, and the date, cents and currency agree: "
            "this occurrence is accepted as another source of that movement.",
            (trusted_movement.pk,), MOVEMENT_SOURCE_TRUSTED_ID)

    locked = next((c for c in locked_ranges
                   if c[1] <= row.statement_date <= c[2]), None)
    if locked is not None:
        surfaced = sorted(set(replay_candidates) | set(overlap_candidates)
                          | ({trusted_movement.pk} if trusted_movement else set()))
        return build(
            DISPOSITION_LOCKED, "locked_range",
            f"{row.statement_date} falls inside the formally locked checkpoint "
            f"{locked[0]} ({locked[1]} to {locked[2]}) of this account: a new "
            "movement is refused here, and the resolution state stays visible "
            "until that checkpoint is reopened for review.",
            tuple(surfaced))

    if overlap_candidates:
        return build(
            DISPOSITION_OVERLAP, "weak_overlap_in_another_file",
            "the same date, cents and currency already appear in another "
            f"statement file of this account (movements {overlap_candidates}): "
            "this may be the same purchase or a second one, and only the owner "
            "can decide which. Nothing is merged or guessed.",
            tuple(overlap_candidates))

    notes = []
    if valid_fact_counts.get(fact_key, 0) > 1:
        reason_code = "distinct_repeat_in_one_file"
        reason = ("this row looks identical to another row of the same file, "
                  "and identical-looking rows in one file are separate "
                  "occurrences: the file's own order is the only evidence "
                  "here, so it is proposed as its own movement.")
    else:
        reason_code = "first_occurrence"
        reason = ("nothing in this account's register carries these exact "
                  "facts from another file, so this is proposed as a new "
                  "movement.")
    if row.external_id and not namespace:
        notes.append("its external id is kept for reading only: no reviewed id "
                     "namespace was supplied, so it is never trusted")
    elif row.external_id and row.external_id in foreign_ids:
        notes.append(f"the id {row.external_id!r} also appears on another "
                     "account's register, and ids are never trusted across "
                     "accounts")
    if row.amount_cents == 0:
        notes.append("a zero amount is a real no-balance-change record and is preserved")
    if notes:
        reason += " " + "; ".join(notes) + "."
    return build(DISPOSITION_NEW, reason_code, reason, (),
                 MOVEMENT_SOURCE_ORIGINAL, True)


def _bound_candidates(import_ids, ordinal, rows_by_import_ordinal,
                      movement_ids_by_row) -> set:
    found = set()
    for import_id in import_ids:
        prior = rows_by_import_ordinal.get((import_id, ordinal))
        if prior is not None:
            found |= movement_ids_by_row.get(prior.pk, set())
    return found


def _effective_reading(statement_import, rows_by_import) -> bool:
    """True when this staged import actually read the file: no file-level parse
    errors, and at least one row the parser could validate.

    A staging that could not read the file at all is preserved history about a
    failed attempt. It asserts no financial facts, so it is never a competing
    interpretation of the same bytes and never a candidate for settling one.
    """
    if statement_import.file_errors:
        return False
    return any(_row_problem(row, ()) is None
               for row in rows_by_import.get(statement_import.pk, ()))


def conflicting_interpretations(statement_import) -> list:
    """Every account-scoped reading of these exact bytes, this one first.

    These are the interpretations a mapping decision chooses between: the same
    preserved bytes, on the same account, staged under different mapping
    versions. Readings that could not parse the file are reported as what they
    are — recorded, not effective — so they can be seen but never contaminate a
    valid import or be selected. Entries are ``{"import", "profile",
    "staged_rows", "valid_rows", "effective"}`` in stable import-id order.
    """
    candidates = [statement_import] + list(
        StatementImport.objects
        .filter(profile__account_id=statement_import.profile.account_id,
                file_sha256=statement_import.file_sha256,
                byte_length=statement_import.byte_length)
        .exclude(pk=statement_import.pk)
        .select_related("profile").order_by("id"))
    rows_by_import: dict = {}
    for row in StatementImportRow.objects.filter(
            statement_import_id__in=[entry.pk for entry in candidates]
    ).order_by("statement_import_id", "ordinal"):
        rows_by_import.setdefault(row.statement_import_id, []).append(row)
    readings = []
    for entry in candidates:
        rows = rows_by_import.get(entry.pk, [])
        readings.append({
            "import": entry,
            "profile": entry.profile,
            "staged_rows": len(rows),
            "valid_rows": sum(1 for row in rows
                              if _row_problem(row, tuple(entry.file_errors or ())) is None),
            "effective": _effective_reading(entry, rows_by_import),
        })
    return readings


def _movement_facts(movement) -> tuple:
    return (movement.statement_date, movement.amount_cents, movement.currency)


def _fact_key(statement_date, amount_cents, currency) -> tuple:
    return (
        statement_date.isoformat() if statement_date else None,
        amount_cents,
        currency or CURRENCY_USD,
    )


def _row_problem(row, file_errors):
    if file_errors:
        return ("file_level_errors",
                "this file was recorded with file-level parse errors, so none "
                "of its rows may become register activity: correct the mapping "
                "or the file and stage it again.")
    if row.errors:
        return ("row_has_parser_errors",
                f"the parser flagged this row ({row.errors[0]}): it stays in "
                "Needs Review until the row is explained.")
    if row.statement_date is None or row.amount_cents is None:
        return ("row_not_parsed",
                "this row has no usable date and amount yet, so it cannot "
                "become a register movement.")
    if (row.currency or CURRENCY_USD) != CURRENCY_USD:
        return ("row_currency_unsupported",
                f"V1 statements are USD only, and this row states "
                f"{row.currency}.")
    return None


def _normalized_row_facts(row) -> list:
    """The row facts a decision is made from, in JSON-safe normalized form."""
    return [
        row.ordinal,
        row.statement_date.isoformat() if row.statement_date else None,
        row.amount_cents,
        row.currency or CURRENCY_USD,
        row.external_id,
        row.description,
        list(row.errors or ()),
    ]


def _decision_facts(decision) -> list:
    return [
        decision.ordinal,
        decision.statement_date.isoformat() if decision.statement_date else None,
        decision.amount_cents,
        decision.currency,
        decision.external_id,
        decision.description,
        list(decision.row_errors),
    ]


def _decision_id(statement_import, row, disposition, reason_code, candidates) -> str:
    """Stable for one database state: it names the staged file, mapping
    version, account scope, the record position with its exact normalized row
    facts, and the candidate movements this proposal was made against, so a
    confirmation can detect that the register or the source facts changed
    under it."""
    account = statement_import.profile.account
    payload = json.dumps(
        {
            "import": statement_import.pk,
            "file_sha256": statement_import.file_sha256,
            "profile": statement_import.profile_id,
            "mapping_hash": statement_import.profile.mapping_hash,
            "account": {
                "id": account.pk,
                "type": account.account_type,
                "ownership": account.ownership,
                "currency": account.currency,
            },
            "ordinal": row.ordinal,
            "facts": _normalized_row_facts(row),
            "disposition": disposition,
            "reason_code": reason_code,
            "candidates": list(candidates),
        },
        sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:DECISION_ID_LENGTH]


def _load_import(import_id) -> StatementImport:
    try:
        statement_import = (
            StatementImport.objects
            .select_related("profile", "profile__account")
            .filter(pk=import_id).first())
    except (ValueError, TypeError) as exc:
        raise RegisterImportMissing(f"invalid statement import id {import_id!r}: {exc}")
    if statement_import is None:
        raise RegisterImportMissing(
            f"no staged statement import with id {import_id!r}: preview a "
            "staged import id from the statement list")
    return statement_import


def _check_account(account) -> None:
    if not account.is_active:
        raise RegisterAccountError(
            f"account '{account.name}' is not active: reactivate it before "
            "reading its register")
    if account.currency != CURRENCY_USD:
        raise RegisterAccountError(
            f"account '{account.name}' is {account.currency}: V1 statements "
            "are USD only")
    if account.account_type not in SUPPORTED_BALANCE_TYPES:
        raise RegisterAccountError(
            f"account '{account.name}' has type '{account.account_type}', "
            "which has no defined balance direction")


def _clean_namespace(trusted_namespace) -> str | None:
    if trusted_namespace is None:
        return None
    if not isinstance(trusted_namespace, str):
        raise RegisterNamespaceError(
            "trusted_namespace must be a namespace name, or omitted to leave "
            "external ids untrusted")
    namespace = trusted_namespace.strip()
    if not namespace:
        raise RegisterNamespaceError(
            "trusted_namespace cannot be blank: omit it to leave external ids "
            "untrusted")
    if len(namespace) > MAX_NAMESPACE_LENGTH:
        raise RegisterNamespaceError(
            f"trusted_namespace is too long ({len(namespace)} characters, max "
            f"{MAX_NAMESPACE_LENGTH})")
    if any(ord(char) < 32 or ord(char) == 127 for char in namespace):
        raise RegisterNamespaceError(
            "trusted_namespace cannot contain control characters")
    return namespace
