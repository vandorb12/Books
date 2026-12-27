"""M6-005 (checkpoints 2b-2c): the first forward confirmation and its recheck.

One entry point, no UI, no ledger posting:

``confirm_statement_reconciliation(account_id, *, period_start, period_end,
statement_balance_cents, evidence_ref, coverage_ranges, reviewer, reason,
expected_digest, request_id=None)``
    Rebuild the read-only preview inside one write transaction, verify the
    protected statement bytes against their evidence row, resolve every cited
    coverage range to a real same-account source, refuse every blocker, and
    then — in that same transaction — append one immutable
    ``StatementReconciliationReview`` snapshot and record the period's
    ``StatementReconciliation`` checkpoint as reconciled.

Recheck (checkpoint 2c)
-----------------------
Passing ``recheck_of=<reconciliation id>`` reconfirms one existing checkpoint
instead of opening a new one: the checkpoint a correction moved to Needs Recheck,
or (M6-005) the reconciled checkpoint whose latest immutable review records a
prior review of the same preceding reconciliation this period now opens from, at a
review id and revision that have since been replaced. The preview authorizes
rechecking only that exact overlap — it stays visible but no longer blocks the
preview — while every other locked, stale or already-reconciled overlap, and every
arithmetic, coverage and row decision, still blocks. The recheck target's id,
current status, latest review revision and overlapping ``PeriodImpact`` rows are
folded into the hashed digest; a reconciled target also folds the prior review its
latest review recorded beside the one this period now resolves, so the confirmation
is bound to the prior review and impact it rechecks. Confirmation rechecks only
while that checkpoint still carries the status the preview recorded, then atomically
appends this checkpoint's next immutable revision and holds it reconciled, keeping
every earlier review snapshot, the checkpoint's retained prior review and its
locks. Without ``recheck_of`` the behavior, digest and request fingerprint are
exactly the first forward confirmation, so a review recorded before any recheck
still replays.

Remainder recheck (M6-005 later-opening slice)
----------------------------------------------
When a reanchor moved the verified checkpoint to a later closing date *inside*
a stored period, that period's exact bounds can never be reconfirmed (the
checkpoint's own verified statement now covers its first days) and the retained
Needs Recheck record would block every later overlapping statement forever. The
preview validates this one shape (``_remainder_head_facts``) and the confirmation
rechecks the stored checkpoint over its remaining dates only: the request starts
exactly the day after the current verified closing and ends exactly on the
stored period's end. The digest binds the stored bounds, the superseded head
range and the current checkpoint identity. Inside the same transaction the
confirmation re-verifies that the stored bounds still stand, appends the next
immutable revision (whose snapshot names the remainder period beside the recheck
facts), and — as part of that recorded action, never a silent overwrite — amends
the checkpoint's start to the reviewed remainder. Every earlier review snapshot
stays byte-identical, and the review history shows both bounds and why the head
was superseded. Every other bounds change stays refused.

Review reason (the owner-review audit gap this slice closes)
------------------------------------------------------------
``reason`` is validated once here and then recorded twice for different
reasons: as the checkpoint's current ``note`` (the mutable operational fact a
later recheck may replace) and as this review's own immutable
``review_reason``. Each accepted revision therefore keeps the exact words it was
confirmed with, so a recheck no longer loses the earlier review's reason text.
A review recorded before ``review_reason`` existed keeps NULL, meaning its words
were not recorded; no confirmation, replay or recheck infers a reason for it
from the checkpoint note, a retained prior review or a hash. The snapshot digest
does not include the reason; the request fingerprint already hashes it. Adding
this field changes neither fingerprint shape nor legacy replay behavior.

Controlling contracts
---------------------
* ``M6_005_TICKET.md`` checkpoint 2: confirm an eligible preview atomically
  with an immutable review snapshot bound to the account, bounds, exact
  amounts, protected evidence, source coverage, row lineage and the upstream
  revision; keep each accepted snapshot inspectable.
* ``DEC-M6-ANCHOR-001`` (LOCKED): this slice confirms only the exact first
  forward period after the verified opening checkpoint — the preview's own
  period rule enforces the start, and an already-reviewed overlapping range
  is refused here, so no later period is reachable in this slice.
* ``DEC-CLOSE-001``: readiness is the preview's — arithmetic, evidence-backed
  coverage, and resolved consequential rows — never a weaker re-check.
* ``M0_RETENTION.md`` and ``V1_PORTABILITY.md``: the accepted review is
  append-only. A later recheck appends the next revision of the checkpoint;
  this snapshot is never edited or erased (M4-PERIOD-001 stays OPEN).

Refusals (nothing is written in any of these cases)
---------------------------------------------------
* malformed inputs, unknown evidence, or evidence preserved for another
  account (stored evidence must belong to this account);
* the protected file missing from storage, or its bytes no longer matching
  the evidence row's SHA-256 and byte length — checked inside the
  transaction, always;
* a coverage range that resolves to no same-account protected evidence or no
  registered same-account statement import, or whose import carries file
  errors, any row with an unparseable/null statement date, no in-range data
   rows, or in-range rows with parse errors;
* a live preview whose digest no longer equals the reviewed digest (stale),
  or any preview blocker, including locked and needs-recheck overlaps;
* a period overlapping an already reconciled checkpoint: one accepted review
  per checkpoint revision, never a second confirmation — the only exception is
  the exact target this preview validated as a replaced-prior-review recheck;
* a retried request id with a changed payload: one request means one thing.

SQLite note (M0_TECHNICAL_PLAN.md): ``select_for_update()`` is ineffective
here, so a genuine concurrency loss is detected the way the M4 commands do —
the database refusing a write over a stale read snapshot, or the durable
``request_id``/revision uniqueness — and is reported as a conflict to retry,
never as success.
"""

from __future__ import annotations

import hashlib
import json
import uuid

from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone

from . import db_conflicts, statement_imports
from .models import (
    RECONCILIATION_RECONCILED,
    StatementImport,
    StatementImportRow,
    StatementReconciliation,
    StatementReconciliationEvidence,
    StatementReconciliationReview,
)
from .statement_reconciliation import (
    StatementReconciliationAccountMissing,
    StatementReconciliationInputError,
    StatementReconciliationPreviewError,
    StatementReconciliationRecheckTargetError,
    preview_statement_reconciliation,
)
from .statement_reconciliation_evidence import (
    EVIDENCE_KIND,
    StatementEvidenceError,
    evidence_identity,
    open_original,
)

COVERAGE_KIND_IMPORT = "statement-import"
COVERAGE_KINDS = (EVIDENCE_KIND, COVERAGE_KIND_IMPORT)


class StatementReconciliationConfirmationError(Exception):
    """Base for every reconciliation-confirmation refusal."""


class ConfirmationInputError(StatementReconciliationConfirmationError):
    """The request itself is malformed: bounds, amounts, ids, reviewer or
    coverage entries are refused before anything is read or written."""


class ConfirmationEvidenceError(StatementReconciliationConfirmationError):
    """The cited protected evidence is unknown, belongs to another account,
    or its preserved bytes no longer match its recorded identity."""


class ConfirmationCoverageError(StatementReconciliationConfirmationError):
    """A cited coverage range resolves to no valid same-account source, or
    its source carries file or row errors."""


class ConfirmationBlockedError(StatementReconciliationConfirmationError):
    """The live preview carries blockers: upstream locked/stale overlaps,
    an already reconciled overlap, arithmetic, coverage or row decisions."""


class ConfirmationStaleError(StatementReconciliationConfirmationError):
    """The preview moved between review and confirmation: the live facts no
    longer hash to the digest the owner reviewed."""


class ConfirmationConflictError(StatementReconciliationConfirmationError):
    """The request id already belongs to a different confirmation, or the
    database refused this write because a competing commit made this read
    stale: retry against a fresh preview."""


def confirm_statement_reconciliation(
    account_id, *, period_start, period_end, statement_balance_cents,
    evidence_ref, coverage_ranges, reviewer, reason, expected_digest,
    historical_opening_cents=None, recheck_of=None, request_id=None,
    using="default",
) -> StatementReconciliationReview:
    """Confirm one forward statement period as reviewed, atomically and once.

    The returned row is the durable review: on an exact retry (same request
    id, same facts) the recorded review is returned and nothing is re-read
    from storage or written; a changed payload under the same request id is
    refused. A fresh request over an already-reviewed overlapping range is
    refused too — a recheck arrives later as the checkpoint's next revision,
    never as a second confirmation of the same facts.

    The accepted review stores the exact validated ``reason`` beside its own
    snapshot, so every revision of a checkpoint keeps its own confirmation
    words; ``StatementReconciliation.note`` stays the checkpoint's current note.

    ``recheck_of`` (checkpoint 2c) reconfirms one existing checkpoint: the one a
    correction moved to Needs Recheck, or the reconciled checkpoint whose latest
    review records a prior review since replaced (M6-005). The preview authorizes
    rechecking only that exact target and binds the digest to its latest review
    revision, its current status and the overlapping ``PeriodImpact`` rows. The
    confirmation rechecks only while that checkpoint still carries the status the
    preview recorded, and then appends this checkpoint's next immutable revision
    and holds it reconciled, keeping every earlier review snapshot and the
    checkpoint's retained prior review. Without it the confirmation is the
    unchanged first forward confirmation, and a review recorded before any recheck
    still replays.
    """
    period_start = _require_date(period_start, "period_start")
    period_end = _require_date(period_end, "period_end")
    if period_end < period_start:
        raise ConfirmationInputError("period_end cannot fall before period_start.")
    statement_balance_cents = _require_cents(
        statement_balance_cents, "statement_balance_cents")
    if historical_opening_cents is not None:
        historical_opening_cents = _require_cents(
            historical_opening_cents, "historical_opening_cents")
    evidence_ref = _require_uuid(evidence_ref, "evidence_ref")
    expected_digest = _require_hex64(expected_digest, "expected_digest")
    reviewer = _require_reviewer(reviewer)
    reason = _require_reason(reason)
    recheck_of = _require_recheck_of(recheck_of)
    request_id = _require_request_id(request_id)
    coverage = _require_coverage(coverage_ranges)
    try:
        account_id = int(account_id)
    except (TypeError, ValueError) as exc:
        raise ConfirmationInputError(
            f"invalid account id {account_id!r}: {exc}") from exc

    fingerprint = _request_fingerprint(
        account_id=account_id, period_start=period_start, period_end=period_end,
        statement_balance_cents=statement_balance_cents, evidence_ref=evidence_ref,
        coverage=coverage, reviewer=reviewer, reason=reason,
        expected_digest=expected_digest,
        historical_opening_cents=historical_opening_cents, recheck_of=recheck_of)

    recorded = StatementReconciliationReview.objects.using(using).filter(
        request_id=request_id).first()
    if recorded is not None:
        if recorded.request_fingerprint != fingerprint:
            raise ConfirmationConflictError(
                f"request {request_id} already belongs to a different statement "
                "reconciliation confirmation: confirm again with a fresh request id")
        return recorded

    try:
        with transaction.atomic(using=using):
            evidence = StatementReconciliationEvidence.objects.using(using).filter(
                evidence_id=evidence_ref).first()
            if evidence is None:
                raise ConfirmationEvidenceError(
                    f"no protected statement evidence with id {evidence_ref}: a "
                    "reconciliation confirmation must cite a preserved statement file")
            if evidence.account_id != account_id:
                raise ConfirmationEvidenceError(
                    f"evidence {evidence_ref} is preserved for account "
                    f"{evidence.account_id}, not account {account_id}: statement "
                    "evidence is never shared between accounts")
            # Mandatory inside the confirmation: the preserved bytes themselves
            # must match the evidence row this review is bound to.
            _verify_evidence_bytes(evidence)
            lineage = _resolve_coverage(using, account_id, coverage)

            preview = preview_statement_reconciliation(
                account_id, period_start=period_start, period_end=period_end,
                statement_balance_cents=statement_balance_cents,
                statement_evidence=evidence_identity(evidence),
                coverage_ranges=[
                    {"start": entry["start"], "end": entry["end"],
                     "evidence": {"kind": entry["kind"],
                                  "ref": str(entry["ref"]),
                                  "label": entry["label"]}}
                    for entry in coverage],
                historical_opening_cents=historical_opening_cents,
                recheck_of=recheck_of,
                using=using)
            snapshot = _snapshot_of(preview)
            digest = _canonical_digest(snapshot)
            if digest != preview.snapshot_digest:
                raise ConfirmationStaleError(
                    "the reconstructed review snapshot no longer hashes to the "
                    "preview's own digest: the review would record facts the "
                    "preview never hashed; nothing was written")
            if preview.blockers:
                raise ConfirmationBlockedError(
                    "this statement period is not confirmable: "
                    + " | ".join(f"{b['code']}: {b['reason']}"
                                 for b in preview.blockers))
            # Checked before the reviewed-digest comparison on purpose: a
            # confirmation is what appends the reconciled checkpoint, so after
            # one the reviewed digest is always stale. The durable refusal is
            # the overlap itself, not the hash. Only the exact target this preview
            # validated as its recheck is excluded: every other reconciled
            # overlap still refuses.
            already = [row for row in preview.reviewed_periods
                       if row["status"] == RECONCILIATION_RECONCILED
                       and not (preview.recheck is not None
                                and row["reconciliation_id"]
                                == preview.recheck["reconciliation_id"])]
            if already:
                raise ConfirmationBlockedError(
                    "this period overlaps an already reconciled checkpoint ("
                    + "; ".join(f"{row['period_start']}..{row['period_end']}"
                                for row in already)
                    + "): an accepted review is append-only, and a recheck "
                    "arrives as the checkpoint's next revision, never as a "
                    "second confirmation")
            if digest != expected_digest:
                raise ConfirmationStaleError(
                    "the live preview no longer hashes to the reviewed digest: "
                    "something changed between preview and confirmation; preview "
                    "again and confirm against the new digest")

            reviewed_at = timezone.now()
            if recheck_of is None:
                reconciliation = StatementReconciliation.objects.using(using).create(
                    account_id=account_id, period_start=period_start,
                    period_end=period_end, status=RECONCILIATION_RECONCILED,
                    reviewed_by=reviewer, reviewed_at=reviewed_at, note=reason)
            else:
                # A recheck never mints a second checkpoint: it reconfirms the one
                # this preview validated, in this transaction.
                reconciliation = StatementReconciliation.objects.using(using).filter(
                    pk=recheck_of, account_id=account_id).first()
                if reconciliation is None:
                    raise ConfirmationBlockedError(
                        f"recheck target {recheck_of} no longer exists for account "
                        f"{account_id}: nothing was written")
                if reconciliation.status != preview.recheck["prior_status"]:
                    raise ConfirmationConflictError(
                        f"recheck target {recheck_of} is {reconciliation.status}, "
                        f"not {preview.recheck['prior_status']} as previewed: another "
                        "confirmation or correction moved this checkpoint between "
                        "preview and confirmation; preview again")
                superseded_head = (preview.recheck.get("superseded_head")
                                   if preview.recheck is not None else None)
                if superseded_head is not None:
                    # Remainder recheck: the stored bounds the preview bound
                    # must still stand exactly — the stored start it named and
                    # the shared end — and the confirmation below amends the
                    # checkpoint's start to the reviewed remainder as part of
                    # this recorded review action.
                    if (reconciliation.period_start.isoformat()
                            != preview.recheck["period_start"]
                            or reconciliation.period_end.isoformat()
                            != period_end.isoformat()):
                        raise ConfirmationConflictError(
                            f"recheck target {recheck_of} no longer spans "
                            f"{reconciliation.period_start}..{reconciliation.period_end}: "
                            "a remainder recheck needs the stored bounds its "
                            "preview bound; preview again")
                elif (reconciliation.period_start != period_start
                        or reconciliation.period_end != period_end):
                    raise ConfirmationConflictError(
                        f"recheck target {recheck_of} no longer spans "
                        f"{reconciliation.period_start}..{reconciliation.period_end}: "
                        "a recheck must name the exact bounds it previewed; "
                        "preview again")
            revision = StatementReconciliationReview.objects.using(using).filter(
                reconciliation=reconciliation).aggregate(
                    Max("revision"))["revision__max"] or 0
            review = StatementReconciliationReview.objects.using(using).create(
                request_id=request_id, reconciliation=reconciliation,
                evidence=evidence, reviewer=reviewer, reviewed_at=reviewed_at,
                # The reason belongs to this review, not only to the mutable
                # checkpoint note: a later recheck appends its own review with
                # its own words, and this stored text never changes again.
                review_reason=reason, revision=revision + 1, snapshot=snapshot,
                evidence_lineage=lineage, preview_digest=digest,
                request_fingerprint=fingerprint)
            if recheck_of is not None:
                # Append first, then hold the same checkpoint reconciled: the
                # retained prior review and every earlier review snapshot survive.
                reconciliation.status = RECONCILIATION_RECONCILED
                reconciliation.reviewed_by = reviewer
                reconciliation.reviewed_at = reviewed_at
                reconciliation.note = reason
                update_fields = ["status", "reviewed_by", "reviewed_at", "note",
                                 "updated_at"]
                if superseded_head is not None:
                    # The remainder recheck's amendment is this recorded action:
                    # the checkpoint now spans the reviewed remainder, while the
                    # stored bounds, the superseded head and the checkpoint
                    # identity that superseded it live on inside every review
                    # snapshot this confirmation appended.
                    reconciliation.period_start = period_start
                    update_fields.append("period_start")
                reconciliation.save(using=using, update_fields=update_fields)
    except StatementReconciliationPreviewError as exc:
        # The preview itself refuses to build these facts: the account or the
        # verified anchor the digest was previewed from is no longer what it
        # was. That is never a silent success.
        if isinstance(exc, (StatementReconciliationInputError,
                            StatementReconciliationAccountMissing)):
            raise ConfirmationInputError(str(exc)) from exc
        if isinstance(exc, StatementReconciliationRecheckTargetError):
            # The named recheck target is not the exact overlap this period
            # reconfirms: a locked, other-account or non-overlapping range, or a
            # reconciled range whose latest review records no prior review since
            # replaced. Nothing is written.
            raise ConfirmationBlockedError(str(exc)) from exc
        raise ConfirmationStaleError(
            f"the preview no longer accepts this request: {exc}") from exc
    except IntegrityError as exc:
        # A concurrent exact replay won the request-id (or revision) race.
        recorded = StatementReconciliationReview.objects.using(using).filter(
            request_id=request_id).first()
        if recorded is not None and recorded.request_fingerprint == fingerprint:
            return recorded
        raise ConfirmationConflictError(
            "this confirmation collides with a concurrent confirmation of the "
            "same checkpoint revision: confirm again with the same request id") from exc
    except DatabaseError as exc:
        if db_conflicts.is_serialization_conflict(exc):
            raise ConfirmationConflictError(
                "the database refused this write because another commit changed "
                "the facts this preview was read from: preview again and confirm "
                "against the fresh digest") from exc
        raise
    return review


# --- internals ---------------------------------------------------------------


def _verify_evidence_bytes(evidence) -> None:
    """Open the preserved original and pin it to the row's recorded identity."""
    try:
        handle = open_original(evidence)
    except StatementEvidenceError as exc:
        raise ConfirmationEvidenceError(
            f"the protected statement file behind evidence {evidence.evidence_id} "
            f"cannot be opened: {exc}") from exc
    try:
        content = handle.read()
    except OSError as exc:
        raise ConfirmationEvidenceError(
            f"the preserved statement file for evidence {evidence.evidence_id} "
            f"could not be read: {exc}") from exc
    finally:
        handle.close()
    if (hashlib.sha256(content).hexdigest() != evidence.file_sha256
            or len(content) != evidence.byte_length):
        raise ConfirmationEvidenceError(
            f"the preserved bytes of evidence {evidence.evidence_id} no longer "
            "match its recorded SHA-256 and byte length: the confirmation is "
            "refused; preserve corrected evidence as a new row instead")


def _verify_import_bytes(statement_import) -> None:
    """Open the registered import's original and pin it to its recorded identity."""
    try:
        handle = statement_imports.open_original(statement_import)
    except statement_imports.StatementImportError as exc:
        raise ConfirmationCoverageError(
            f"the stored file behind statement import {statement_import.request_id} "
            f"cannot be opened: {exc}") from exc
    try:
        content = handle.read()
    except OSError as exc:
        raise ConfirmationCoverageError(
            f"the stored file for statement import {statement_import.request_id} "
            f"could not be read: {exc}") from exc
    finally:
        handle.close()
    if (hashlib.sha256(content).hexdigest() != statement_import.file_sha256
            or len(content) != statement_import.byte_length):
        raise ConfirmationCoverageError(
            f"the stored bytes of statement import {statement_import.request_id} "
            "no longer match its recorded SHA-256 and byte length: coverage "
            "cannot rest on a file that changed after it was registered")


def _resolve_coverage(using, account_id, coverage) -> list:
    """Resolve each cited range to a real same-account protected source.

    A range is valid coverage only when its identity names a preserved
    same-account statement PDF whose bytes still match its row, or a
    registered same-account statement import whose bytes match, whose file
    carries no parse errors, has no row with an unparseable/null statement
    date (such a row's range membership cannot be established), and whose
    in-range rows exist and carry none.
    """
    lineage: list = []
    for entry in coverage:
        start, end, kind, ref = (
            entry["start"], entry["end"], entry["kind"], entry["ref"])
        span = {"start": start.isoformat(), "end": end.isoformat()}
        if kind == EVIDENCE_KIND:
            row = StatementReconciliationEvidence.objects.using(using).filter(
                evidence_id=ref).first()
            if row is None:
                raise ConfirmationCoverageError(
                    f"coverage range {start}..{end} cites evidence {ref} that is "
                    "not preserved statement evidence: only a captured statement "
                    "file counts")
            if row.account_id != account_id:
                raise ConfirmationCoverageError(
                    f"coverage range {start}..{end} cites evidence preserved for "
                    f"account {row.account_id}, not this account: evidence is "
                    "never shared between accounts")
            _verify_evidence_bytes(row)
            lineage.append({
                "range": span, "kind": EVIDENCE_KIND,
                "evidence_id": str(row.evidence_id),
                "original_filename": row.original_filename,
                "file_sha256": row.file_sha256,
                "byte_length": row.byte_length,
            })
        else:
            statement_import = StatementImport.objects.using(using).filter(
                request_id=ref).select_related("profile").first()
            if statement_import is None:
                raise ConfirmationCoverageError(
                    f"coverage range {start}..{end} cites statement import "
                    f"{ref} that was never registered")
            if statement_import.profile.account_id != account_id:
                raise ConfirmationCoverageError(
                    f"coverage range {start}..{end} cites a statement import "
                    "registered for another account: coverage is account-scoped")
            if statement_import.file_errors:
                raise ConfirmationCoverageError(
                    f"statement import {ref} carries file-level parse errors: a "
                    "file the parser could not read is never coverage")
            _verify_import_bytes(statement_import)
            # A row whose date the parser could not read has no membership in
            # any cited range: it can be placed neither inside the range nor
            # ruled out of it, so the range's coverage cannot be established
            # at all. Checked here, over every row of the import, before the
            # in-range selection can silently drop such a row.
            undated = StatementImportRow.objects.using(using).filter(
                statement_import=statement_import,
                statement_date__isnull=True).count()
            if undated:
                raise ConfirmationCoverageError(
                    f"{undated} row(s) of statement import {ref} have no "
                    "parseable statement date: a row whose date cannot be read "
                    "belongs neither inside nor outside the cited range, so "
                    f"{start}..{end} cannot rest on this import")
            rows = list(StatementImportRow.objects.using(using).filter(
                statement_import=statement_import,
                statement_date__gte=start, statement_date__lte=end))
            if not rows:
                raise ConfirmationCoverageError(
                    f"statement import {ref} has no data rows over "
                    f"{start}..{end}: an import with no rows in range is never "
                    "coverage for that range")
            errored = [row for row in rows if row.errors]
            if errored:
                raise ConfirmationCoverageError(
                    f"{len(errored)} row(s) of statement import {ref} in "
                    f"{start}..{end} carry parse errors: coverage cannot rest on "
                    "rows the register could not read")
            lineage.append({
                "range": span, "kind": COVERAGE_KIND_IMPORT,
                "statement_import_request_id": str(statement_import.request_id),
                "original_filename": statement_import.original_filename,
                "file_sha256": statement_import.file_sha256,
                "byte_length": statement_import.byte_length,
                "row_count": len(rows),
            })
    return lineage


def _snapshot_of(preview) -> dict:
    """Rebuild the preview's hashed snapshot from its public fields, exactly
    as ``core.statement_reconciliation`` assembled and hashed it. The
    confirmation re-hashes the result and refuses on any mismatch, so this
    mirror can never silently drift from what the preview actually hashed."""
    facts = {
        "version": preview.version,
        "account": {"id": preview.account_id, "name": preview.account_name,
                    "type": preview.account_type, "ownership": preview.ownership,
                    "currency": preview.currency},
        "checkpoint": preview.checkpoint,
        "period": {"start": preview.period_start.isoformat(),
                   "end": preview.period_end.isoformat()},
        "statement": {"balance_cents": preview.statement_balance_cents,
                      "evidence": preview.statement_evidence},
        "coverage_ranges": [rng.as_dict() for rng in preview.coverage_ranges],
        "movements": [movement.as_dict() for movement in preview.movements],
        "unsupported_movements": [
            movement.as_dict() for movement in preview.unsupported_movements],
        "unregistered_rows": [dict(row) for row in preview.unregistered_rows],
        "reviewed_periods": [dict(row) for row in preview.reviewed_periods],
    }
    if preview.recheck is not None:
        facts["recheck"] = preview.recheck
    if preview.prior_review is not None:
        facts["prior_review"] = preview.prior_review
    if preview.historical is not None:
        facts["historical"] = preview.historical
    return facts


def _canonical_digest(facts: dict) -> str:
    return hashlib.sha256(
        json.dumps(facts, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _request_fingerprint(**facts) -> str:
    """The whole request as one fingerprint: what a replay may repeat and what
    a changed payload under the same request id is refused for.

    ``recheck_of`` is folded in only when this request is a recheck, so the
    fingerprint of a first forward confirmation is byte-identical to the one
    recorded before rechecks existed — a pre-recheck approval still replays.
    ``historical_opening_cents`` likewise folds in only when supplied, so a
    fingerprint recorded before historical reconstruction existed still replays."""
    payload = {
        "account_id": facts["account_id"],
        "period_start": facts["period_start"].isoformat(),
        "period_end": facts["period_end"].isoformat(),
        "statement_balance_cents": facts["statement_balance_cents"],
        "evidence_ref": str(facts["evidence_ref"]),
        "coverage": [{"start": entry["start"].isoformat(),
                      "end": entry["end"].isoformat(),
                      "kind": entry["kind"], "ref": str(entry["ref"]),
                      "label": entry["label"]}
                     for entry in facts["coverage"]],
        "reviewer": facts["reviewer"],
        "reason": facts["reason"],
        "expected_digest": facts["expected_digest"],
    }
    if facts.get("recheck_of") is not None:
        payload["recheck_of"] = facts["recheck_of"]
    if facts.get("historical_opening_cents") is not None:
        payload["historical_opening_cents"] = facts["historical_opening_cents"]
    return _canonical_digest(payload)


def _require_date(value, label):
    from datetime import date
    if isinstance(value, bool) or not isinstance(value, date):
        raise ConfirmationInputError(f"{label} must be a date.")
    return value


def _require_cents(value, label) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfirmationInputError(
            f"{label} must be an exact integer number of cents.")
    return value


def _require_uuid(value, label):
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError) as exc:
        raise ConfirmationInputError(
            f"{label} {value!r} is not a UUID: this request names records by "
            "their stable ids") from exc


def _require_hex64(value, label) -> str:
    if (not isinstance(value, str) or len(value) != 64
            or any(char not in "0123456789abcdef" for char in value.lower())):
        raise ConfirmationInputError(
            f"{label} must be the 64-character SHA-256 digest of the reviewed "
            "preview.")
    return value.lower()


def _require_reviewer(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfirmationInputError(
            "record who reviewed this statement period: the reviewer's name.")
    reviewer = value.strip()
    if len(reviewer) > 150:
        raise ConfirmationInputError("reviewer is too long (max 150 characters)")
    return reviewer


def _require_reason(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfirmationInputError(
            "state the owner's confirmation words for this statement period: "
            "the review records them beside the reviewer.")
    reason = value.strip()
    if len(reason) > 2000:
        raise ConfirmationInputError("reason is too long (max 2000 characters)")
    return reason


def _require_request_id(value):
    if value is None:
        return uuid.uuid4()
    return _require_uuid(value, "request_id")


def _require_recheck_of(value):
    """The id of the existing checkpoint this request reconfirms, or ``None`` for
    the unchanged first forward confirmation."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        try:
            value = int(value)
        except (TypeError, ValueError) as exc:
            raise ConfirmationInputError(
                f"invalid recheck_of {value!r}: a recheck names the integer id of "
                "one existing reconciliation") from exc
    return value


def _require_coverage(coverage_ranges) -> list:
    if coverage_ranges is None or not isinstance(coverage_ranges, (list, tuple)):
        raise ConfirmationInputError(
            "coverage_ranges must be a list of {start, end, evidence} dicts: "
            "a confirmed review names the source covering every date.")
    cleaned: list = []
    for index, entry in enumerate(coverage_ranges):
        if not isinstance(entry, dict):
            raise ConfirmationInputError(
                f"coverage range {index} must be a dict with 'start', 'end' and "
                "'evidence'.")
        start = _require_date(entry.get("start"), f"coverage range {index} start")
        end = _require_date(entry.get("end"), f"coverage range {index} end")
        if end < start:
            raise ConfirmationInputError(
                f"coverage range {index} ends before it starts.")
        evidence = entry.get("evidence")
        if not isinstance(evidence, dict):
            raise ConfirmationInputError(
                f"coverage range {index} carries no evidence identity: dates "
                "alone never prove coverage.")
        kind = evidence.get("kind")
        if kind not in COVERAGE_KINDS:
            raise ConfirmationInputError(
                f"coverage range {index} cites evidence kind {kind!r}: a "
                f"confirmation cites {EVIDENCE_KIND!r} preserved statement "
                f"evidence or {COVERAGE_KIND_IMPORT!r} registered imports.")
        cleaned.append({
            "start": start, "end": end, "kind": kind, "label": _clean_label(evidence.get("label")),
            "ref": _require_uuid(evidence.get("ref"),
                                 f"coverage range {index} evidence ref"),
        })
    return cleaned


def _clean_label(value):
    """Exactly the preview's own label normalization, so the confirmation
    rebuilds the identity the owner reviewed, not a re-labelled one."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None
