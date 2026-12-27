"""M6-005 (phase 1): read-only statement reconciliation preview.

One entry point, no UI, no writes, no ledger:

``preview_statement_reconciliation(account_id, *, period_start, period_end,
statement_balance_cents, statement_evidence=None, coverage_ranges=())``
    Read one tracked account's canonical M4 opening checkpoint
    (``ledger_cutover.current_checkpoint_state`` — the accepted guided read,
    M4-005 extended review U4), sum the account's own signed canonical
    ``StatementMovement`` cents over the inclusive statement period, compare
    opening + movements with the owner-entered statement closing balance, and
    return an immutable ``StatementReconciliationPreview``. Nothing here
    creates, edits, confirms or posts anything: the later confirmation slice
    (ticket checkpoint 2) binds its review snapshot to this preview's
    ``snapshot_digest``. Earlier history, review snapshots and write paths are
    deliberately outside this phase.

Controlling contracts
---------------------
* ``M0_CUTOVER_CONTRACT.md`` §Registers, checkpoints, and later backfill: each
  statement reconciliation compares the opening balance plus all in-period
  source-row movements with the next statement closing balance; classification
  never changes the real account balance; a card uses its own liability
  balance/sign convention and checkpoint.
* ``DEC-M6-ANCHOR-001`` (LOCKED): a verified statement closing balance covers
  the statement through its closing date; the next forward statement period
  starts the following day. A coverage range touching the anchor date overlaps
  the checkpoint's inclusive coverage and is reported, never folded in.
* ``DEC-CLOSE-001``: a period closes once statement balances match and
  consequential imports are resolved. This preview reports the three facts
  readiness depends on — arithmetic, explicit source coverage, and unresolved
  row decisions — separately, so a period can balance and still lack coverage.

Separate facts, never blended
-----------------------------
* Arithmetic: opening cents + every canonical movement exactly once, in the
  account's own balance direction (funds held for checking/savings, amount
  owed for a card; never projected into cash direction and never summed
  across accounts). Corroborating source occurrences (reimport, trusted id,
  owner duplicate) add lineage, never a second movement.
* Coverage: only owner-supplied ranges with an evidence identity count as
  source coverage. Coverage is never inferred from transaction dates: a valid
  zero-activity period needs its own reviewed coverage range. Ranges without
  evidence are reported invalid; missing or overlapping ranges are reported as
  gaps/overlaps, including overlap with the checkpoint's inclusive coverage.
* Unresolved decisions: in-period canonical movements with no owner
  resolution, in-period statement rows registered as neither a movement nor a
  corroborating occurrence, and non-USD movement currencies are listed here,
  independent of the arithmetic result. A $0 canonical movement with no
  resolution is inconsequential under DEC-CLOSE-001: its status stays visible
  in the lineage but it never blocks readiness; an unsupported currency still
  blocks whatever its amount.

Readiness blocks (``ready`` is False with a stable reason per blocker)
----------------------------------------------------------------------
missing statement evidence, absent checkpoint, stale/locked or unsupported
upstream review path, balance mismatch, coverage gap/overlap/invalid range,
unresolved non-zero movements, unsupported movement currency, unregistered
rows. A formally locked upstream range is refused as a blocker, not adjusted:
the formal lock/unlock policy stays OPEN (M4-PERIOD-001).

Money is exact integer cents throughout; the account row, movements, sources,
import rows and reconciliation rows are only ever read.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date, timedelta

from django.db.models import Max

from . import ledger_cutover
from .statement_imports import SUPPORTED_BALANCE_TYPES
from .models import (
    ACCOUNT_TYPE_CREDIT_CARD,
    CURRENCY_USD,
    RECONCILIATION_LOCKED,
    RECONCILIATION_NEEDS_RECHECK,
    RECONCILIATION_RECONCILED,
    FinancialAccount,
    PeriodImpact,
    StatementImportRow,
    StatementMovement,
    StatementReconciliation,
    StatementReconciliationReview,
)

PREVIEW_VERSION = "m6-005-preview-1"

BALANCE_DIRECTION_FUNDS = "funds_held"
BALANCE_DIRECTION_OWED = "amount_owed"

RESOLUTION_UNRESOLVED = "unresolved"
RESOLUTION_RESOLVED = "resolved"

BLOCKER_STATEMENT_EVIDENCE_MISSING = "statement_evidence_missing"
BLOCKER_CHECKPOINT_ABSENT = "checkpoint_absent"
BLOCKER_CHECKPOINT_UNSUPPORTED = "checkpoint_unsupported"
BLOCKER_UPSTREAM_LOCKED = "upstream_locked"
BLOCKER_UPSTREAM_STALE = "upstream_stale_review"
BLOCKER_BALANCE_MISMATCH = "balance_mismatch"
BLOCKER_COVERAGE_GAP = "coverage_gap"
BLOCKER_COVERAGE_OVERLAP = "coverage_overlap"
BLOCKER_COVERAGE_RANGE_INVALID = "coverage_range_invalid"
BLOCKER_MOVEMENT_UNRESOLVED = "movement_unresolved"
BLOCKER_MOVEMENT_CURRENCY = "movement_currency_unsupported"
BLOCKER_UNREGISTERED_ROWS = "unregistered_statement_rows"
#: Deterministic blocker report order: upstream facts first, then arithmetic,
#: then coverage, then row-level review state.
BLOCKER_ORDER = (
    BLOCKER_CHECKPOINT_ABSENT, BLOCKER_CHECKPOINT_UNSUPPORTED,
    BLOCKER_UPSTREAM_LOCKED, BLOCKER_UPSTREAM_STALE,
    BLOCKER_BALANCE_MISMATCH,
    BLOCKER_COVERAGE_GAP, BLOCKER_COVERAGE_OVERLAP, BLOCKER_COVERAGE_RANGE_INVALID,
    BLOCKER_MOVEMENT_UNRESOLVED, BLOCKER_MOVEMENT_CURRENCY,
    BLOCKER_UNREGISTERED_ROWS, BLOCKER_STATEMENT_EVIDENCE_MISSING,
)


class StatementReconciliationPreviewError(Exception):
    """Base for every statement-reconciliation preview refusal."""


class StatementReconciliationAccountMissing(StatementReconciliationPreviewError):
    """No tracked account with that id."""


class StatementReconciliationAccountUnsupported(StatementReconciliationPreviewError):
    """The account is inactive, not USD, or has no defined balance direction."""


class StatementReconciliationInputError(StatementReconciliationPreviewError):
    """The entered statement bounds, balance, evidence or coverage ranges are
    structurally malformed; nothing is guessed at."""


class StatementReconciliationPeriodError(StatementReconciliationPreviewError):
    """The requested period starts before the day after the verified closing
    date, or a later start is not bridged by exactly one reviewed, reconciled
    checkpoint ending the day before it: DEC-M6-ANCHOR-001 reserves the closing
    date and everything before it to the checkpoint's own statement, asserted
    coverage never bridges skipped dates, and a missing, ambiguous or stale
    preceding-day checkpoint is refused rather than guessed at. A historical
    reconstruction whose period end is not the verified closing date, whose
    checkpoint is unavailable, or whose stated closing balance differs from the
    verified closing cents is refused the same way."""


class StatementReconciliationRecheckTargetError(StatementReconciliationPreviewError):
    """A recheck names something other than the exact checkpoint this period must
    reconfirm: a locked range, another account, a range that does not overlap the
    requested period, a reconciled range whose latest review records no prior
    review since replaced, or a reconciled first-forward range whose verified root
    checkpoint is unchanged, absent, malformed or replaced at a moved closing date
    rather than the same exact one (M6-005). A recheck reconfirms the checkpoint a
    correction moved to Needs Recheck, the reconciled checkpoint whose reviewed
    prior-review lineage has since been replaced, the reconciled checkpoint
    whose verified root was replaced at the boundary it closes, or — through the
    narrow M6-005 remainder recheck (``_remainder_head_facts``) — the remaining
    dates of a Needs Recheck checkpoint a later verified checkpoint cut through,
    and never reaches a new period (M4-PERIOD-001 stays OPEN)."""


@dataclass(frozen=True)
class MovementLineage:
    """One canonical movement with its full source lineage and claim state."""

    movement_id: int
    statement_date: date
    amount_cents: int
    currency: str
    description: str
    original_row_id: int
    original_import_id: int
    source_rows: tuple
    corroboration_row_ids: tuple
    corroboration_count: int
    resolution_status: str
    resolution_kind: str | None
    resolution_event_key: str | None
    resolution_revision: int | None
    counted: bool

    def as_dict(self) -> dict:
        return {
            "movement_id": self.movement_id,
            "statement_date": self.statement_date.isoformat(),
            "amount_cents": self.amount_cents,
            "currency": self.currency,
            "description": self.description,
            "original_row_id": self.original_row_id,
            "original_import_id": self.original_import_id,
            "source_rows": [list(row) for row in self.source_rows],
            "corroboration_row_ids": list(self.corroboration_row_ids),
            "corroboration_count": self.corroboration_count,
            "resolution_status": self.resolution_status,
            "resolution_kind": self.resolution_kind,
            "resolution_event_key": self.resolution_event_key,
            "resolution_revision": self.resolution_revision,
            "counted": self.counted,
        }


@dataclass(frozen=True)
class CoverageRangeFact:
    """One owner-supplied coverage range, evaluated for evidence identity."""

    index: int
    start: date
    end: date
    evidence: dict | None
    counts_as_coverage: bool
    reason: str

    def as_dict(self) -> dict:
        return {
            "index": self.index,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "evidence": self.evidence,
            "counts_as_coverage": self.counts_as_coverage,
            "reason": self.reason,
        }

@dataclass(frozen=True)
class StatementReconciliationPreview:
    """The immutable read one statement reconciliation review is made from."""

    version: str
    account_id: int
    account_name: str
    account_type: str
    ownership: str
    currency: str
    balance_direction: str
    period_start: date
    period_end: date
    checkpoint: dict | None
    opening_balance_cents: int | None
    movement_count: int
    movement_total_cents: int
    corroboration_source_count: int
    movements: tuple
    unsupported_movements: tuple
    unregistered_rows: tuple
    reviewed_periods: tuple
    recheck: dict | None
    prior_review: dict | None
    historical: dict | None
    statement_balance_cents: int
    statement_evidence: dict | None
    computed_closing_balance_cents: int | None
    variance_cents: int | None
    arithmetic_match: bool | None
    coverage_span_start: date
    coverage_ranges: tuple
    coverage_gaps: tuple
    coverage_overlaps: tuple
    coverage_complete: bool
    blockers: tuple
    ready: bool
    snapshot_digest: str

    def blocker_codes(self) -> tuple:
        return tuple(blocker["code"] for blocker in self.blockers)

    def as_dict(self) -> dict:
        return {
            "version": self.version,
            "account_id": self.account_id,
            "account_name": self.account_name,
            "account_type": self.account_type,
            "ownership": self.ownership,
            "currency": self.currency,
            "balance_direction": self.balance_direction,
            "period_start": self.period_start.isoformat(),
            "period_end": self.period_end.isoformat(),
            "checkpoint": self.checkpoint,
            "opening_balance_cents": self.opening_balance_cents,
            "movement_count": self.movement_count,
            "movement_total_cents": self.movement_total_cents,
            "corroboration_source_count": self.corroboration_source_count,
            "movements": [movement.as_dict() for movement in self.movements],
            "unsupported_movements": [m.as_dict() for m in self.unsupported_movements],
            "unregistered_rows": [dict(row) for row in self.unregistered_rows],
            "reviewed_periods": [dict(row) for row in self.reviewed_periods],
            "recheck": self.recheck,
            "prior_review": self.prior_review,
            "historical": self.historical,
            "statement_balance_cents": self.statement_balance_cents,
            "statement_evidence": self.statement_evidence,
            "computed_closing_balance_cents": self.computed_closing_balance_cents,
            "variance_cents": self.variance_cents,
            "arithmetic_match": self.arithmetic_match,
            "coverage_span_start": self.coverage_span_start.isoformat(),
            "coverage_ranges": [rng.as_dict() for rng in self.coverage_ranges],
            "coverage_gaps": [dict(gap) for gap in self.coverage_gaps],
            "coverage_overlaps": [dict(row) for row in self.coverage_overlaps],
            "coverage_complete": self.coverage_complete,
            "blockers": [dict(blocker) for blocker in self.blockers],
            "ready": self.ready,
            "snapshot_digest": self.snapshot_digest,
        }


def _require_date(value, label: str) -> date:
    if isinstance(value, bool) or not isinstance(value, date):
        raise StatementReconciliationInputError(f"{label} must be a date.")
    return value


def _require_cents(value, label: str) -> int:
    """Exact signed integer cents. A positive checkpoint balance can reconcile
    through canonical movements to a negative statement closing balance — an
    overdrawn cash account or a card credit — so the sign belongs to the
    statement and is never refused; only a non-integer is."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise StatementReconciliationInputError(
            f"{label} must be an exact integer number of cents.")
    return value


def _clean_evidence_fields(value: dict) -> dict | None:
    """Normalize a supplied evidence identity; ``None`` when it names no ref."""
    ref = value.get("ref")
    if not isinstance(ref, str) or not ref.strip():
        return None
    kind = value.get("kind")
    label = value.get("label")
    return {
        "kind": kind.strip() if isinstance(kind, str) and kind.strip() else "statement",
        "ref": ref.strip(),
        "label": label.strip() if isinstance(label, str) and label.strip() else None,
    }


def _normalize_statement_evidence(value) -> dict | None:
    """``None`` stays ``None`` (a missing-evidence blocker); a supplied identity
    must name the protected evidence, so a preview cannot be confirmed blind."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise StatementReconciliationInputError(
            "statement_evidence must name the protected statement evidence "
            "(a dict with a non-empty 'ref').")
    cleaned = _clean_evidence_fields(value)
    if cleaned is None:
        raise StatementReconciliationInputError(
            "statement_evidence must carry a non-empty 'ref' naming the protected "
            "statement evidence.")
    return cleaned


def _normalize_coverage_ranges(coverage_ranges) -> list:
    """Preview-only owner facts: each range needs a valid date span; an evidence
    identity decides whether the range counts as coverage, never its dates."""
    if coverage_ranges is None:
        return []
    if not isinstance(coverage_ranges, (list, tuple)):
        raise StatementReconciliationInputError(
            "coverage_ranges must be a list of {start, end, evidence} dicts.")
    ranges: list = []
    for index, entry in enumerate(coverage_ranges):
        if not isinstance(entry, dict):
            raise StatementReconciliationInputError(
                f"Coverage range {index} must be a dict with 'start', 'end' and "
                "'evidence'.")
        start = _require_date(entry.get("start"), f"Coverage range {index} start")
        end = _require_date(entry.get("end"), f"Coverage range {index} end")
        if end < start:
            raise StatementReconciliationInputError(
                f"Coverage range {index} ends before it starts.")
        evidence = entry.get("evidence")
        if evidence is None:
            ranges.append(CoverageRangeFact(
                index=index, start=start, end=end, evidence=None,
                counts_as_coverage=False,
                reason=("The range carries no evidence identity: dates alone never "
                        "prove source coverage (M0_CUTOVER_CONTRACT coverage labels).")))
            continue
        if not isinstance(evidence, dict):
            ranges.append(CoverageRangeFact(
                index=index, start=start, end=end, evidence=None,
                counts_as_coverage=False,
                reason="The range's evidence is malformed: it names no protected source."))
            continue
        cleaned = _clean_evidence_fields(evidence)
        if cleaned is None:
            ranges.append(CoverageRangeFact(
                index=index, start=start, end=end, evidence=None,
                counts_as_coverage=False,
                reason=("The range's evidence names no ref: an evidence-less range is "
                        "reported, never counted as coverage.")))
            continue
        ranges.append(CoverageRangeFact(
            index=index, start=start, end=end, evidence=cleaned,
            counts_as_coverage=True, reason=""))
    return ranges

def preview_statement_reconciliation(
    account_id,
    *,
    period_start: date,
    period_end: date,
    statement_balance_cents: int,
    statement_evidence=None,
    coverage_ranges=None,
    recheck_of=None,
    historical_opening_cents: int | None = None,
    using: str = "default",
) -> StatementReconciliationPreview:
    """Read-only preview of one forward statement reconciliation for one account.

    The starting balance and opening lineage come from the canonical M4
    ``current_checkpoint_state`` read; the in-period arithmetic comes from the
    account's own canonical ``StatementMovement`` rows, each counted exactly
    once as recorded, independent of classification. Coverage is evaluated only
    from the owner-supplied ``coverage_ranges`` (each needs an evidence
    identity). Nothing is written, posted, closed or confirmed here.

    ``recheck_of`` names the id of one ``StatementReconciliation`` this preview
    is reconfirming (checkpoint 2c). When set, the preview authorizes rechecking
    only that exact overlap — the Needs Recheck checkpoint a correction moved, a
    reconciled checkpoint whose latest review records a prior review since
    replaced, or a reconciled first-forward checkpoint whose verified root
    checkpoint has since been replaced while still closing the day exactly
    before it (M6-005) — or, for a Needs Recheck checkpoint a later reanchor cut
    through, its remaining dates from the current verified closing onward
    (M6-005 remainder recheck, validated by ``_remainder_head_facts``) — it
    stays listed in ``reviewed_periods`` but no longer
    blocks the preview as a stale overlap — while every other locked, stale or
    already-reconciled overlap, and every arithmetic, coverage and row decision,
    still blocks exactly as a first forward preview does. The recheck target's
    latest review revision, its current status and the ``PeriodImpact`` rows
    overlapping it are folded into the hashed snapshot; a replaced-lineage target
    also folds the prior review its latest review recorded beside the one this
    period now resolves, a replaced-root target folds the verified root that
    review was taken against beside the current one, and a remainder recheck
    folds the superseded head range beside the current checkpoint identity, so a
    confirmation binds the digest to the exact prior review, root, remainder or
    impact it rechecks.

    A period starting later than the day after the verified closing date is
    allowed only when exactly one same-account reconciled checkpoint ends the
    day before the requested start and its latest review was taken against the
    same verified root checkpoint this preview opens from (M6-005 preview
    slice: one exact preceding day, no chains yet). That predecessor's reviewed
    closing cents open this period and coverage starts at the requested
    ``period_start``; its review identity is folded into the hashed snapshot as
    ``prior_review``. A missing, ambiguous or stale predecessor raises
    ``StatementReconciliationPeriodError``; an exact first-day preview is
    unchanged, digest included.

    ``historical_opening_cents`` (when supplied) switches the preview to a
    historical reconstruction of the statement period that ends at the verified
    checkpoint's closing date: the period end must exactly equal that closing
    date, the stated statement closing balance must equal the checkpoint's
    verified closing cents, and the arithmetic opens from the passed
    reconstructed opening cents instead of the checkpoint closing cents. The
    forward start rules are not applied; the coverage span starts at the
    requested ``period_start`` and the forward checkpoint-closing-date overlap
    check is not applied, because the historical statement itself covers the
    closing date. An unavailable checkpoint or any other period end raises
    ``StatementReconciliationPeriodError``; lock/stale overlaps and row
    blockers still apply. The reconstruction facts are folded into the hashed
    snapshot as ``historical`` only when active, so a forward preview hashes
    exactly the snapshot earlier slices hashed.
    """
    period_start = _require_date(period_start, "period_start")
    period_end = _require_date(period_end, "period_end")
    if period_end < period_start:
        raise StatementReconciliationInputError(
            "period_end cannot fall before period_start.")
    if recheck_of is not None and (
            isinstance(recheck_of, bool) or not isinstance(recheck_of, int)):
        raise StatementReconciliationInputError(
            "recheck_of must be the integer id of the reconciliation being "
            "rechecked.")
    if historical_opening_cents is not None:
        historical_opening_cents = _require_cents(
            historical_opening_cents, "historical_opening_cents")
    statement_balance_cents = _require_cents(
        statement_balance_cents, "statement_balance_cents")
    evidence = _normalize_statement_evidence(statement_evidence)
    ranges = _normalize_coverage_ranges(coverage_ranges)

    account = FinancialAccount.objects.using(using).filter(pk=account_id).first()
    if account is None:
        raise StatementReconciliationAccountMissing(
            f"No tracked account with id {account_id}.")
    if (not account.is_active or account.currency != CURRENCY_USD
            or account.account_type not in SUPPORTED_BALANCE_TYPES):
        raise StatementReconciliationAccountUnsupported(
            f"Account {account.name} is inactive, not USD, or has no defined "
            "balance direction, so its statement cannot be reconciled.")
    balance_direction = (
        BALANCE_DIRECTION_OWED if account.account_type == ACCOUNT_TYPE_CREDIT_CARD
        else BALANCE_DIRECTION_FUNDS)

    # --- opening lineage: the canonical M4 checkpoint read, never a copy ------
    state = ledger_cutover.current_checkpoint_state(account, using=using)
    checkpoint: dict | None = None
    closing_date: date | None = None
    opening_balance_cents: int | None = None
    checkpoint_blocker: tuple | None = None
    prior_review: dict | None = None
    historical: dict | None = None
    if state is None:
        if historical_opening_cents is not None:
            raise StatementReconciliationPeriodError(
                f"{account.name} has no opening checkpoint lineage yet: a "
                "historical reconstruction must bind to the verified closing "
                "date and cents, so it is refused without a checkpoint.")
        checkpoint_blocker = (
            BLOCKER_CHECKPOINT_ABSENT,
            f"{account.name} has no opening checkpoint lineage yet: without the "
            "verified starting balance no forward statement can be reconciled.")
    elif (not state["is_checkpoint"] or state["closing_date"] is None
            or state["closing_balance_cents"] is None):
        if historical_opening_cents is not None:
            raise StatementReconciliationPeriodError(
                f"{account.name}'s newest opening revision {state['revision']} "
                "is not a verified checkpoint: a historical reconstruction "
                "binds to verified closing date and cents and cannot bind to "
                "this unsupported upstream path.")
        checkpoint_blocker = (
            BLOCKER_CHECKPOINT_UNSUPPORTED,
            f"{account.name}'s newest opening revision {state['revision']} is not "
            "a verified checkpoint (it preserves no closing balance/date), so this "
            "upstream path is unsupported for a forward statement preview.")
    else:
        closing_date = state["closing_date"]
        opening_balance_cents = state["closing_balance_cents"]
        checkpoint = {
            "revision": state["revision"],
            "entry_id": state.get("entry_id"),
            "has_journal": state["has_journal"],
            "closing_date": closing_date.isoformat(),
            "closing_balance_cents": opening_balance_cents,
            "source_ref": state.get("source_ref"),
            "reviewer": state.get("reviewer"),
        }
        if historical_opening_cents is not None:
            # Historical reconstruction: the period ends exactly at the verified
            # closing date, the stated closing balance equals the checkpoint's
            # verified cents, and the arithmetic opens from the passed
            # reconstructed opening cents; the forward start checks do not apply.
            if period_end != closing_date:
                raise StatementReconciliationPeriodError(
                    f"A historical statement period must end exactly at the "
                    f"verified closing date {closing_date.isoformat()} "
                    f"(checkpoint revision {state['revision']}), not "
                    f"{period_end.isoformat()}: the reconstruction restates the "
                    "statement the checkpoint was verified from "
                    "(DEC-M6-ANCHOR-001).")
            if statement_balance_cents != opening_balance_cents:
                raise StatementReconciliationPeriodError(
                    f"The stated statement closing balance "
                    f"{statement_balance_cents} cents does not match the "
                    f"verified closing balance {opening_balance_cents} cents of "
                    f"checkpoint revision {state['revision']} on "
                    f"{closing_date.isoformat()}: a historical reconstruction "
                    "binds to the checkpoint's own verified statement "
                    "(DEC-M6-ANCHOR-001).")
            historical = {
                "basis": "reconstructed",
                "opening_balance_cents": historical_opening_cents,
                "root_closing_date": closing_date.isoformat(),
                "root_revision": state["revision"],
            }
            opening_balance_cents = historical_opening_cents
        else:
            expected_start = closing_date + timedelta(days=1)
            if period_start < expected_start:
                raise StatementReconciliationPeriodError(
                    f"The statement period must start exactly the day after the "
                    f"verified closing date {closing_date.isoformat()} (checkpoint "
                    f"revision {state['revision']}): a verified statement balance "
                    "covers the statement through its closing date inclusive "
                    f"(DEC-M6-ANCHOR-001), so the forward period starts "
                    f"{expected_start.isoformat()}. Starting earlier would re-count "
                    "dates the checkpoint's own statement already covers."
                    + (" A stored period whose first days this verified closing "
                       "date now covers is rechecked through its remaining dates, "
                       f"starting {expected_start.isoformat()}, under its own "
                       "recheck id." if recheck_of is not None else ""))
            if period_start > expected_start:
                # A later start is bridged only by the one reviewed checkpoint that
                # ends exactly the day before it (M6-005 preview slice): its
                # reviewed closing cents open this period, never an asserted
                # coverage range over the skipped dates.
                prior_review = _prior_review_facts(
                    using, account, period_start, checkpoint)
                opening_balance_cents = prior_review["closing_balance_cents"]

    # Coverage is measured from the day after the verified anchor (or from the
    # requested start when a reviewed prior-day checkpoint bridges the gap,
    # when a historical reconstruction restates the period the checkpoint
    # itself closes, or when no checkpoint was verified) through the statement
    # end.
    coverage_span_start = (
        closing_date + timedelta(days=1)
        if closing_date is not None and prior_review is None
        and historical is None else period_start)
    if coverage_span_start > period_end:
        coverage_span_start = period_start

    # --- canonical in-period movements, each counted once, with lineage -------
    movement_rows = list(
        StatementMovement.objects.using(using)
        .filter(account=account, statement_date__gte=period_start,
                statement_date__lte=period_end)
        .select_related("original_row", "original_row__statement_import",
                        "resolution")
        .prefetch_related("sources", "sources__source_row",
                          "sources__source_row__statement_import")
        .order_by("statement_date", "id"))
    movements: list = []
    unsupported_movements: list = []
    movement_total_cents = 0
    corroboration_source_count = 0
    unresolved_count = 0
    for movement in movement_rows:
        sources = list(movement.sources.all())
        source_rows = tuple(
            (source.source_row_id, source.source_row.statement_import_id, source.kind)
            for source in sources)
        corroboration = tuple(
            row_id for row_id, _import_id, _kind in source_rows
            if row_id != movement.original_row_id)
        resolution = getattr(movement, "resolution", None)
        if resolution is None:
            status, kind, event_key, revision = RESOLUTION_UNRESOLVED, None, None, None
            if movement.amount_cents != 0:
                unresolved_count += 1
        else:
            status, kind = RESOLUTION_RESOLVED, resolution.kind
            event_key, revision = resolution.event_key, resolution.revision
        lineage = MovementLineage(
            movement_id=movement.pk,
            statement_date=movement.statement_date,
            amount_cents=movement.amount_cents,
            currency=movement.currency,
            description=movement.description,
            original_row_id=movement.original_row_id,
            original_import_id=movement.original_row.statement_import_id,
            source_rows=source_rows,
            corroboration_row_ids=corroboration,
            corroboration_count=len(corroboration),
            resolution_status=status,
            resolution_kind=kind,
            resolution_event_key=event_key,
            resolution_revision=revision,
            counted=movement.currency == account.currency)
        corroboration_source_count += len(corroboration)
        if lineage.counted:
            movement_total_cents += movement.amount_cents
            movements.append(lineage)
        else:
            unsupported_movements.append(lineage)
    # --- ambiguous in-period sources: rows that are neither registered nor ---
    # --- accepted as a corroborating occurrence for one canonical movement ---
    unregistered_rows: list = []
    for row in (
        StatementImportRow.objects.using(using)
        .filter(statement_import__profile__account=account,
                statement_date__gte=period_start, statement_date__lte=period_end)
        .exclude(movement__isnull=False)
        .exclude(movement_source__isnull=False)
        .select_related("statement_import")
        .order_by("statement_import_id", "ordinal")):
        unregistered_rows.append({
            "row_id": row.pk,
            "import_id": row.statement_import_id,
            "original_filename": row.statement_import.original_filename,
            "ordinal": row.ordinal,
            "statement_date": row.statement_date.isoformat(),
            "amount_cents": row.amount_cents,
            "description": row.description,
            "row_errors": list(row.errors or []),
        })

    # --- upstream review state: reconciliations this period overlaps ----------
    reviewed_periods: list = []
    for row in (
        StatementReconciliation.objects.using(using)
        .filter(account=account, period_start__lte=period_end,
                period_end__gte=period_start)
        .order_by("period_start", "id")):
        reviewed_periods.append({
            "reconciliation_id": row.pk,
            "period_start": row.period_start.isoformat(),
            "period_end": row.period_end.isoformat(),
            "status": row.status,
        })

    # --- recheck target: only the exact authorized overlap may be rechecked -----
    recheck: dict | None = None
    if recheck_of is not None:
        recheck = _recheck_facts(
            using, account, recheck_of, period_start, period_end, reviewed_periods,
            prior_review, checkpoint)

    # --- coverage: evaluated from evidence-backed ranges only -----------------
    valid_ranges = [rng for rng in ranges if rng.counts_as_coverage]
    clipped = sorted(
        (rng for rng in valid_ranges
         if min(rng.end, period_end) >= max(rng.start, coverage_span_start)),
        key=lambda rng: (max(rng.start, coverage_span_start), rng.end))
    coverage_gaps: list = []
    coverage_overlaps: list = []
    merged_end: date | None = None
    merged_indices: list = []
    for rng in clipped:
        start = max(rng.start, coverage_span_start)
        end = min(rng.end, period_end)
        if merged_end is None:
            if coverage_span_start <= start - timedelta(days=1):
                coverage_gaps.append(_gap(
                    coverage_span_start, start - timedelta(days=1),
                    closing_date, period_start))
            merged_end, merged_indices = end, [rng.index]
            continue
        if start <= merged_end:
            coverage_overlaps.append({
                "kind": "coverage_ranges",
                "start": start.isoformat(),
                "end": min(end, merged_end).isoformat(),
                "range_indexes": merged_indices + [rng.index],
                "reason": ("Two supplied coverage ranges cover these dates at once: "
                           "an overlap is a review decision, never a silent merge."),
            })
            merged_end = max(merged_end, end)
            merged_indices = merged_indices + [rng.index]
            continue
        if start > merged_end + timedelta(days=1):
            coverage_gaps.append(_gap(
                merged_end + timedelta(days=1), start - timedelta(days=1),
                closing_date, period_start))
        merged_end, merged_indices = end, [rng.index]
    # A span with no coverage at all, or coverage that stops before the
    # statement end, is one more explicit gap: dates never close themselves.
    if merged_end is None:
        coverage_gaps.append(_gap(
            coverage_span_start, period_end, closing_date, period_start))
    elif merged_end < period_end:
        coverage_gaps.append(_gap(
            merged_end + timedelta(days=1), period_end, closing_date, period_start))
    if closing_date is not None and historical is None:
        for rng in valid_ranges:
            if rng.start <= closing_date <= rng.end:
                coverage_overlaps.append({
                    "kind": "checkpoint_coverage",
                    "start": closing_date.isoformat(),
                    "end": closing_date.isoformat(),
                    "range_indexes": [rng.index],
                    "reason": ("The range touches the verified closing date, which the "
                               "checkpoint's own statement already covers inclusive "
                               "(DEC-M6-ANCHOR-001); forward coverage starts the "
                               "following day."),
                })
    coverage_complete = not coverage_gaps

    # --- arithmetic: opening + every canonical movement, once, as recorded ----
    computed_closing_balance_cents: int | None = None
    variance_cents: int | None = None
    arithmetic_match: bool | None = None
    if opening_balance_cents is not None:
        computed_closing_balance_cents = opening_balance_cents + movement_total_cents
        variance_cents = computed_closing_balance_cents - statement_balance_cents
        arithmetic_match = variance_cents == 0

    # --- readiness: each blocker is one separate, named fact ------------------
    blockers: dict = {}

    def _block(code: str, reason: str) -> None:
        blockers.setdefault(code, reason)

    if checkpoint_blocker is not None:
        _block(*checkpoint_blocker)
    if evidence is None:
        _block(
            BLOCKER_STATEMENT_EVIDENCE_MISSING,
            "The statement closing balance was entered without protected evidence "
            "identity: a reconciliation review must name the statement it reads.")
    for row in reviewed_periods:
        if row["status"] == RECONCILIATION_LOCKED:
            _block(
                BLOCKER_UPSTREAM_LOCKED,
                f"This period overlaps the formally locked reconciliation "
                f"{row['reconciliation_id']} ({row['period_start']}.."
                f"{row['period_end']}): a locked range is never previewed forward "
                "as new work (M4-PERIOD-001 stays OPEN).")
        elif row["status"] == RECONCILIATION_NEEDS_RECHECK:
            if recheck is not None and (
                    row["reconciliation_id"] == recheck["reconciliation_id"]):
                # The exact checkpoint this preview is reconfirming: its prior
                # review is what the recheck resolves, so it is not a stale
                # overlap here. Every other Needs Recheck overlap still blocks.
                continue
            _block(
                BLOCKER_UPSTREAM_STALE,
                f"This period overlaps reconciliation {row['reconciliation_id']} "
                f"({row['period_start']}..{row['period_end']}) marked Needs Recheck: "
                "the prior review is retained but unresolved, so this preview is "
                "stale until the recheck is done.")
    if arithmetic_match is False:
        _block(
            BLOCKER_BALANCE_MISMATCH,
            f"Opening {opening_balance_cents} cents + {movement_total_cents} cents "
            f"of canonical movements = {computed_closing_balance_cents} cents, but "
            f"the statement says {statement_balance_cents} cents (variance "
            f"{variance_cents} cents). A mismatch is corrected through review, never "
            "by adjusting a movement or the statement.")
    if coverage_gaps:
        _block(
            BLOCKER_COVERAGE_GAP,
            f"{len(coverage_gaps)} date range(s) in this statement's coverage span "
            "have no evidence-backed source coverage; a balanced period with a "
            "coverage gap is not reconcilable (M0_CUTOVER_CONTRACT coverage labels).")
    if coverage_overlaps:
        _block(
            BLOCKER_COVERAGE_OVERLAP,
            f"{len(coverage_overlaps)} supplied coverage range(s) overlap another "
            "range or the checkpoint's inclusive coverage; overlaps are resolved by "
            "explicit review before confirmation.")
    if any(not rng.counts_as_coverage for rng in ranges):
        _block(
            BLOCKER_COVERAGE_RANGE_INVALID,
            "At least one supplied coverage range carries no valid evidence "
            "identity; coverage is never inferred from dates alone.")
    if unresolved_count:
        _block(
            BLOCKER_MOVEMENT_UNRESOLVED,
            f"{unresolved_count} non-zero in-period canonical movement(s) carry "
            "no owner resolution (unclassified or ambiguous source): "
            "consequential rows must be resolved before a period can close "
            "(DEC-CLOSE-001); a $0 row is inconsequential and only its status "
            "stays visible.")
    if unsupported_movements:
        _block(
            BLOCKER_MOVEMENT_CURRENCY,
            f"{len(unsupported_movements)} in-period movement(s) are not in this "
            "account's currency and are excluded from the arithmetic until reviewed; "
            "v1 statements are USD-only.")
    if unregistered_rows:
        _block(
            BLOCKER_UNREGISTERED_ROWS,
            f"{len(unregistered_rows)} in-period statement row(s) are registered as "
            "neither a canonical movement nor a corroborating occurrence of one: "
            "they are ambiguous sources the register cannot yet explain.")

    ordered_blockers = tuple(
        {"code": code, "reason": blockers[code]}
        for code in BLOCKER_ORDER if code in blockers)

    snapshot = {
        "version": PREVIEW_VERSION,
        "account": {"id": account.pk, "name": account.name,
                    "type": account.account_type, "ownership": account.ownership,
                    "currency": account.currency},
        "checkpoint": checkpoint,
        "period": {"start": period_start.isoformat(), "end": period_end.isoformat()},
        "statement": {"balance_cents": statement_balance_cents, "evidence": evidence},
        "coverage_ranges": [rng.as_dict() for rng in ranges],
        "movements": [movement.as_dict() for movement in movements],
        "unsupported_movements": [movement.as_dict() for movement in unsupported_movements],
        "unregistered_rows": unregistered_rows,
        "reviewed_periods": reviewed_periods,
    }
    if recheck is not None:
        # Only a recheck preview carries these facts, so a first forward
        # preview hashes exactly the snapshot checkpoint 2b hashed.
        snapshot["recheck"] = recheck
    if prior_review is not None:
        # Only a bridged later start carries these facts, so an exact first-day
        # preview hashes exactly the snapshot earlier slices hashed.
        snapshot["prior_review"] = prior_review
    if historical is not None:
        # Only a historical reconstruction carries these facts, so a forward
        # preview hashes exactly the snapshot earlier slices hashed.
        snapshot["historical"] = historical
    snapshot_digest = hashlib.sha256(
        json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    return StatementReconciliationPreview(
        version=PREVIEW_VERSION,
        account_id=account.pk,
        account_name=account.name,
        account_type=account.account_type,
        ownership=account.ownership,
        currency=account.currency,
        balance_direction=balance_direction,
        period_start=period_start,
        period_end=period_end,
        checkpoint=checkpoint,
        opening_balance_cents=opening_balance_cents,
        movement_count=len(movements),
        movement_total_cents=movement_total_cents,
        corroboration_source_count=corroboration_source_count,
        movements=tuple(movements),
        unsupported_movements=tuple(unsupported_movements),
        unregistered_rows=tuple(unregistered_rows),
        reviewed_periods=tuple(reviewed_periods),
        recheck=recheck,
        prior_review=prior_review,
        historical=historical,
        statement_balance_cents=statement_balance_cents,
        statement_evidence=evidence,
        computed_closing_balance_cents=computed_closing_balance_cents,
        variance_cents=variance_cents,
        arithmetic_match=arithmetic_match,
        coverage_span_start=coverage_span_start,
        coverage_ranges=tuple(ranges),
        coverage_gaps=tuple(coverage_gaps),
        coverage_overlaps=tuple(coverage_overlaps),
        coverage_complete=coverage_complete,
        blockers=ordered_blockers,
        ready=not ordered_blockers,
        snapshot_digest=snapshot_digest,
    )


def _gap(gap_start: date, gap_end: date, closing_date: date | None,
         period_start: date) -> dict:
    """One uncovered interval, classified by where it sits against the anchor."""
    kind = "within_period"
    if closing_date is not None and gap_start == closing_date + timedelta(days=1) \
            and gap_start < period_start:
        kind = "after_checkpoint"
    return {
        "kind": kind,
        "start": gap_start.isoformat(),
        "end": gap_end.isoformat(),
        "days": (gap_end - gap_start).days + 1,
        "reason": ("No evidence-backed coverage range covers these dates: the "
                   "register cannot claim they were reviewed."),
    }


def _prior_review_facts(using, account, period_start: date,
                        checkpoint: dict) -> dict:
    """Validate the full reviewed chain from the requested start back to the
    verified checkpoint's closing date, then return the immediate
    predecessor's facts.

    Each ``_prior_review_step`` resolves the one reconciled-or-locked
    checkpoint ending exactly the day before the start it opens. The chain is
    then walked backwards: every ancestor's freshly resolved facts must match
    exactly the ``prior_review`` its child's review snapshot recorded, so a
    stale ancestor is refused (DEC-M6-ANCHOR-001). The dates must chain
    strictly inside the span between the verified checkpoint closing and the
    requested start, and the ancestor that opens the chain must start the day
    after the checkpoint closes and carry no prior review of its own.
    """
    first, snapshot = _prior_review_step(using, account, period_start,
                                         checkpoint)
    facts = first
    requested_start = period_start
    root_start = (date.fromisoformat(str(checkpoint["closing_date"]))
                  + timedelta(days=1))
    while facts["period_start"] != root_start.isoformat():
        child = facts
        previous_start = date.fromisoformat(child["period_start"])
        if not (root_start < previous_start < requested_start):
            raise StatementReconciliationPeriodError(
                f"The reviewed chain from {root_start.isoformat()} to "
                f"{requested_start.isoformat()} steps to a period starting "
                f"{previous_start.isoformat()}, outside that span: the chain "
                "cannot bridge the gap to the verified checkpoint or loop back "
                "to this period (DEC-M6-ANCHOR-001).")
        link = snapshot.get("prior_review")
        if not isinstance(link, dict):
            raise StatementReconciliationPeriodError(
                f"The review {child['review_id']} of reconciliation "
                f"{child['reconciliation_id']} preserves no prior_review "
                f"lineage in its snapshot, yet its period starts "
                f"{child['period_start']}, after the verified checkpoint "
                f"closing on {checkpoint['closing_date']}: the reviewed chain "
                "cannot bridge this period (DEC-M6-ANCHOR-001).")
        facts, snapshot = _prior_review_step(using, account, previous_start,
                                             checkpoint)
        if facts != link:
            raise StatementReconciliationPeriodError(
                f"Review {child['review_id']} of reconciliation "
                f"{child['reconciliation_id']} records its predecessor as "
                f"reconciliation {link.get('reconciliation_id')} review "
                f"{link.get('review_id')} revision "
                f"{link.get('review_revision')} "
                f"({link.get('period_start')}..{link.get('period_end')}) at "
                f"{link.get('closing_balance_cents')} cents, but that "
                f"predecessor now resolves as reconciliation "
                f"{facts['reconciliation_id']} review {facts['review_id']} "
                f"revision {facts['review_revision']} "
                f"({facts['period_start']}..{facts['period_end']}) at "
                f"{facts['closing_balance_cents']} cents: the ancestor is "
                "stale against the current records and cannot bridge this "
                "period (DEC-M6-ANCHOR-001).")
    if snapshot.get("prior_review") is not None:
        raise StatementReconciliationPeriodError(
            f"Reconciliation {facts['reconciliation_id']} opens the chain at "
            f"{facts['period_start']}, the day after the verified checkpoint "
            f"closes, yet its review {facts['review_id']} still records a "
            "prior_review: the chain root must open directly from the "
            "verified checkpoint (DEC-M6-ANCHOR-001).")
    return first


def _prior_review_step(using, account, period_start: date,
                       checkpoint: dict) -> tuple[dict, dict]:
    """Resolve the one reviewed checkpoint ending exactly the day before a
    later requested start and return its facts together with its review
    snapshot (M6-005: one exact preceding day per step; the
    ``_prior_review_facts`` wrapper walks the chain through those snapshots).

    A later start is bridged only by exactly one same-account reconciled or
    locked ``StatementReconciliation`` whose ``period_end`` is ``period_start
    - 1`` day and whose latest accepted review was taken against the same
    verified root checkpoint (revision, source ref, closing date and closing
    balance) this preview opens from. That review's statement closing cents
    are the only balance a later start may open from; a missing, ambiguous or
    stale predecessor is refused, never guessed at (DEC-M6-ANCHOR-001). A
    locked checkpoint is read-only but remains a verified bridge.
    """
    previous_day = period_start - timedelta(days=1)
    candidates = list(
        StatementReconciliation.objects.using(using)
        .filter(account=account, period_end=previous_day))
    if not candidates:
        raise StatementReconciliationPeriodError(
            f"No reconciled or locked checkpoint of {account.name} ends "
            f"{previous_day.isoformat()}, the day exactly before the requested "
            f"start {period_start.isoformat()}: a later start is bridged only "
            "by the reviewed statement covering the days between the verified "
            "checkpoint and this period (DEC-M6-ANCHOR-001).")
    if len(candidates) > 1:
        raise StatementReconciliationPeriodError(
            f"{len(candidates)} reconciled or locked checkpoints of "
            f"{account.name} end "
            f"{previous_day.isoformat()} (ids "
            f"{', '.join(str(row.pk) for row in sorted(candidates, key=lambda row: row.pk))}): "
            "the preceding statement day must be one exact reviewed "
            "checkpoint, never an ambiguous choice.")
    predecessor = candidates[0]
    if predecessor.status not in (RECONCILIATION_RECONCILED,
                                  RECONCILIATION_LOCKED):
        raise StatementReconciliationPeriodError(
            f"Reconciliation {predecessor.pk} ends {previous_day.isoformat()} "
            f"with status {predecessor.status}: only a reconciled or a locked "
            "(read-only, verified) checkpoint may bridge a later start "
            "(DEC-M6-ANCHOR-001).")
    review = (
        StatementReconciliationReview.objects.using(using)
        .filter(reconciliation=predecessor).order_by("-revision").first())
    if review is None:
        raise StatementReconciliationPeriodError(
            f"Reconciliation {predecessor.pk} "
            f"({predecessor.period_start.isoformat()}.."
            f"{predecessor.period_end.isoformat()}) carries no accepted review: "
            "an unreviewed checkpoint cannot open a later statement period.")
    snapshot = review.snapshot if isinstance(review.snapshot, dict) else {}
    prior_checkpoint = snapshot.get("checkpoint")
    if not isinstance(prior_checkpoint, dict):
        raise StatementReconciliationPeriodError(
            f"The latest review {review.review_id} of reconciliation "
            f"{predecessor.pk} preserves no checkpoint lineage in its snapshot: "
            "a predecessor that cannot name the verified opening it was reviewed "
            "against cannot bridge this period.")
    for key in ("revision", "source_ref", "closing_date",
                "closing_balance_cents"):
        if prior_checkpoint.get(key) != checkpoint.get(key):
            raise StatementReconciliationPeriodError(
                f"Reconciliation {predecessor.pk} (review {review.review_id} "
                f"revision {review.revision}) was reviewed against opening "
                f"checkpoint revision "
                f"{prior_checkpoint.get('revision')}, closing "
                f"{prior_checkpoint.get('closing_date')} at "
                f"{prior_checkpoint.get('closing_balance_cents')} cents, not "
                f"the current verified checkpoint revision "
                f"{checkpoint['revision']}, closing "
                f"{checkpoint['closing_date']} at "
                f"{checkpoint['closing_balance_cents']} cents: the predecessor "
                "is stale against the current root checkpoint and cannot "
                "bridge this period.")
    statement = snapshot.get("statement")
    closing_cents = (statement.get("balance_cents")
                     if isinstance(statement, dict) else None)
    if isinstance(closing_cents, bool) or not isinstance(closing_cents, int):
        raise StatementReconciliationPeriodError(
            f"The latest review {review.review_id} of reconciliation "
            f"{predecessor.pk} preserves no reviewed closing balance cents in "
            "its snapshot: a later start may only open from the predecessor's "
            "reviewed closing cents.")
    return {
        "reconciliation_id": predecessor.pk,
        "review_id": str(review.review_id),
        "review_revision": review.revision,
        "period_start": predecessor.period_start.isoformat(),
        "period_end": predecessor.period_end.isoformat(),
        "closing_balance_cents": closing_cents,
    }, snapshot


def _recheck_facts(using, account, recheck_of, period_start, period_end,
                   reviewed_periods, prior_review, checkpoint) -> dict:
    """Resolve the recheck target and fold it, its latest review revision and the
    overlapping ``PeriodImpact`` rows into the facts a recheck digest binds to.

    The target must be one of this account's reconciliations already overlapping
    this period, and it must be the exact checkpoint this period reconfirms: a
    locked range, another account, or a range that does not overlap is refused
    here, so a recheck can authorize only that exact checkpoint and never reach a
    new period (DEC-M6-ANCHOR-001, M4-PERIOD-001).

    A stored reconciled target is eligible only through one of the two narrow
    M6-005 rechecks, and only after the exact bounds and lock checks below. Either
    its latest immutable review snapshot records a ``prior_review`` for the same
    preceding reconciliation this period's chain freshly resolves, at a review id
    and revision that have since been replaced — the lineage this checkpoint was
    reviewed against is gone — and both prior review identities are folded into
    the facts. Or, when no such replaced lineage stands, ``_replaced_root_facts``
    validates the replaced-root case against the ``checkpoint`` this preview opens
    from: either the current verified root still closes the day exactly before this
    checkpoint's own period at the same closing date the stored review named, or the
    root moved earlier and a first-forward checkpoint whose old root closed the day
    before it is carried back by the freshly validated bridge ``prior_review``; the
    snapshot must name a verified root identity that differs from the current one,
    and both root identities are then folded into the facts (the earlier-root bridge
    also folds the current bridge it reconfirms through). Each case folds the
    target's current status too, so the digest binds the exact lineage or root
    replacement being reconfirmed. A reconciled target with neither — no recorded
    lineage, a recorded prior review that still matches the current one, or the same
    verified root it was reviewed against — is refused here; a missing, ambiguous or
    stale upstream chain was already refused by ``_prior_review_facts``, before this
    helper runs.

    The one bounds exception (M6-005 later-opening slice): a Needs-Recheck target
    whose stored bounds differ from the request is validated by
    ``_remainder_head_facts`` — the narrow remainder recheck for a stored period a
    later reanchor cut through, where the current verified checkpoint now covers
    the stored period's first days and the exact stored bounds can never be
    reconfirmed again. The digest then folds the superseded head range and the
    current checkpoint identity beside the stored bounds, the target's status and
    the impacts; the preview's own period names the reviewed remainder.
    Confirmation amends the checkpoint to that remainder through that recorded
    action (see ``statement_reconciliation_confirmation``).
    """
    overlap = next((row for row in reviewed_periods
                    if row["reconciliation_id"] == recheck_of), None)
    if overlap is None:
        raise StatementReconciliationRecheckTargetError(
            f"recheck target {recheck_of} is not a reconciliation of account "
            f"{account.pk} overlapping {period_start}..{period_end}: a recheck "
            "reconfirms the exact checkpoint a correction moved, never a new "
            "period")
    target = StatementReconciliation.objects.using(using).filter(
        pk=recheck_of, account=account).first()
    if target is None:  # defensive: the overlap row named a row no longer there
        raise StatementReconciliationRecheckTargetError(
            f"recheck target {recheck_of} no longer exists for account "
            f"{account.pk}: nothing was previewed for it")
    if target.status == RECONCILIATION_LOCKED:
        raise StatementReconciliationRecheckTargetError(
            f"recheck target {recheck_of} is formally locked: a locked range is "
            "never reopened by a recheck (M4-PERIOD-001 stays OPEN)")
    if target.status not in (RECONCILIATION_NEEDS_RECHECK,
                             RECONCILIATION_RECONCILED):
        raise StatementReconciliationRecheckTargetError(
            f"recheck target {recheck_of} is {target.status}, not Needs Recheck: "
            "only a checkpoint a correction moved to Needs Recheck is rechecked")
    superseded_head: dict | None = None
    if target.period_start != period_start or target.period_end != period_end:
        # The one bounds exception in M6-005: the remainder recheck, validated
        # by ``_remainder_head_facts`` below, where a reanchor moved the
        # verified checkpoint *inside* the stored Needs-Recheck period so the
        # stored start can never be reconfirmed again. Every other wider or
        # narrower request stays refused.
        superseded_head = _remainder_head_facts(
            recheck_of, target, checkpoint, period_start, period_end)
    recorded_prior: dict | None = None
    recorded_root: dict | None = None
    if target.status == RECONCILIATION_RECONCILED:
        # The two narrow M6-005 cases: a reconciled forward statement whose latest
        # review points at a prior review revision that has since been replaced,
        # or one whose verified root checkpoint has since been replaced at the
        # same exact boundary it closes.
        latest = (StatementReconciliationReview.objects.using(using)
                  .filter(reconciliation=target).order_by("-revision").first())
        latest_snapshot = (latest.snapshot if latest is not None
                           and isinstance(latest.snapshot, dict) else {})
        recorded = latest_snapshot.get("prior_review")
        if (isinstance(recorded, dict) and prior_review is not None
                and recorded.get("reconciliation_id")
                == prior_review["reconciliation_id"]
                and (recorded.get("review_id"), recorded.get("review_revision"))
                != (prior_review["review_id"], prior_review["review_revision"])):
            recorded_prior = recorded
        else:
            recorded_root = _replaced_root_facts(
                recheck_of, target, latest, latest_snapshot, checkpoint,
                period_start, period_end, prior_review)
    prior_revision = StatementReconciliationReview.objects.using(using).filter(
        reconciliation=target).aggregate(Max("revision"))["revision__max"] or 0
    account_code = f"FA-{account.pk}"
    impacts = []
    for impact in (PeriodImpact.objects.using(using)
                   .filter(date_from__lte=period_end, date_to__gte=period_start)
                   .order_by("event_key", "revision")):
        if account_code in (impact.account_codes or []):
            impacts.append({
                "event_key": impact.event_key, "revision": impact.revision,
                "strategy": impact.strategy,
                "date_from": impact.date_from.isoformat(),
                "date_to": impact.date_to.isoformat(),
            })
    facts = {
        "reconciliation_id": target.pk,
        "period_start": target.period_start.isoformat(),
        "period_end": target.period_end.isoformat(),
        # The status this checkpoint carries now: a confirmation rechecks only the
        # checkpoint it previewed, Needs Recheck or reconciled alike.
        "prior_status": target.status,
        "prior_review_revision": prior_revision,
        "period_impacts": impacts,
    }
    if recorded_prior is not None:
        # Only a replaced-lineage recheck carries these two identities, so a Needs
        # Recheck recheck hashes exactly the facts checkpoint 2c hashed.
        facts["prior_review"] = dict(recorded_prior)
        facts["current_prior_review"] = dict(prior_review)
    if recorded_root is not None:
        # Only a replaced-root recheck carries these two root identities, so a
        # Needs Recheck or replaced-lineage recheck hashes exactly the facts
        # earlier slices hashed.
        facts["recorded_checkpoint"] = dict(recorded_root)
        facts["current_checkpoint"] = dict(checkpoint)
        if prior_review is not None:
            # Only the earlier-root bridge recheck also names the freshly
            # validated current bridge it reconfirms through, so the same-date
            # replaced-root recheck (no bridge) hashes exactly the facts the
            # earlier root-recheck slice hashed.
            facts["current_prior_review"] = dict(prior_review)
    if superseded_head is not None:
        # Only a remainder recheck carries these facts: the stored bounds the
        # facts above already name, the remainder this preview's own period
        # names, the head the current verified checkpoint superseded, and that
        # checkpoint's identity. Every earlier recheck digest shape is
        # unchanged, because no other case reaches this fold.
        facts["superseded_head"] = dict(superseded_head)
        facts["current_checkpoint"] = dict(checkpoint)
    return facts


# The verified root identity, as ``_prior_review_step`` compares it: a checkpoint
# is the same verified root only when all four of these still match.
_ROOT_IDENTITY_KEYS = ("revision", "source_ref", "closing_date",
                       "closing_balance_cents")


def _replaced_root_facts(recheck_of, target, latest, latest_snapshot, checkpoint,
                         period_start, period_end, prior_review=None) -> dict:
    """Validate the narrow M6-005 replaced-root recheck and return the verified
    root the stored review was taken against.

    The only reconciled first-forward checkpoint this slice reconfirms is one
    whose verified root has since been replaced *at the same boundary*: the
    current verified checkpoint must still close the day exactly before this
    checkpoint's own period (DEC-M6-ANCHOR-001 reserves every earlier date to the
    root's own statement), at the same closing date the stored review names, and
    the latest immutable review snapshot must name a root identity — revision,
    source ref, closing date, closing cents — that differs from the current one.
    A root whose closing date moved, a target with no accepted review, a snapshot
    that preserves no checkpoint lineage, an account with no current verified
    checkpoint, and a root that is still the one that review was taken against are
    each refused here unless the earlier-root bridge case below applies. Other
    moved-anchor cases remain unsupported by this recheck (M6-005 boundary).

    The one extension is the earlier-root bridge, and only this exact shape: the
    stored review had no prior review of its own (a genuine first-forward
    checkpoint), its verified root closed the day exactly before this checkpoint's
    period, the current verified root now closes *earlier* than that stored root,
    and ``prior_review`` — the bridge ``_prior_review_facts`` freshly validated
    against the current root — ends the day exactly before this checkpoint's own
    period. The bridge, not a skipped gap, carries the recheck back to the moved
    opening. A bridge that is missing, stale against the current root or ambiguous
    was already refused by ``_prior_review_facts``; a stored root that is not a
    well-formed first-forward closing, a current root that is not earlier, a bridge
    that does not end the day before this period, and wrong bounds or a lock are
    each refused here. A later-dated anchor or arbitrary pre-anchor history is
    never recovered by this recheck (M6-005 boundary).
    """
    if latest is None:
        raise StatementReconciliationRecheckTargetError(
            f"recheck target {recheck_of} carries no accepted review: nothing names "
            "the verified root that checkpoint was reviewed against, so a replaced "
            "root cannot be established for it")
    recorded = latest_snapshot.get("checkpoint")
    if not isinstance(recorded, dict):
        raise StatementReconciliationRecheckTargetError(
            f"the latest review {latest.review_id} of recheck target {recheck_of} "
            "preserves no checkpoint lineage in its snapshot: a root replacement is "
            "measured against the verified root the stored review named")
    if (any(key not in recorded for key in _ROOT_IDENTITY_KEYS)
            or isinstance(recorded["revision"], bool)
            or not isinstance(recorded["revision"], int)
            or recorded["revision"] < 1
            or isinstance(recorded["closing_balance_cents"], bool)
            or not isinstance(recorded["closing_balance_cents"], int)):
        raise StatementReconciliationRecheckTargetError(
            f"the latest review {latest.review_id} of recheck target {recheck_of} "
            "has malformed checkpoint identity: a root replacement cannot be "
            "established from incomplete or invalid reviewed facts")
    if checkpoint is None:
        raise StatementReconciliationRecheckTargetError(
            f"recheck target {recheck_of} cannot be rechecked against a replaced "
            "root: this account carries no current verified checkpoint, so there is "
            "no standing root identity the stored root could have been replaced by")
    try:
        recorded_closing = date.fromisoformat(str(recorded.get("closing_date")))
    except (TypeError, ValueError):
        raise StatementReconciliationRecheckTargetError(
            f"the latest review {latest.review_id} of recheck target {recheck_of} "
            f"names checkpoint closing date {recorded.get('closing_date')!r}, which "
            "is not a date: the root lineage that review recorded is malformed")
    current_closing = date.fromisoformat(str(checkpoint["closing_date"]))
    if prior_review is not None and latest_snapshot.get("prior_review") is None:
        # The earlier-root bridge: the verified root moved earlier and a freshly
        # validated reviewed bridge carries this recheck back to the moved
        # opening. Only this exact shape is recovered here — a target whose own
        # stored review already recorded a prior review is a bridged checkpoint,
        # whose replaced lineage is the other recheck, not this one.
        if not (current_closing < recorded_closing):
            raise StatementReconciliationRecheckTargetError(
                f"recheck target {recheck_of} cannot be rechecked against a "
                f"replaced root through a bridge: the current verified checkpoint "
                f"closes {current_closing.isoformat()}, not earlier than the root "
                f"{recorded_closing.isoformat()} the stored review named; a root "
                "that moved later or stayed put is not supported by this "
                "bridge recheck (M6-005)")
        if recorded_closing + timedelta(days=1) != period_start:
            raise StatementReconciliationRecheckTargetError(
                f"recheck target {recheck_of} spans {target.period_start}.."
                f"{target.period_end}, but the stored review names a root closing "
                f"{recorded_closing.isoformat()}, not the day exactly before this "
                "checkpoint's own period: only a first-forward checkpoint whose "
                "old root closed the day before it is rechecked through a bridge "
                "(M6-005)")
        bridge_end = prior_review.get("period_end")
        if bridge_end != (period_start - timedelta(days=1)).isoformat():
            raise StatementReconciliationRecheckTargetError(
                f"recheck target {recheck_of} bridges from a predecessor ending "
                f"{bridge_end!r}, not the day exactly before its own period "
                f"{(period_start - timedelta(days=1)).isoformat()}: the freshly "
                "validated bridge must end the day before this checkpoint "
                "(DEC-M6-ANCHOR-001)")
    elif (current_closing + timedelta(days=1) != period_start
            or recorded_closing != current_closing):
        raise StatementReconciliationRecheckTargetError(
            f"recheck target {recheck_of} spans {target.period_start}.."
            f"{target.period_end}, but the current verified checkpoint closes "
            f"{current_closing.isoformat()} and the stored review names "
            f"{recorded_closing.isoformat()}: this recheck reconfirms a "
            "first-forward checkpoint only while the replacement root closes the "
            "day exactly before it at the same closing date it was reviewed "
            "against; this moved-root case is not supported by the recheck "
            "(M6-005)")
    recorded_identity = {key: recorded.get(key) for key in _ROOT_IDENTITY_KEYS}
    current_identity = {key: checkpoint.get(key) for key in _ROOT_IDENTITY_KEYS}
    if recorded_identity == current_identity:
        raise StatementReconciliationRecheckTargetError(
            f"recheck target {recheck_of} is {target.status}, not Needs Recheck: its "
            f"latest review {latest.review_id} was taken against verified checkpoint "
            f"revision {current_identity['revision']}, source "
            f"{current_identity['source_ref']}, closing "
            f"{current_identity['closing_date']} at "
            f"{current_identity['closing_balance_cents']} cents, which is still the "
            "current verified root and the unchanged lineage this period opens "
            "from; a reconciled checkpoint is rechecked only when its reviewed "
            "prior review or its verified root checkpoint has since been replaced")
    return recorded


def _remainder_head_facts(recheck_of, target, checkpoint, period_start,
                          period_end) -> dict:
    """Validate the narrow M6-005 remainder recheck and return the head range
    the current verified checkpoint superseded inside the stored period.

    The one shape this recovers: an accepted reanchor moved the verified
    checkpoint to a *later* closing date that falls inside a stored period, and
    the reanchor's own period-safety guard moved that period to Needs Recheck
    with its prior review retained (M4-PERIOD-001). The checkpoint's own
    verified statement now covers the stored period's first days through its
    closing date inclusive (DEC-M6-ANCHOR-001), so the stored period's exact
    bounds can never be reconfirmed again — and the retained Needs Recheck
    record would otherwise block every later statement that overlaps it. This
    recheck reviews only the remaining dates: a period starting exactly the day
    after the current verified closing and ending exactly on the stored
    period's end. Confirmation amends the checkpoint to that remainder as part
    of that recorded review action (see
    ``statement_reconciliation_confirmation``); every earlier review snapshot
    stays byte-identical.

    Everything else stays refused here: a reconciled target (its paths are the
    exact-bounds rechecks), a target the checkpoint does not reach (its start
    is after the verified closing — recheck its exact bounds instead), a
    remainder that does not start exactly the day after the verified closing,
    a changed period end (only the head the checkpoint itself now covers may
    be dropped), and a stored period the checkpoint fully covers (no remaining
    dates exist; the stored review is retained as it stands). Other moved-anchor
    cases, including a later anchor outside every stored period, are not
    recovered by any recheck (M6-005 boundary).
    """
    if target.status != RECONCILIATION_NEEDS_RECHECK:
        raise StatementReconciliationRecheckTargetError(
            f"recheck target {recheck_of} spans {target.period_start}.."
            f"{target.period_end}, not the requested {period_start}..{period_end}: "
            "a recheck reconfirms the checkpoint's exact period, never a wider or "
            "narrower range; only a Needs Recheck checkpoint a reanchor moved "
            "inside the current verified closing has a remainder recheck (M6-005)")
    if checkpoint is None:
        raise StatementReconciliationRecheckTargetError(
            f"recheck target {recheck_of} cannot be remainder-rechecked: this "
            "account has no current verified checkpoint whose closing date could "
            "cover the stored period's first days (DEC-M6-ANCHOR-001)")
    closing_raw = str(checkpoint["closing_date"])
    try:
        closing = date.fromisoformat(closing_raw)
    except ValueError:
        raise StatementReconciliationRecheckTargetError(
            f"recheck target {recheck_of} cannot be remainder-rechecked: the "
            f"current verified checkpoint closing date {closing_raw!r} is not a "
            "date: the root lineage this preview opens from is malformed")
    if target.period_end <= closing:
        raise StatementReconciliationRecheckTargetError(
            f"recheck target {recheck_of} spans {target.period_start}.."
            f"{target.period_end}, not the requested {period_start}..{period_end}: "
            f"it ends on or before the current verified closing "
            f"{closing.isoformat()}: the checkpoint's own verified statement now "
            "covers this stored period whole, so no remaining dates exist to "
            "recheck; the stored review is retained, and a fully superseded "
            "period has no recheck path (M6-005)")
    if target.period_start > closing:
        raise StatementReconciliationRecheckTargetError(
            f"recheck target {recheck_of} spans {target.period_start}.."
            f"{target.period_end}, not the requested {period_start}..{period_end}: "
            f"it starts after the current verified closing {closing.isoformat()}, "
            "so the checkpoint covers none of this stored period's days and no "
            f"first days are superseded; recheck its exact bounds "
            f"{target.period_start}..{target.period_end} instead (M6-005)")
    if period_end != target.period_end:
        raise StatementReconciliationRecheckTargetError(
            f"recheck target {recheck_of} ends {target.period_end}, not the "
            f"requested {period_end}: a remainder recheck keeps the stored "
            "period's exact end and drops only the first days the current "
            "verified checkpoint itself covers (M6-005)")
    expected_start = closing + timedelta(days=1)
    if period_start != expected_start:
        raise StatementReconciliationRecheckTargetError(
            f"recheck target {recheck_of} cannot be rechecked from "
            f"{period_start}: the remainder starts exactly the day after the "
            f"current verified closing {closing.isoformat()}, that is "
            f"{expected_start.isoformat()} (DEC-M6-ANCHOR-001)")
    return {"start": target.period_start.isoformat(), "end": closing.isoformat()}
