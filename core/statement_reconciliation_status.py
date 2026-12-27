"""M6-005 effective-status slice: a read-only effective status for every
displayed reconciled period.

Controlling contracts: ``M6_005_TICKET.md`` checkpoint 3 (the guided owner
screens show review blockers and reasons, and hand M7 a read model that
reports status reasons independently), ``M0_CUTOVER_CONTRACT.md`` §§ Registers
and Coverage, DEC-M6-ANCHOR-001, M0_RETENTION.md, and DEC-CLOSE-001. The
formal lock/unlock policy stays OPEN (M4-PERIOD-001): nothing here locks,
unlocks, rechecks, amends or posts anything.

The problem this slice answers
------------------------------
``StatementReconciliation.status`` is a stored fact: what was recorded when
the period was reviewed (``reconciled``, ``needs_recheck`` or ``locked``).
A later root change (a reanchor, a superseded opening revision, a removed
checkpoint) or a replaced reviewed predecessor does **not** rewrite that
stored status — corrections move a period to Needs Recheck only when their
own impact span overlaps it, so a period whose upstream lineage broke can
stay stored as Reconciled. The owner page must then show a second, derived
fact: whether that period's accepted review lineage still resolves against
the account's *current* verified checkpoint.

Two facts, never blended
------------------------
* Stored status: the recorded status, its reviews, snapshots, retained prior
  review and locks. This module reads them and never changes them.
* Effective status: derived per period, per page view, from the current
  ``ledger_cutover.current_checkpoint_state`` root and the accepted review
  snapshots. A stored Reconciled period is reported ``current`` only when
  its whole chain re-resolves today; otherwise it is reported ``stale`` with
  one plain-language reason (root changed, root unavailable, immediate
  predecessor re-accepted, a stale ancestor deeper in the chain, no
  reviewable lineage, or the period no longer aligns with the root). A
  stored Needs Recheck keeps its actionable stored status, and a stored
  locked period stays locked while stale lineage is reported separately.
  A stale lock never becomes an unlock or adjustment offer (M4-PERIOD-001 OPEN).
* Historical reconstructions are derived against the same root but stay
  labelled as reconstructions: they restate the statement the verified
  checkpoint closes, they are never shown as verified forward coverage.

Reuse, not reimplementation
---------------------------
The same accepted lineage walk the preview uses —
``statement_reconciliation._prior_review_facts`` / ``_prior_review_step`` —
is run against the stored period's own bounds with the freshly built current
root checkpoint dict. A refusal there becomes this slice's stale reason
instead of an exception. The period's own latest review snapshot is compared
with the freshly resolved immediate predecessor using the same identity keys
(``reconciliation_id``, ``review_id``, ``review_revision``, bounds and
reviewed closing cents) the accepted replaced-lineage recheck in
``_recheck_facts`` compares, so a period reviewed against a predecessor that
has since gained a new accepted review is reported stale. Preview digests,
stored snapshots, the confirmation service, the ledger and prior reviews are
untouched: this module performs reads only.
"""

from __future__ import annotations

from copy import copy
from datetime import date, timedelta

from .models import (
    RECONCILIATION_LOCKED,
    RECONCILIATION_NEEDS_RECHECK,
    RECONCILIATION_RECONCILED,
)
from .statement_reconciliation import (
    StatementReconciliationPeriodError,
    _prior_review_facts,
)

#: Derived, display-only statuses. They never replace the stored status.
EFFECTIVE_CURRENT = "current"
EFFECTIVE_STALE = "stale"
EFFECTIVE_NEEDS_RECHECK = "needs_recheck"
EFFECTIVE_LOCKED = "locked"

EFFECTIVE_LABELS = {
    EFFECTIVE_CURRENT: "Reconciled — reviewed lineage re-verified today",
    EFFECTIVE_STALE: "Reconciled in storage — lineage stale, review needed",
    EFFECTIVE_NEEDS_RECHECK: "Needs Recheck — prior review retained",
    EFFECTIVE_LOCKED: "Formally locked — corrections blocked",
}

#: How the period sits against the current verified root. A historical
#: reconstruction is always labelled separately from a forward period.
LINEAGE_FORWARD = "forward"
LINEAGE_BRIDGED = "bridged"
LINEAGE_HISTORICAL = "historical"
LINEAGE_STORED = "stored"

#: The exact keys ``_prior_review_step`` compares a reviewed checkpoint
#: against the current root, and the keys ``_recheck_facts`` compares a
#: recorded prior-review link against the freshly resolved predecessor.
CHECKPOINT_KEYS = ("revision", "source_ref", "closing_date",
                   "closing_balance_cents")
LINK_KEYS = ("reconciliation_id", "review_id", "review_revision",
             "period_start", "period_end", "closing_balance_cents")


def _dollars(cents) -> str:
    """Exact two-decimal dollars for one signed integer-cent amount."""
    if isinstance(cents, bool) or not isinstance(cents, int):
        return "unknown"
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}{cents // 100}.{cents % 100:02d}"


def _checkpoint_phrase(facts: dict) -> str:
    return (f"revision {facts.get('revision')} closing "
            f"{facts.get('closing_date')} at ${_dollars(facts.get('closing_balance_cents'))} "
            f"(source {facts.get('source_ref') or 'unnamed'})")


def _link_phrase(link: dict) -> str:
    return (f"checkpoint {link.get('reconciliation_id')} "
            f"({link.get('period_start')}..{link.get('period_end')}) at its review "
            f"{link.get('review_id')} revision {link.get('review_revision')} "
            f"closing at ${_dollars(link.get('closing_balance_cents'))}")


def current_root_checkpoint(root_state) -> dict | None:
    """The current verified checkpoint in the exact shape the accepted lineage
    walk compares, built from ``ledger_cutover.current_checkpoint_state``.

    ``None`` when the account has no verified root at all (no opening
    lineage, or the newest opening revision preserves no checkpoint). Read
    only; the caller's ``root_state`` is never mutated.
    """
    if root_state is None:
        return None
    if (not root_state.get("is_checkpoint") or root_state.get("closing_date") is None
            or root_state.get("closing_balance_cents") is None):
        return None
    closing_date = root_state["closing_date"]
    return {
        "revision": root_state["revision"],
        "entry_id": root_state.get("entry_id"),
        "has_journal": root_state.get("has_journal"),
        "closing_date": (closing_date.isoformat()
                         if hasattr(closing_date, "isoformat")
                         else str(closing_date)),
        "closing_balance_cents": root_state["closing_balance_cents"],
        "source_ref": root_state.get("source_ref"),
        "reviewer": root_state.get("reviewer"),
    }


def effective_status_for_period(period, *, root_state, latest_review=None,
                                using: str = "default") -> dict:
    """Derive one displayed period's effective status. Reads only.

    ``period`` is a stored ``StatementReconciliation``; ``root_state`` is this
    account's ``ledger_cutover.current_checkpoint_state`` value already read
    for the page (so the page reads the root once). ``latest_review`` may be
    the period's highest-revision ``StatementReconciliationReview`` the caller
    already loaded; when omitted it is read from the period's own reviews.

    Returns ``{"effective_status", "effective_label", "stale_reason",
    "lineage_kind"}``. A locked period retains its lock and can also report
    stale lineage. The stored row is never written, moved, unlocked or
    rechecked by this derivation.
    """
    stored = period.status
    if stored == RECONCILIATION_LOCKED:
        # Keep the lock while also reporting whether the underlying review's
        # lineage still resolves. Changing the copy never writes the model.
        reviewed = copy(period)
        reviewed.status = RECONCILIATION_RECONCILED
        lineage = effective_status_for_period(
            reviewed, root_state=root_state, latest_review=latest_review,
            using=using)
        reason = lineage["stale_reason"] if lineage["effective_status"] == EFFECTIVE_STALE else ""
        return _result(EFFECTIVE_LOCKED, reason, lineage["lineage_kind"])
    if stored == RECONCILIATION_NEEDS_RECHECK:
        # The stored status already names its own stale reason (a correction
        # moved it with the prior review retained); it is never overwritten.
        return _result(EFFECTIVE_NEEDS_RECHECK, "", LINEAGE_STORED)
    if stored != RECONCILIATION_RECONCILED:
        # Unknown stored status: shown as stored, never reinterpreted.
        return _result(stored, "", LINEAGE_STORED)

    checkpoint = current_root_checkpoint(root_state)
    if checkpoint is None:
        if root_state is None:
            reason = (
                "This account has no opening checkpoint at all: the verified "
                "root this stored period was reviewed against is unavailable, "
                "so its lineage cannot be re-resolved today. Reanchor the "
                "opening before reviewing this period; the stored status stays "
                "unchanged until then.")
        else:
            reason = (
                f"The account's newest opening revision "
                f"{root_state.get('revision')} is not a verified checkpoint "
                f"(it preserves no closing balance/date), so the verified "
                f"root this stored period was reviewed against is no longer "
                f"available. The stored status stays unchanged; review the "
                f"opening before reviewing this period.")
        return _result(EFFECTIVE_STALE, reason, LINEAGE_STORED)

    review = (latest_review if latest_review is not None
              else period.reconciliation_reviews.order_by("-revision").first())
    if review is None:
        return _result(
            EFFECTIVE_STALE,
            "This period is stored as reconciled but carries no accepted "
            "review snapshot, so there is no reviewed lineage to re-verify "
            "against the current checkpoint. Preview and confirm (or recheck) "
            "the period to give it one.",
            LINEAGE_STORED)
    snapshot = review.snapshot if isinstance(review.snapshot, dict) else {}

    # 1. The root this review was taken against, against the root that
    #    stands today — the same four keys _prior_review_step compares.
    reviewed_root = snapshot.get("checkpoint")
    if not isinstance(reviewed_root, dict):
        return _result(
            EFFECTIVE_STALE,
            f"Its latest accepted review revision {review.revision} preserves "
            f"no checkpoint lineage in its snapshot, so the opening this "
            f"period was reviewed against cannot be identified today. "
            f"Review the period against the current checkpoint.",
            LINEAGE_STORED)
    if any(reviewed_root.get(key) != checkpoint[key] for key in CHECKPOINT_KEYS):
        if isinstance(snapshot.get("historical"), dict):
            return _historical_stale(snapshot, reviewed_root, checkpoint, period)
        return _result(
            EFFECTIVE_STALE,
            f"This review was taken against opening checkpoint "
            f"{_checkpoint_phrase(reviewed_root)}, but the account's current "
            f"verified checkpoint is {_checkpoint_phrase(checkpoint)}: the "
            f"root checkpoint changed underneath this stored period. The "
            f"stored status stays unchanged. Review the opening and its "
            f"dependent periods; a guided recheck may not yet be available.",
            LINEAGE_STORED)

    closing_date = checkpoint["closing_date"]  # ISO string, as the snapshots store it

    # 2. Historical reconstruction: it restates the statement the verified
    #    checkpoint closes, and stays labelled separately from forward work.
    if isinstance(snapshot.get("historical"), dict):
        statement = snapshot.get("statement")
        reviewed_closing = (statement.get("balance_cents")
                            if isinstance(statement, dict) else None)
        if (period.period_end.isoformat() != closing_date
                or reviewed_closing != checkpoint["closing_balance_cents"]):
            return _historical_stale(snapshot, reviewed_root, checkpoint, period)
        return _result(EFFECTIVE_CURRENT, "", LINEAGE_HISTORICAL)

    # 3. Forward periods: exact child of the root, or bridged by the
    #    accepted reviewed chain.
    expected_start = _next_day(closing_date)
    if period.period_start.isoformat() == expected_start:
        if snapshot.get("prior_review") is not None:
            return _result(
                EFFECTIVE_STALE,
                f"This period starts exactly the day after the current "
                f"verified closing {closing_date}, yet its review records a "
                f"prior-review bridge: the reviewed lineage does not match "
                f"the period's position against the current checkpoint. "
                f"Recheck the period.",
                LINEAGE_FORWARD)
        return _result(EFFECTIVE_CURRENT, "", LINEAGE_FORWARD)

    if period.period_start.isoformat() > expected_start:
        try:
            first = _prior_review_facts(using, period.account,
                                        period.period_start, checkpoint)
        except StatementReconciliationPeriodError as exc:
            # The accepted chain walk refuses: missing, ambiguous, locked-out
            # or stale predecessors — including a stale ancestor deeper in
            # the chain — are reported here as the owner-readable reason.
            return _result(
                EFFECTIVE_STALE,
                f"The reviewed chain from this period back to the verified "
                f"checkpoint no longer resolves: {exc}",
                LINEAGE_BRIDGED)
        recorded = snapshot.get("prior_review")
        if not isinstance(recorded, dict):
            return _result(
                EFFECTIVE_STALE,
                f"This period opens from the bridged checkpoint "
                f"{first['reconciliation_id']} ({first['period_start']}.."
                f"{first['period_end']}), yet its latest review revision "
                f"{review.revision} records no prior-review lineage: the "
                f"reviewed facts it was confirmed against cannot be matched "
                f"to that bridge. Recheck the period.",
                LINEAGE_BRIDGED)
        if any(recorded.get(key) != first[key] for key in LINK_KEYS):
            return _result(
                EFFECTIVE_STALE,
                f"This period was confirmed against its immediate predecessor "
                f"{_link_phrase(recorded)}, which now resolves as "
                f"{_link_phrase(first)}: the predecessor has since gained a "
                f"new accepted review, so this period's lineage is stale "
                f"until it is rechecked against the new predecessor. The "
                f"stored status stays unchanged.",
                LINEAGE_BRIDGED)
        return _result(EFFECTIVE_CURRENT, "", LINEAGE_BRIDGED)

    # 4. The period matches neither shape the current root supports.
    return _result(
        EFFECTIVE_STALE,
        f"This period ({period.period_start.isoformat()}.."
        f"{period.period_end.isoformat()}) matches neither shape the current "
        f"verified checkpoint supports: it does not start the day after the "
        f"verified closing {closing_date}, it is not a reconstruction ending "
        f"on it, and no reviewed bridge resolves its start. The stored status "
        f"stays unchanged; reanchor or re-review so the period aligns with a "
        f"verified checkpoint.",
        LINEAGE_STORED)


def _next_day(iso_date: str) -> str:
    """The day after an ISO date, as an ISO string."""
    return (date.fromisoformat(iso_date) + timedelta(days=1)).isoformat()


def _historical_stale(snapshot: dict, reviewed_root: dict, checkpoint: dict,
                      period) -> dict:
    """One reason string for a reconstruction that no longer restates the
    verified root, always labelled as reconstruction, never as forward work."""
    statement = snapshot.get("statement")
    reviewed_closing = (statement.get("balance_cents")
                        if isinstance(statement, dict) else None)
    return _result(
        EFFECTIVE_STALE,
        f"This reconstruction restates the statement that opening checkpoint "
        f"{_checkpoint_phrase(reviewed_root)} was verified from: it ends "
        f"{period.period_end.isoformat()} at ${_dollars(reviewed_closing)}. "
        f"The account's current verified checkpoint is "
        f"{_checkpoint_phrase(checkpoint)}, so this reconstruction no longer "
        f"restates the checkpoint that stands today. Historical "
        f"reconstruction stays separate from verified forward coverage; "
        f"re-review the earlier statement against the current checkpoint. "
        f"The stored status stays unchanged.",
        LINEAGE_HISTORICAL)


def _result(effective_status: str, stale_reason: str, lineage_kind: str) -> dict:
    return {
        "effective_status": effective_status,
        "effective_label": EFFECTIVE_LABELS.get(effective_status, effective_status),
        "stale_reason": stale_reason,
        "lineage_kind": lineage_kind,
    }
