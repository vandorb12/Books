"""M6-005 coverage read model: one account's statement date coverage, read-only.

Controlling contracts: ``M6_005_TICKET.md`` checkpoint 3 ("hand off a read model
to M7 that reports date coverage and reasons independently from an individual
statement's review status") and checkpoint 1 ("a period can balance and still
lack coverage"; "show the provenance and direction of reconstruction separately
from verified forward periods"), ``M0_CUTOVER_CONTRACT.md`` §§ Registers and
Coverage, DEC-M6-ANCHOR-001, DEC-CLOSE-001, ``M0_RETENTION.md`` and
``V1_PORTABILITY.md`` (a derived view, never a second source of truth). The
formal lock/unlock policy stays OPEN (M4-PERIOD-001): nothing here locks,
unlocks, rechecks, confirms, imports, amends or posts anything.

The question this model answers
-------------------------------
``StatementReconciliation.status`` and ``core.statement_reconciliation_status``
answer a *per-period* question: was this statement reviewed, and does its
accepted review lineage still resolve today. M7 needs a per-account, per-date
answer instead: which days of this account's history are currently verified
statement coverage, which are reconstructed history, which were reviewed but are
no longer verified, and which were never reviewed at all — each with a reason.
This module answers that without touching one stored fact.

One entry point
---------------
``account_statement_coverage(account_id, *, range_start, range_end, using=...)``
    Reads the account's current verified checkpoint
    (``ledger_cutover.current_checkpoint_state``, normalized through
    ``statement_reconciliation_status.current_root_checkpoint``), every stored
    ``StatementReconciliation`` of that account with its immutable latest
    accepted ``StatementReconciliationReview`` (highest revision), and each
    review's saved ``evidence_lineage``. It derives, for the caller's inclusive
    ``[range_start, range_end]`` date range: the currently verified coverage
    ranges, the explicit gaps with their kind and reason, a per-period report of
    stored status, effective lineage status and reasons, and a day-by-day
    summary. The result is a plain JSON-serializable dict with exact ISO dates,
    integer cents and deterministic ordering.

Four facts, never blended
-------------------------
1. **The current verified checkpoint.** Read once and reported as an anchor
   fact: revision, closing date, closing cents, source ref, reviewer, and
   whether it is a verified checkpoint at all. A verified closing balance is
   an anchor, not evidence of a reviewed date range. Only an accepted review
   with explicit source coverage can establish covered dates.
2. **The stored review facts.** Each period's stored status, reviewer, lock
   timestamp, retained prior review and every accepted review revision are read
   and reported as they are stored. They are never rewritten, unlocked or
   reinterpreted here.
3. **The effective lineage status.** Derived through the accepted
   ``effective_status_for_period`` walk, so this model and the owner page agree
   on what "stale" means and why, and report the same plain-language reason.
4. **Date coverage.** Computed only from saved reviewed ranges matching
   ``evidence_lineage`` — never from transaction dates,
   opening balances, numeric totals, movement counts or a nonempty label.

What may count as currently verified coverage
---------------------------------------------
* a coverage entry saved in the immutable latest accepted review of a period
  whose effective status is ``current``, whose range is well-formed and lies
  wholly inside that period's reviewed bounds, and whose named source is still
  preserved for this account — class ``verified_forward`` when the period's
  lineage resolves forward from (or bridged back to) the current verified
  checkpoint;
* the same for a period whose lineage is a historical reconstruction — class
  ``reconstructed``, always labelled separately and never counted as forward
  coverage;
* such an entry of a **formally locked** period whose lineage is intact: a lock
  is read-only, not a loss of review, so its coverage counts while the lock
  label is retained;

What never counts as currently verified coverage
------------------------------------------------
A period whose effective status is stale, ``needs_recheck``, locked with stale
lineage, or an unrecognized stored status; a period with no accepted review; a
review whose saved lineage is missing, empty or not a list; a malformed lineage
entry (no usable range, an unknown source kind, no stable source id); a range
that reaches outside the reviewed period; a named source that is no longer
preserved for this account; and every date no reviewed lineage names. Those
dates are reported as ``stale_review``, ``unknown_lineage`` or an unreviewed gap
kind, each with its reason — never silently as current.

Reads only
----------
No period, review, snapshot, lineage, evidence, import, movement, impact,
opening revision or journal row is created, edited, deleted or re-ordered; no
preview, confirmation, recheck, import or posting service is called. The
requested range bounds only the gaps and day counts: ``reviewed_periods`` lists
every stored period of this account so M7 can see the whole reviewed picture
while judging coverage over the range the caller asked about.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta

from . import ledger_cutover
from .models import (
    RECONCILIATION_LOCKED,
    RECONCILIATION_STATUS_CHOICES,
    FinancialAccount,
    StatementImport,
    StatementReconciliation,
    StatementReconciliationEvidence,
)
from .statement_reconciliation_confirmation import COVERAGE_KIND_IMPORT, _canonical_digest
from .statement_reconciliation_evidence import EVIDENCE_KIND
from .statement_reconciliation_status import (
    EFFECTIVE_CURRENT,
    EFFECTIVE_LOCKED,
    EFFECTIVE_NEEDS_RECHECK,
    EFFECTIVE_STALE,
    LINEAGE_HISTORICAL,
    current_root_checkpoint,
    effective_status_for_period,
)

COVERAGE_MODEL_VERSION = "m6-005-coverage-read-model-1"

#: How the account's opening lineage stands today.
CHECKPOINT_VERIFIED = "verified"
CHECKPOINT_ABSENT = "absent"
CHECKPOINT_UNVERIFIED = "not_a_verified_checkpoint"

#: The three classes of currently verified coverage. ``reconstructed`` is a
#: restatement of the statement the verified checkpoint closes; it is never
#: forward coverage, and the two are never summed into one claim.
COVERAGE_FORWARD = "verified_forward"
COVERAGE_RECONSTRUCTED = "reconstructed"
COVERAGE_CHECKPOINT = "checkpoint_anchor"
COVERAGE_CLASSES = (COVERAGE_FORWARD, COVERAGE_RECONSTRUCTED, COVERAGE_CHECKPOINT)

#: Non-verified classes a saved review still names.
CLASS_STALE_REVIEW = "stale_review"
CLASS_UNKNOWN_LINEAGE = "unknown_lineage"

#: Sweep precedence for a day that several saved ranges name at once: verified
#: coverage wins, then a stale review, then unresolvable lineage.
_CLASS_PRIORITY = {
    COVERAGE_FORWARD: 0, COVERAGE_RECONSTRUCTED: 1, COVERAGE_CHECKPOINT: 2,
    CLASS_STALE_REVIEW: 3, CLASS_UNKNOWN_LINEAGE: 4,
}
_GAP_OF_CLASS = {CLASS_STALE_REVIEW: "stale_review_coverage",
                 CLASS_UNKNOWN_LINEAGE: "unknown_lineage"}

#: Gap kinds, each naming where the uncovered days sit and why.
GAP_STALE_REVIEW = "stale_review_coverage"
GAP_UNKNOWN_LINEAGE = "unknown_lineage"
GAP_BEFORE_CHECKPOINT = "before_verified_checkpoint"
GAP_AFTER_CHECKPOINT = "after_checkpoint"
GAP_BEFORE_FIRST_COVERAGE = "before_first_reviewed_coverage"
GAP_BETWEEN_COVERAGE = "between_reviewed_coverage"
GAP_AFTER_COVERAGE = "after_reviewed_coverage"
GAP_NO_COVERAGE = "no_reviewed_coverage"
GAP_KINDS = (GAP_STALE_REVIEW, GAP_UNKNOWN_LINEAGE, GAP_BEFORE_CHECKPOINT,
             GAP_AFTER_CHECKPOINT, GAP_BEFORE_FIRST_COVERAGE,
             GAP_BETWEEN_COVERAGE, GAP_AFTER_COVERAGE, GAP_NO_COVERAGE)

#: How much of a saved review's own reason a gap may repeat, so a gap reason
#: stays readable while still naming the accepted lineage refusal behind it.
_GAP_REASON_INPUT_LIMIT = 600

#: The source kinds the accepted confirmation records in ``evidence_lineage``.
COVERAGE_SOURCE_KINDS = (EVIDENCE_KIND, COVERAGE_KIND_IMPORT)

#: Identity keys each accepted lineage kind carries, per
#: ``statement_reconciliation_confirmation._resolve_coverage``.
_SOURCE_ID_KEY = {EVIDENCE_KIND: "evidence_id",
                  COVERAGE_KIND_IMPORT: "statement_import_request_id"}
_SOURCE_LABEL = {EVIDENCE_KIND: "protected statement evidence",
                 COVERAGE_KIND_IMPORT: "registered statement import"}
#: Copied verbatim when present: the source's own recorded identity.
_SOURCE_DETAIL_KEYS = ("original_filename", "file_sha256", "byte_length",
                       "row_count")

STATUS_LABELS = dict(RECONCILIATION_STATUS_CHOICES)


class StatementCoverageError(Exception):
    """Base for every statement-coverage read-model refusal."""


class StatementCoverageInputError(StatementCoverageError):
    """The request is malformed: the range is not a pair of dates in order, or
    the account id is not one account id. Nothing is guessed at."""


class StatementCoverageAccountMissing(StatementCoverageError):
    """No tracked account with that id: the coverage model reports a declared
    account's facts, never an invented account."""


def account_statement_coverage(account_id, *, range_start, range_end,
                               using: str = "default") -> dict:
    """Read one account's statement date coverage over one inclusive range.

    Returns a JSON-serializable dict:

    ``version``, ``account``, ``requested_range``, ``verified_checkpoint``,
    ``checkpoint_status``, ``checkpoint_reason``, ``reviewed_periods``,
    ``coverage_entries``, ``unknown_ranges``, ``verified_ranges``,
    ``verified_range_overlaps``, ``gaps``, ``day_summary``, ``claims``.

    Stable vocabulary, exported as module constants so a consumer never has to
    hard-code a string: ``checkpoint_status`` is ``verified``, ``absent`` or
    ``not_a_verified_checkpoint``; covered dates are ``verified_forward`` or
    ``reconstructed``; a gap kind is one of
    ``stale_review_coverage``, ``unknown_lineage``,
    ``before_verified_checkpoint``, ``after_checkpoint``,
    ``before_first_reviewed_coverage``, ``between_reviewed_coverage``,
    ``after_reviewed_coverage``, ``no_reviewed_coverage``; ``lineage_kind``,
    ``effective_status``, ``effective_label`` and ``stale_reason`` are exactly
    the accepted ``core.statement_reconciliation_status`` values.

    ``reviewed_periods`` reports every stored period of this account, oldest
    first, each with its stored status and label, its effective lineage status
    and reason (from the accepted effective-status walk), its latest accepted
    review identity, its saved coverage entries and its unknown ranges.
    ``gaps`` and ``day_summary`` are bounded by the caller's range; a gap is
    always inside it. ``claims`` states plainly whether the requested range is
    fully covered and where forward and reconstructed coverage actually reach,
    so no consumer can turn a late anchor into a full-history claim.

    Reads only: no stored fact changes, and no preview, confirmation, recheck,
    import, correction or posting path runs. Source row identities are checked;
    original file availability and bytes are not reverified by this read.
    """
    range_start = _require_date(range_start, "range_start")
    range_end = _require_date(range_end, "range_end")
    if range_end < range_start:
        raise StatementCoverageInputError(
            f"range_end {range_end.isoformat()} falls before range_start "
            f"{range_start.isoformat()}: a coverage range is inclusive and "
            "ordered.")
    if (isinstance(account_id, bool)
            or not isinstance(account_id, (int, str))):
        raise StatementCoverageInputError(
            f"invalid account id {account_id!r}: the coverage model reads one "
            "account named by its integer id.")
    try:
        account_pk = int(account_id)
    except (TypeError, ValueError) as exc:
        raise StatementCoverageInputError(
            f"invalid account id {account_id!r}: {exc}") from exc
    account = FinancialAccount.objects.using(using).filter(pk=account_pk).first()
    if account is None:
        raise StatementCoverageAccountMissing(
            f"no tracked account with id {account_pk}: statement coverage is a "
            "fact about a declared account, never about an assumed one.")

    # 1. The current verified checkpoint, read once, in the shape the accepted
    #    lineage walk compares.
    root_state = ledger_cutover.current_checkpoint_state(account, using=using)
    checkpoint = current_root_checkpoint(root_state)
    if checkpoint is None:
        if root_state is None:
            checkpoint_status = CHECKPOINT_ABSENT
            checkpoint_reason = (
                "This account has no opening checkpoint lineage at all: no "
                "verified statement anchor exists, so no date is verified "
                "through an anchor.")
        else:
            checkpoint_status = CHECKPOINT_UNVERIFIED
            checkpoint_reason = (
                f"The account's newest opening revision "
                f"{root_state.get('revision')} is not a verified checkpoint (it "
                "preserves no closing balance/date), so the anchor this "
                "account's reviews were taken against is no longer available.")
    else:
        checkpoint_status = CHECKPOINT_VERIFIED
        checkpoint_reason = ""
    anchor_date = (date.fromisoformat(checkpoint["closing_date"])
                   if checkpoint is not None else None)

    # 2. Every stored period of this account and its immutable latest review.
    periods = list(StatementReconciliation.objects.using(using)
                   .filter(account=account).order_by("period_start", "pk"))
    latest_reviews = {}
    for period in periods:
        latest_reviews[period.pk] = (
            period.reconciliation_reviews.order_by("-revision", "-id").first())

    # 3. Which named sources each saved lineage cites are still preserved for
    #    this account. Coverage never rests on a source that is absent, and a
    #    source preserved for another account is never this account's coverage.
    evidence_refs, import_refs = set(), set()
    for review in latest_reviews.values():
        for entry in _saved_lineage(review):
            kind = entry.get("kind") if isinstance(entry, dict) else None
            ref = _named_ref(entry, kind)
            parsed = _parse_uuid(ref)
            if parsed is None:
                continue
            if kind == EVIDENCE_KIND:
                evidence_refs.add(parsed)
            elif kind == COVERAGE_KIND_IMPORT:
                import_refs.add(parsed)
    known_evidence = _known_ids(
        StatementReconciliationEvidence.objects.using(using)
        .filter(account=account), "evidence_id", evidence_refs)
    known_imports = _known_ids(
        StatementImport.objects.using(using)
        .filter(profile__account=account), "request_id", import_refs)

    # 4. Per period: stored facts, effective lineage, saved coverage entries.
    period_facts: list = []
    entries: list = []
    unknown_ranges: list = []
    verified_intervals: list = []
    stale_intervals: list = []
    unknown_intervals: list = []
    for period in periods:
        review = latest_reviews[period.pk]
        effective = effective_status_for_period(
            period, root_state=root_state, latest_review=review, using=using)
        verification = _period_verification(period, effective)
        period_entries, period_unknown = _period_coverage(
            period, review, verification=verification,
            known_evidence=known_evidence, known_imports=known_imports)
        period_facts.append(_period_fact(
            period, review, effective, verification, period_entries,
            period_unknown, range_start, range_end))
        entries.extend(period_entries)
        unknown_ranges.extend(period_unknown)
        for entry in period_entries:
            if entry["range"] is None:
                continue
            interval = (date.fromisoformat(entry["range"]["start"]),
                        date.fromisoformat(entry["range"]["end"]),
                        entry["coverage_class"] or
                        (CLASS_STALE_REVIEW if entry["stale_review"]
                         else CLASS_UNKNOWN_LINEAGE),
                        f"review {entry['review_id']} revision "
                        f"{entry['review_revision']} of checkpoint "
                        f"{entry['reconciliation_id']}",
                        entry["reason"])
            if entry["verified"]:
                verified_intervals.append(
                    (interval[0], interval[1], entry["coverage_class"],
                     interval[3], ""))
            elif entry["stale_review"]:
                stale_intervals.append(interval)
            else:
                unknown_intervals.append(interval)
        # A period whose saved lineage cannot be read at all leaves its whole
        # reviewed range unknown: a stored checkpoint names those dates, so they
        # are reported as unknown lineage rather than as unreviewed history.
        for span in period_unknown:
            unknown_intervals.append((
                date.fromisoformat(span["start"]), date.fromisoformat(span["end"]),
                CLASS_UNKNOWN_LINEAGE, f"checkpoint {period.pk}", span["reason"]))

    # A closing balance establishes an anchor, not a documented date range.
    # Only an accepted review with evidence-backed coverage contributes days.
    anchor_counted = False

    overlaps = _verified_overlaps(verified_intervals)

    # 6. Tile the requested range into one class per day, then group.
    all_intervals = verified_intervals + stale_intervals + unknown_intervals
    segments = _coverage_segments(range_start, range_end, all_intervals,
                                  anchor_date)
    verified_ranges = [{"start": row["start"].isoformat(),
                        "end": row["end"].isoformat(), "days": row["days"],
                        "coverage_classes": list(row["key"])}
                       for row in _group(segments, lambda seg: seg["classes"])]
    gaps: list = []
    for row in _group(segments, lambda seg: seg["gap_kind"]):
        gap = {"start": row["start"].isoformat(), "end": row["end"].isoformat(),
               "days": row["days"], "kind": row["key"],
               "reason": _gap_reason(row["key"], row["start"], row["end"],
                                     anchor_date, all_intervals)}
        gaps.append(gap)

    return {
        "version": COVERAGE_MODEL_VERSION,
        "source_files_reverified": False,
        "account": {"id": account.pk, "name": account.name,
                    "type": account.account_type, "ownership": account.ownership,
                    "currency": account.currency},
        "requested_range": {"start": range_start.isoformat(),
                            "end": range_end.isoformat(),
                            "days": _days(range_start, range_end)},
        "verified_checkpoint": checkpoint,
        "checkpoint_status": checkpoint_status,
        "checkpoint_reason": checkpoint_reason,
        "reviewed_periods": period_facts,
        "coverage_entries": entries,
        "unknown_ranges": unknown_ranges,
        "verified_ranges": verified_ranges,
        "verified_range_overlaps": overlaps,
        "gaps": gaps,
        "day_summary": _day_summary(segments, gaps),
        "claims": _claims(segments, gaps, checkpoint, anchor_counted),
    }


# --- internals ---------------------------------------------------------------


def _require_date(value, label: str) -> date:
    if type(value) is not date:
        raise StatementCoverageInputError(f"{label} must be a date.")
    return value


def _days(start: date, end: date) -> int:
    return (end - start).days + 1


def _range_fact(start: date, end: date, *, reason: str = "") -> dict:
    return {"start": start.isoformat(), "end": end.isoformat(),
            "days": _days(start, end), "reason": reason}


def _parse_date(value):
    if type(value) is date:
        return value
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _parse_span(span: dict):
    """The saved lineage range as exact dates, or ``None`` when it cannot be
    read. An unparseable or reversed range is never guessed at: it is reported
    as malformed."""
    start = _parse_date(span.get("start"))
    end = _parse_date(span.get("end"))
    if start is None or end is None or end < start:
        return None
    return start, end


def _parse_uuid(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


def _named_ref(entry, kind):
    if not isinstance(entry, dict):
        return None
    key = _SOURCE_ID_KEY.get(kind)
    return entry.get(key) if key else None


def _known_ids(queryset, field: str, refs) -> set:
    """The ids of this account's own saved sources, as strings. A source
    preserved for another account is never in the set, so cross-account lineage
    cannot be read as this account's coverage."""
    if not refs:
        return set()
    return {str(value) for value in
            queryset.filter(**{f"{field}__in": refs}).values_list(field, flat=True)}


def _saved_lineage(review) -> list:
    """The saved ``evidence_lineage`` entries of one review, copied shallowly so
    the stored value is never mutated. ``[]`` when the review names none."""
    if review is None or not isinstance(review.evidence_lineage, list):
        return []
    return list(review.evidence_lineage)


def _period_verification(period, effective: dict) -> dict:
    """Whether this period's coverage counts today, and why not.

    The decision is made from the accepted effective-status derivation, so the
    owner page and this read model never disagree. A verified lineage counts; a
    historical lineage counts as reconstruction; a lock with intact lineage
    counts as read-only coverage while keeping its lock label; stale lineage,
    Needs Recheck, a locked period with stale lineage and an unrecognized stored
    status never count.
    """
    status = effective["effective_status"]
    reason = effective["stale_reason"]
    coverage_class = (COVERAGE_RECONSTRUCTED
                      if effective["lineage_kind"] == LINEAGE_HISTORICAL
                      else COVERAGE_FORWARD)
    if status == EFFECTIVE_CURRENT:
        return {"counts": True, "coverage_class": coverage_class,
                "stale_review": False, "blocked_reason": ""}
    if status == EFFECTIVE_LOCKED:
        if not reason:
            # A lock blocks corrections; it does not undo an accepted review, and
            # a locked range is read-only verified lineage (DEC-M6-ANCHOR-001).
            return {"counts": True, "coverage_class": coverage_class,
                    "stale_review": False, "blocked_reason": ""}
        return {"counts": False, "coverage_class": "", "stale_review": True,
                "blocked_reason": (
                    "This period is formally locked and its reviewed lineage no "
                    f"longer resolves against the current verified checkpoint: "
                    f"{reason} A lock stays a lock and is never an unlock or an "
                    "adjustment offer (M4-PERIOD-001 stays OPEN), so these dates "
                    "are reported as reviewed-but-stale, not as verified "
                    "coverage.")}
    if status == EFFECTIVE_NEEDS_RECHECK:
        return {"counts": False, "coverage_class": "", "stale_review": True,
                "blocked_reason": (
                    "A correction moved this period to Needs Recheck with its "
                    "prior review retained: the earlier review survives for "
                    "inspection but has not been re-accepted, so its dates are "
                    "not currently verified coverage until the recheck is done.")}
    if status == EFFECTIVE_STALE:
        return {"counts": False, "coverage_class": "", "stale_review": True,
                "blocked_reason": (
                    f"The accepted review lineage of this period no longer "
                    f"resolves against the current verified checkpoint: {reason}")}
    return {"counts": False, "coverage_class": "", "stale_review": False,
            "blocked_reason": (
                f"This checkpoint carries the stored status {period.status!r}, "
                "which is not a reviewed coverage state: it is reported as "
                "unknown, never reinterpreted as coverage.")}


def _period_coverage(period, review, *, verification: dict, known_evidence: set,
                     known_imports: set) -> tuple:
    """One period's saved coverage entries and its unknown ranges.

    A period with no accepted review, or whose latest review preserves no saved
    lineage, contributes one unknown range spanning its own reviewed period:
    those dates were reviewed at some point, but nothing saved names what
    covered them, so they are unknown rather than silently current or silently
    unreviewed.
    """
    entries: list = []
    unknown_ranges: list = []
    if review is None:
        unknown_ranges.append(_range_fact(
            period.period_start, period.period_end,
            reason=("This checkpoint carries no accepted review snapshot: "
                    "nothing saved names the sources that covered these dates, "
                    "so they are unknown coverage, never silently current.")))
        return entries, unknown_ranges
    snapshot = review.snapshot
    if (not isinstance(snapshot, dict)
            or _canonical_digest(snapshot) != review.preview_digest
            or not isinstance(snapshot.get("coverage_ranges"), list)):
        unknown_ranges.append(_range_fact(
            period.period_start, period.period_end,
            reason="The saved review snapshot or its coverage ranges cannot be verified against its digest."))
        return entries, unknown_ranges
    if not isinstance(review.evidence_lineage, list) or not review.evidence_lineage:
        unknown_ranges.append(_range_fact(
            period.period_start, period.period_end,
            reason=(f"Its latest accepted review revision {review.revision} "
                    "preserves no saved evidence lineage: coverage is read only "
                    "from saved lineage, so these dates are unknown, never "
                    "silently current.")))
        return entries, unknown_ranges
    for index, entry in enumerate(review.evidence_lineage):
        fact = _entry_fact(
            entry, index=index, period=period, review=review,
            verification=verification, known_evidence=known_evidence,
            known_imports=known_imports)
        entries.append(fact)
        if fact["range"] is None:
            unknown_ranges.append(_range_fact(
                period.period_start, period.period_end,
                reason="A saved coverage source has no usable date range; its membership in this period is unknown."))
    return entries, unknown_ranges


def _entry_fact(entry, *, index: int, period, review, verification: dict,
                known_evidence: set, known_imports: set) -> dict:
    """One saved ``evidence_lineage`` entry, evaluated against the reviewed
    bounds, the accepted source kinds and this account's own preserved sources.

    An entry counts as coverage only when every part of it is readable: a
    recognized kind, a usable range inside the reviewed period, and a stable
    source id that still belongs to this account. Anything else is reported
    with the exact problem, and its dates become unknown lineage.
    """
    fact = {
        "reconciliation_id": period.pk,
        "review_id": str(review.review_id),
        "review_revision": review.revision,
        "index": index,
        "coverage_kind": None,
        "range": None,
        "within_reviewed_period": False,
        "source": None,
        "verified": False,
        "stale_review": False,
        "coverage_class": "",
        "reason": "",
    }
    problems: list = []
    if not isinstance(entry, dict):
        problems.append("the saved lineage entry is not a record")
    kind = entry.get("kind") if isinstance(entry, dict) else None
    if not isinstance(kind, str) or not kind:
        kind = None
    fact["coverage_kind"] = kind
    key = _SOURCE_ID_KEY.get(kind)
    if key is None:
        problems.append(
            f"it names source kind {kind!r}, which is not one of the accepted "
            f"coverage kinds {COVERAGE_SOURCE_KINDS}: only protected statement "
            "evidence or a registered statement import can be coverage")
    span = entry.get("range") if isinstance(entry, dict) else None
    span_dates = _parse_span(span) if isinstance(span, dict) else None
    if span_dates is None:
        problems.append("it names no usable date range: coverage is never read "
                        "from dates the saved lineage does not state")
    else:
        start, end = span_dates
        fact["range"] = _range_fact(start, end)
        fact["within_reviewed_period"] = (period.period_start <= start
                                          and end <= period.period_end)
        if not fact["within_reviewed_period"]:
            problems.append(
                f"its range {start.isoformat()}..{end.isoformat()} reaches "
                f"outside the reviewed period "
                f"{period.period_start.isoformat()}.."
                f"{period.period_end.isoformat()}: a review cannot cover dates "
                "it never examined")
    if key is not None:
        ref = entry.get(key)
        parsed = _parse_uuid(ref)
        source = {key: str(parsed) if parsed is not None else ref}
        for detail in _SOURCE_DETAIL_KEYS:
            if detail in entry:
                source[detail] = entry[detail]
        fact["source"] = source
        if parsed is None:
            problems.append(f"it names no stable {_SOURCE_LABEL[kind]} id: "
                            "coverage must cite a source by its saved identity")
        elif str(parsed) not in (known_evidence if kind == EVIDENCE_KIND
                                 else known_imports):
            problems.append(
                f"the {_SOURCE_LABEL[kind]} it cites ({source[key]}) is not "
                f"preserved for account {period.account_id}: coverage is "
                "account-scoped and never rests on an absent source")
        if span_dates is not None and parsed is not None:
            snapshot_ranges = review.snapshot.get("coverage_ranges", [])
            if not any(
                isinstance(saved, dict)
                and saved.get("start") == span_dates[0].isoformat()
                and saved.get("end") == span_dates[1].isoformat()
                and saved.get("counts_as_coverage") is True
                and isinstance(saved.get("evidence"), dict)
                and saved["evidence"].get("kind") == kind
                and _parse_uuid(saved["evidence"].get("ref")) == parsed
                for saved in snapshot_ranges
            ):
                problems.append("the saved evidence lineage does not match an evidence-backed range in the reviewed snapshot")
    if problems:
        fact["reason"] = ("This saved lineage entry is not currently verified "
                          "coverage: " + "; ".join(problems) + ". Its dates are "
                          "reported as unknown lineage, never silently current.")
        return fact
    if not verification["counts"]:
        fact["stale_review"] = verification["stale_review"]
        fact["reason"] = verification["blocked_reason"]
        if not fact["stale_review"]:
            fact["reason"] += " Its dates are reported as unknown lineage."
        return fact
    fact["verified"] = True
    fact["coverage_class"] = verification["coverage_class"]
    return fact


def _review_fact(review) -> dict | None:
    """The immutable latest accepted review of one checkpoint, as inspectable
    identity. Earlier revisions stay in storage and are counted here, never
    folded into this read."""
    if review is None:
        return None
    snapshot = review.snapshot if isinstance(review.snapshot, dict) else {}
    statement = (snapshot.get("statement")
                 if isinstance(snapshot.get("statement"), dict) else {})
    return {
        "review_id": str(review.review_id),
        "revision": review.revision,
        "reviewer": review.reviewer,
        "reviewed_at": (review.reviewed_at.isoformat()
                        if review.reviewed_at is not None else None),
        "review_reason": review.review_reason,
        "preview_digest": review.preview_digest,
        "statement_balance_cents": statement.get("balance_cents"),
        "statement_evidence": statement.get("evidence"),
        "snapshot_records_checkpoint": isinstance(snapshot.get("checkpoint"), dict),
        "snapshot_records_historical": isinstance(snapshot.get("historical"), dict),
    }


def _period_fact(period, review, effective: dict, verification: dict,
                 entries: list, unknown_ranges: list, range_start: date,
                 range_end: date) -> dict:
    """One reviewed date range with its stored facts, its current effective
    lineage status and the reasons beside it."""
    verified_ranges = [entry["range"] for entry in entries
                       if entry["verified"] and entry["range"] is not None]
    unverified_ranges = [entry["range"] for entry in entries
                         if not entry["verified"] and entry["range"] is not None]
    return {
        "reconciliation_id": period.pk,
        "period_start": period.period_start.isoformat(),
        "period_end": period.period_end.isoformat(),
        "period_days": _days(period.period_start, period.period_end),
        "stored_status": period.status,
        "stored_status_label": STATUS_LABELS.get(period.status, period.status),
        "is_locked": period.status == RECONCILIATION_LOCKED,
        "locked_at": (period.locked_at.isoformat()
                      if period.locked_at is not None else None),
        "reviewed_by": period.reviewed_by,
        "reviewed_at": (period.reviewed_at.isoformat()
                        if period.reviewed_at is not None else None),
        "prior_review_retained": bool(period.prior_review),
        "effective_status": effective["effective_status"],
        "effective_label": effective["effective_label"],
        "stale_reason": effective["stale_reason"],
        "lineage_kind": effective["lineage_kind"],
        # Whether this period's accepted lineage still resolves today. It is not
        # a coverage claim: a period can re-resolve and still save no lineage,
        # and only saved lineage names covered dates.
        "lineage_counts_today": verification["counts"],
        "coverage_class": verification["coverage_class"],
        "latest_review": _review_fact(review),
        "accepted_review_count": period.reconciliation_reviews.count(),
        "verified_coverage_ranges": verified_ranges,
        "unverified_coverage_ranges": unverified_ranges,
        "unknown_ranges": unknown_ranges,
        "overlaps_requested_range": not (period.period_end < range_start
                                         or period.period_start > range_end),
    }


def _verified_overlaps(intervals: list) -> list:
    """Pairs of currently verified coverage ranges that name the same day.

    Two reviewed ranges overlapping each other is an anomaly M7 should surface:
    the accepted preview refuses overlapping coverage ranges and overlapping
    checkpoints, so it means stored records the preview never produced. An
    opening anchor alone is never added as date coverage.
    """
    ordered = sorted(intervals, key=lambda row: (row[0], row[1],
                                                 _CLASS_PRIORITY[row[2]], row[3]))
    overlaps: list = []
    for index, first in enumerate(ordered):
        for second in ordered[index + 1:]:
            start = max(first[0], second[0])
            end = min(first[1], second[1])
            if start > end:
                continue
            overlaps.append({
                "start": start.isoformat(), "end": end.isoformat(),
                "days": _days(start, end),
                "sources": [first[3], second[3]],
                "reason": ("Two currently verified coverage ranges name these "
                           "dates at once: an overlap is a review decision, "
                           "never a silent merge."),
            })
    return overlaps


def _coverage_segments(range_start: date, range_end: date, intervals: list,
                      anchor_date) -> list:
    """Tile the inclusive requested range into maximal same-class segments.

    Every saved range is clipped to the requested range before it can name a
    day, so a range that reaches outside it changes nothing outside it. The
    position rules still look at the whole saved coverage, because a caller who
    asks about dates past the last reviewed statement needs to be told that
    coverage exists earlier and simply stops. Cut points are exactly where a
    saved range starts or ends, so each segment's class is decided once and the
    day counts are exact.
    """
    clipped: list = []
    for start, end, klass, label, reason in intervals:
        start, end = max(start, range_start), min(end, range_end)
        if start > end:
            continue
        clipped.append((start, end, klass, label, reason))
    standing_verified = [row for row in intervals if row[2] in COVERAGE_CLASSES]
    cuts = {range_start}
    if anchor_date is not None and range_start <= anchor_date < range_end:
        cuts.add(anchor_date + timedelta(days=1))
    for start, end, _kind, _label, _reason in clipped:
        if start > range_start:
            cuts.add(start)
        if end < range_end:
            cuts.add(end + timedelta(days=1))
    points = sorted(cuts)
    segments: list = []
    for index, seg_start in enumerate(points):
        seg_end = (points[index + 1] - timedelta(days=1)
                   if index + 1 < len(points) else range_end)
        covering = [row for row in clipped if row[0] <= seg_start <= row[1]]
        if covering:
            klass = min(covering, key=lambda row: _CLASS_PRIORITY[row[2]])[2]
            classes = tuple(sorted({row[2] for row in covering
                                    if row[2] in COVERAGE_CLASSES},
                                   key=lambda value: _CLASS_PRIORITY[value]))
        else:
            klass = _uncovered_class(seg_start, seg_end, standing_verified,
                                     anchor_date)
            classes = ()
        segments.append({
            "start": seg_start, "end": seg_end, "class": klass,
            "classes": classes,
            "gap_kind": "" if klass in COVERAGE_CLASSES
            else (_GAP_OF_CLASS.get(klass) or klass),
        })
    return segments


def _uncovered_class(seg_start: date, seg_end: date, verified: list,
                     anchor_date) -> str:
    """Where a stretch of days with no saved coverage sits, as its gap kind.

    ``verified`` is the account's whole standing verified coverage, clipped or
    not: a gap is named by where it sits against that coverage. A verified anchor
    reserves only its own closing date, so days at or before it that no reviewed
    coverage names are before-checkpoint days: a late anchor never turns them
    into coverage (DEC-M6-ANCHOR-001).
    """
    if anchor_date is not None and seg_end <= anchor_date:
        return GAP_BEFORE_CHECKPOINT
    later = [row for row in verified if row[0] > seg_end]
    earlier = [row for row in verified if row[1] < seg_start]
    if later and earlier:
        return GAP_BETWEEN_COVERAGE
    if later:
        if anchor_date is not None and seg_start == anchor_date + timedelta(days=1):
            return GAP_AFTER_CHECKPOINT
        return GAP_BEFORE_FIRST_COVERAGE
    if earlier:
        return GAP_AFTER_COVERAGE
    return GAP_NO_COVERAGE


def _group(segments: list, key_fn) -> list:
    """Merge consecutive segments that share one key into one reported range.

    The segments tile the requested range in date order, so consecutive entries
    are adjacent days and only a differing key — a verified stretch between two
    gaps, or a different gap kind — breaks a run.
    """
    grouped: list = []
    for segment in segments:
        key = key_fn(segment)
        if not key:
            continue
        if grouped and grouped[-1]["key"] == key:
            last = grouped[-1]
            last["end"] = segment["end"]
            last["days"] = _days(last["start"], last["end"])
            continue
        grouped.append({"key": key, "start": segment["start"],
                        "end": segment["end"],
                        "days": _days(segment["start"], segment["end"])})
    return grouped


def _gap_reason(kind: str, gap_start: date, gap_end: date, anchor_date,
                intervals: list) -> str:
    """One plain-language reason per gap, naming what sits on each side.

    A stale or unknown gap repeats the reason the accepted lineage walk already
    gave for the review that names those dates, so the read model hands M7 the
    same reason the owner page shows rather than a vaguer one.
    """
    earlier = [row for row in intervals if row[1] < gap_start
               and row[2] in COVERAGE_CLASSES]
    later = [row for row in intervals if row[0] > gap_end
             and row[2] in COVERAGE_CLASSES]
    prev_end = max((row[1] for row in earlier), default=None)
    next_start = min((row[0] for row in later), default=None)
    matched = [row for row in intervals
               if row[0] <= gap_end and row[1] >= gap_start
               and _GAP_OF_CLASS.get(row[2]) == kind]
    reasons: list = []
    for row in matched:
        text = row[4] if isinstance(row[4], str) else ""
        if not text:
            text = f"saved lineage of {row[3]}"
        if len(text) > _GAP_REASON_INPUT_LIMIT:
            text = text[:_GAP_REASON_INPUT_LIMIT - 3] + "..."
        if text not in reasons:
            reasons.append(text)
        if len(reasons) == 2:
            break
    named_text = " | ".join(reasons)
    if kind == GAP_STALE_REVIEW:
        return ("A stored review names these dates but its accepted lineage is "
                "not verified against the current records"
                + (f": {named_text}" if named_text else "")
                + " They are reported as reviewed-but-stale, never as verified "
                  "coverage and never as unreviewed history.")
    if kind == GAP_UNKNOWN_LINEAGE:
        return ("A stored checkpoint or review covers these dates without "
                "readable saved evidence lineage"
                + (f": {named_text}" if named_text else "")
                + " Missing, malformed or absent saved lineage is reported as "
                  "unknown, never silently current.")
    if kind == GAP_BEFORE_CHECKPOINT:
        return (f"These dates fall on or before the current verified checkpoint's "
                f"closing date {anchor_date.isoformat()}, and no reviewed "
                "statement coverage names them. A verified anchor covers its own "
                "statement through its closing date inclusive and nothing "
                "before it (DEC-M6-ANCHOR-001): a late anchor is never coverage "
                "of the earlier history.")
    if kind == GAP_AFTER_CHECKPOINT:
        return (f"These dates start the day after the verified closing "
                f"{anchor_date.isoformat()} and precede the first currently "
                f"verified coverage at {next_start.isoformat()}: the checkpoint's "
                "own statement does not reach them, and no reviewed statement "
                "bridges them (DEC-M6-ANCHOR-001).")
    if kind == GAP_BEFORE_FIRST_COVERAGE:
        return (f"No currently verified statement coverage reaches these dates "
                f"before the first verified coverage at "
                f"{next_start.isoformat()}, and this account has no verified "
                "anchor reserving them either: they are unreviewed.")
    if kind == GAP_BETWEEN_COVERAGE:
        return (f"No reviewed statement coverage names these dates between the "
                f"verified coverage ending {prev_end.isoformat()} and the "
                f"verified coverage starting {next_start.isoformat()}: a gap "
                "inside the reviewed history is reported, never skipped.")
    if kind == GAP_AFTER_COVERAGE:
        return (f"Currently verified coverage stops at {prev_end.isoformat()} "
                f"and nothing reviewed reaches through {gap_end.isoformat()}: "
                "the register cannot claim these dates were reviewed.")
    return ("This account has no currently verified statement coverage anywhere "
            "in the requested range: dates never close themselves "
            "(DEC-M6-ANCHOR-001).")


def _day_summary(segments: list, gaps: list) -> dict:
    """Exact day counts behind every reported range, so a consumer never has to
    re-derive them or add them up wrong."""
    verified_days = {klass: 0 for klass in COVERAGE_CLASSES}
    stale_days = unknown_days = unreviewed_days = 0
    for segment in segments:
        count = _days(segment["start"], segment["end"])
        klass = segment["class"]
        if klass in verified_days:
            verified_days[klass] += count
        elif klass == CLASS_STALE_REVIEW:
            stale_days += count
        elif klass == CLASS_UNKNOWN_LINEAGE:
            unknown_days += count
        else:
            unreviewed_days += count
    requested = sum(_days(seg["start"], seg["end"]) for seg in segments)
    verified = sum(verified_days.values())
    return {
        "requested_days": requested,
        "verified_days": verified,
        "verified_forward_days": verified_days[COVERAGE_FORWARD],
        "reconstructed_days": verified_days[COVERAGE_RECONSTRUCTED],
        "checkpoint_anchor_days": verified_days[COVERAGE_CHECKPOINT],
        "stale_review_days": stale_days,
        "unknown_lineage_days": unknown_days,
        "unreviewed_days": unreviewed_days,
        "gap_days": requested - verified,
        "gap_count": len(gaps),
    }


def _claims(segments: list, gaps: list, checkpoint, anchor_counted: bool) -> dict:
    """What this read model does and does not claim, stated outright."""
    requested = sum(_days(seg["start"], seg["end"]) for seg in segments)
    verified = sum(_days(seg["start"], seg["end"]) for seg in segments
                   if seg["class"] in COVERAGE_CLASSES)

    def span(klass):
        rows = [seg for seg in segments if klass in seg["classes"]]
        if not rows:
            return None, None
        return (min(seg["start"] for seg in rows).isoformat(),
                max(seg["end"] for seg in rows).isoformat())

    forward_from, forward_through = span(COVERAGE_FORWARD)
    reconstructed_from, reconstructed_through = span(COVERAGE_RECONSTRUCTED)
    return {
        "requested_range_fully_covered": requested > 0 and verified == requested,
        "earliest_verified_forward_date": forward_from,
        "latest_verified_forward_date": forward_through,
        "earliest_reconstructed_date": reconstructed_from,
        "latest_reconstructed_date": reconstructed_through,
        "checkpoint_anchor_date": (checkpoint["closing_date"]
                                   if checkpoint is not None else None),
        "checkpoint_anchor_counted_in_range": anchor_counted,
        "gap_count": len(gaps),
        "coverage_note": (
            "Coverage is judged only over the requested range. A verified "
            "checkpoint is a balance anchor and does not itself establish "
            "covered dates. Reconstructed history is labelled separately from "
            "verified forward coverage; a fully covered range may contain both. "
            "Earliest and latest dates are bounds and may have gaps between them."),
    }
