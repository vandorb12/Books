"""M4-004 corrections and period impact.

Three documented correction paths, all posting only through core.posting:
reverse_and_replace (a whole posted entry was wrong), reverse_to_no_post (added
by the M4-005 zero-balance cutover fix: the reviewed replacement carries no
journal movement at all, so the posted entry is reversed and the reviewed
decision is recorded as an explicit no-post revision), and linked_adjustment (a
later economic event adjusts without reversing real bank history). Commands are
atomic and idempotent, never edit a posted record, record a PeriodImpact, and
move an affected reconciled period to Needs Recheck while a formally locked
period blocks the command (M4-PERIOD-001 stays OPEN).

Write boundary (review finding D4): every fact a command decides on — which
revision is the target, whether that target already has a correction link, which
reconciled periods it touches, and which revision it will allocate — is read
inside the transaction the command writes in. Deciding outside that transaction
let two reviewed commands both see an unlinked target, let one commit its
reversal and replacement, and then let the other allocate a *different* next
revision and post a second reversal and replacement of the same target: the
chain branched, the same target was reversed twice, and the money was
double-counted. The (event_key, revision) uniqueness does not help there, because
the two commands claimed different revisions, and the reversal/replacement links
are plain foreign keys. SQLite cannot serialize the decision with
``select_for_update()`` (M0_TECHNICAL_PLAN.md); the durable guards are the
re-validation inside the write transaction, SQLite's refusal of a write whose
read snapshot is stale (SQLITE_BUSY / SQLITE_BUSY_SNAPSHOT), and the
(event_key, revision) posting identity. Only those two conditions are reported
as a reviewed conflict; any other integrity or operational failure is raised
unchanged rather than called a race. A genuine serialization failure is retried
against the committed chain a bounded number of times, and each retry
re-validates, so it reproduces the idempotent repeat or refuses instead of
posting a second reversal of the same target.
"""
from dataclasses import dataclass

from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Max

from . import posting
from .db_conflicts import is_revision_identity_collision, is_serialization_conflict
from .models import JOURNAL_ENTRY_CORRECTION, JOURNAL_ENTRY_OPENING, JOURNAL_ENTRY_REVERSAL
from .models import JOURNAL_DIRECTION_DEBIT, JOURNAL_DIRECTION_CREDIT
from .models import JournalEntry, LedgerAccount, PeriodImpact, PostingRecord
from .models import POSTING_STATUS_NO_POST, POSTING_STATUS_POSTED
from .models import RECONCILIATION_LOCKED, RECONCILIATION_NEEDS_RECHECK, RECONCILIATION_RECONCILED
from .models import StatementReconciliation


class LedgerCorrectionError(ValidationError):
    """A correction command is invalid for the current posting chain."""


class LedgerCorrectionNotFound(LedgerCorrectionError):
    """No posted revision exists for the requested event/revision."""


class LedgerCorrectionBlocked(LedgerCorrectionError):
    """The correction is refused: a locked period, or a target that already has
    a linked correction. Nothing is posted."""


class LedgerCorrectionConflict(LedgerCorrectionError):
    """The same correction identity was reused with changed facts.
    This requires a new revision, not a replay of the old result. It is also
    what this command reports when the database refused its write because a
    competing committed change made its read snapshot stale, or a competing
    command kept claiming the posting revision it needed: nothing was posted."""


@dataclass(frozen=True)
class CorrectionResult:
    """Outcome of one correction command."""

    strategy: str
    event_key: str
    revision: int
    created: bool
    reversal_entry_id: int | None
    replacement_entry_id: int | None
    posting_record_id: int


# A stale write is retried against the committed chain a bounded number of
# times. Each retry re-reads the chain inside a new transaction, so it either
# reproduces the idempotent repeat or refuses; the bound exists so a persistently
# contended event reports a reviewed conflict instead of looping forever.
MAX_WRITE_ATTEMPTS = 3


def _target_revision(event_key, revision, using):
    record = (
        PostingRecord.objects.using(using)
        .filter(event_key=event_key, revision=revision)
        .first()
    )
    if record is None:
        raise LedgerCorrectionNotFound(
            f"No posting record for event {event_key} revision {revision}."
        )
    if record.entry_id is None:
        raise LedgerCorrectionError(
            f"Event {event_key} revision {revision} is an explicit no-post "
            f"decision; there is no journal to correct."
        )
    return record


def _already_linked(target_entry_id, using):
    reversed_entry = (
        JournalEntry.objects.using(using)
        .filter(reverses_id=target_entry_id)
        .order_by("id")
        .first()
    )
    replaced_entry = (
        JournalEntry.objects.using(using)
        .filter(replaces_id=target_entry_id, entry_type=JOURNAL_ENTRY_CORRECTION)
        .order_by("id")
        .first()
    )
    return reversed_entry, replaced_entry


def _next_revision(event_key, using):
    current = (
        PostingRecord.objects.using(using)
        .filter(event_key=event_key)
        .aggregate(max_revision=Max("revision"))["max_revision"]
    )
    return (current or 0) + 1


def _mirror_lines(target_entry):
    mirrored = []
    for line in target_entry.lines.all():
        opposite = (
            JOURNAL_DIRECTION_CREDIT
            if line.direction == JOURNAL_DIRECTION_DEBIT
            else JOURNAL_DIRECTION_DEBIT
        )
        mirrored.append(
            {
                "account_id": line.account_id,
                "direction": opposite,
                "amount_cents": line.amount_cents,
                "currency": line.currency,
                "memo": "reversal",
            }
        )
    return mirrored


def _check_idempotent_replay(replacement_entry, requested_lines, currency, economic_date, entry_type, using):
    """If a replacement entry exists, verify the requested lines match the
    posted facts. Raise LedgerCorrectionConflict if they differ (currency,
    economic_date, or line content)."""
    record = PostingRecord.objects.using(using).filter(entry=replacement_entry).first()
    if record is None:
        raise LedgerCorrectionNotFound(
            f"No posting record for event {replacement_entry}."
        )
    validated_lines = posting._validate_lines(requested_lines, currency, using)
    requested_snapshot = posting._canonical_snapshot(currency, economic_date, entry_type, validated_lines)
    existing_snapshot = record.fact_snapshot
    if requested_snapshot != existing_snapshot:
        raise LedgerCorrectionConflict(
            f"Event {record.event_key} revision {record.revision} already has a "
            f"linked correction with different facts. Use a new revision for a "
            f"different correction."
        )
    return True


def _require_reversal_date(
    event_key, target_revision, reversal_entry, economic_date, reversal_economic_date
):
    """Compare the linked reversal's posted date with the date this command asks for.

    ``reversal_economic_date`` decides where the linked reversal stands, so it is one
    of the reviewed facts of a correction, not a cosmetic detail: a replay that asks
    for a different reversal date is a *different* command and must be refused rather
    than quietly answered with the reversal that already stands. With no explicit date
    the command asks for the reviewed correction date, which is what the default
    posting wrote.
    """
    requested = economic_date if reversal_economic_date is None else reversal_economic_date
    if reversal_entry.economic_date != requested:
        raise LedgerCorrectionConflict(
            f"Event {event_key} revision {target_revision} already has a linked reversal "
            f"dated {reversal_entry.economic_date}; this command asks for {requested}. The "
            f"reversal date is part of the reviewed facts, so this repeat is a different "
            f"correction: nothing was posted and the existing chain is unchanged."
        )
    return True


def _affected_scope(target_entry, new_lines, economic_date, using, reversal_economic_date=None):
    account_ids = {line.account_id for line in target_entry.lines.all()}
    for raw in new_lines:
        account_ids.add(raw.get("account_id") if isinstance(raw, dict) else raw.account_id)
    codes = list(
        LedgerAccount.objects.using(using)
        .filter(pk__in=account_ids)
        .values_list("code", flat=True)
    )
    real_account_ids = list(
        LedgerAccount.objects.using(using)
        .filter(pk__in=account_ids, source_account__isnull=False)
        .values_list("source_account_id", flat=True)
    )
    dates = [target_entry.economic_date, economic_date]
    if reversal_economic_date is not None:
        dates.append(reversal_economic_date)
    return codes, real_account_ids, min(dates), max(dates)


def _overlapping_reconciliations(real_account_ids, date_from, date_to, using):
    if not real_account_ids:
        return []
    return list(
        StatementReconciliation.objects.using(using).filter(
            account_id__in=real_account_ids,
            period_start__lte=date_to,
            period_end__gte=date_from,
        )
    )


def _refuse_locked_periods(reconciliations):
    """A formally locked range is never mutated silently (M4-PERIOD-001 OPEN)."""
    for reconciliation in reconciliations:
        if reconciliation.status == RECONCILIATION_LOCKED:
            raise LedgerCorrectionBlocked(
                f"Reconciliation of {reconciliation.account.name} "
                f"{reconciliation.period_start}..{reconciliation.period_end} is "
                f"formally locked; the correction is blocked pending an explicit "
                f"reviewed resolution. No posting was made."
            )


def _record_impact(event_key, revision, strategy, actor, reason, codes, date_from, date_to, using):
    if PeriodImpact.objects.using(using).filter(event_key=event_key, revision=revision).exists():
        return
    PeriodImpact.objects.using(using).create(
        event_key=event_key,
        revision=revision,
        strategy=strategy,
        actor=actor,
        reason=reason,
        account_codes=codes,
        date_from=date_from,
        date_to=date_to,
    )


def _mark_recheck(reconciliations, using):
    for reconciliation in reconciliations:
        if reconciliation.status == RECONCILIATION_RECONCILED:
            reconciliation.prior_review = {
                "status": reconciliation.status,
                "reviewed_by": reconciliation.reviewed_by,
                "reviewed_at": reconciliation.reviewed_at.isoformat()
                if reconciliation.reviewed_at
                else None,
                "note": reconciliation.note,
            }
            reconciliation.status = RECONCILIATION_NEEDS_RECHECK
            reconciliation.save(using=using, update_fields=["prior_review", "status", "updated_at"])


def _serialized_write(build, *, event_key, using):
    """Run one correction command inside one serialized write boundary.

    ``build()`` performs every read the command's decision depends on (the target
    revision and its correction links, the affected accounts and periods, the next
    revision allocation) *and* every write, inside the same transaction. Nothing
    the command acts on is decided from a snapshot it does not also lock: SQLite
    answers SQLITE_BUSY / SQLITE_BUSY_SNAPSHOT when a competing commit made that
    snapshot stale, and the whole command — journal lines, posting records,
    PeriodImpact and the Needs Recheck mark — rolls back together.

    Only the two genuine concurrency conditions are handled: the stale-snapshot
    refusal and the (event_key, revision) posting identity claimed by a competing
    command. Each is retried against the committed chain up to MAX_WRITE_ATTEMPTS,
    where the re-validation inside the new transaction reproduces the idempotent
    repeat or refuses with a reviewed domain error; after the bound the command
    reports LedgerCorrectionConflict and nothing is posted. Any other integrity
    or operational failure (an immutability trigger, a foreign key, a different
    unique constraint, an unexpected database error) is raised unchanged so a real
    defect is never relabelled as a race.
    """
    attempt = 1
    while True:
        try:
            with transaction.atomic(using=using):
                return build()
        except IntegrityError as exc:
            if not is_revision_identity_collision(exc):
                raise
            if attempt >= MAX_WRITE_ATTEMPTS:
                raise LedgerCorrectionConflict(
                    f"Correction of {event_key} could not claim a posting revision: "
                    f"competing reviewed commands kept claiming the same revision. "
                    f"Nothing was posted; re-read the current chain and preview again."
                ) from exc
        except OperationalError as exc:
            if not is_serialization_conflict(exc):
                raise
            if attempt >= MAX_WRITE_ATTEMPTS:
                raise LedgerCorrectionConflict(
                    f"A competing change committed against {event_key} while this "
                    f"correction was running, and the database refused this stale "
                    f"write. Nothing was posted; re-read the current chain and "
                    f"preview against the chain that now stands."
                ) from exc
        attempt += 1


def reverse_and_replace(
    event_key,
    *,
    target_revision,
    replacement_lines,
    actor,
    reason,
    economic_date,
    reversal_economic_date=None,
    currency=None,
    source_refs=None,
    domain_action=None,
    using="default",
):
    """Correction path 1: reverse a whole wrong posted entry and post a reviewed
    replacement against the same evidence.

    The original entry and its lines are preserved. A linked reversal (entry_type
    reversal, reverses the target) mirrors the target lines, and a linked
    replacement (entry_type correction, replaces the target) carries the reviewed
    corrected lines. A repeat of the same command returns the existing result and
    posts no second reversal. A target that already has a linked correction is
    refused so chains cannot branch. Replay with changed facts raises
    LedgerCorrectionConflict.

    A linked reversal never predates the entry it reverses. By default both the
    reversal and the replacement carry ``economic_date`` (the reviewed correction
    date), which is the accepted generic behavior. ``reversal_economic_date`` is
    an explicit caller-reviewed date for the reversal only, used when the reviewed
    replacement stands at a *different* date than the superseded entry — for
    example a cutover reanchor that replaces a later opening checkpoint with an
    earlier one, where the old opening must be reversed at its own economic date
    and the new opening at the newly verified anchor. A reversal date earlier
    than the target's own economic date is refused.

    D4: the target, its correction links, the overlapping periods and the
    allocated revisions are all read inside this command's own write transaction.
    A target that was reversed by another command (with or without a replacement)
    is never reversed a second time: the command either returns the replacement
    that already stands, when the requested facts match it, or refuses. A
    competing commit that made this command's read snapshot stale is retried
    against the committed chain and then follows one of those two paths.
    """

    def _attempt():
        target = _target_revision(event_key, target_revision, using)
        target_entry = target.entry
        active_currency = currency or target_entry.currency
        reversal_entry, replacement_entry = _already_linked(target_entry.pk, using)
        if reversal_entry is not None:
            # This revision was already reversed. The command is a repeat only
            # when the linked replacement it would have posted already stands,
            # with the requested facts; anything else must not reverse the same
            # entry a second time or branch the chain around it.
            replacement = (
                JournalEntry.objects.using(using)
                .filter(replaces_id=target_entry.pk, entry_type=JOURNAL_ENTRY_CORRECTION)
                .order_by("id")
                .first()
            )
            if replacement is None:
                raise LedgerCorrectionBlocked(
                    f"Event {event_key} revision {target_revision} is already "
                    f"reversed without a journal replacement; correct the current "
                    f"revision instead of reversing the same entry twice."
                )
            _require_reversal_date(
                event_key, target_revision, reversal_entry, economic_date,
                reversal_economic_date,
            )
            _check_idempotent_replay(
                replacement, replacement_lines, active_currency, economic_date,
                JOURNAL_ENTRY_CORRECTION, using,
            )
            record = PostingRecord.objects.using(using).filter(entry=replacement).first()
            return CorrectionResult(
                strategy="reverse_and_replace",
                event_key=event_key,
                revision=record.revision if record else target_revision,
                created=False,
                reversal_entry_id=reversal_entry.pk,
                replacement_entry_id=replacement.pk,
                posting_record_id=record.pk if record else target.pk,
            )
        if replacement_entry is not None:
            raise LedgerCorrectionBlocked(
                f"Event {event_key} revision {target_revision} already has a linked "
                f"correction; correct the current revision instead of branching the chain."
            )

        mirrored = _mirror_lines(target_entry)
        reversal_date = economic_date if reversal_economic_date is None else reversal_economic_date
        if reversal_date < target_entry.economic_date:
            raise LedgerCorrectionError(
                f"A linked reversal cannot predate the entry it reverses: "
                f"{reversal_date} is earlier than {target_entry.economic_date}."
            )
        codes, real_account_ids, date_from, date_to = _affected_scope(
            target_entry, replacement_lines, economic_date, using,
            reversal_economic_date=reversal_date,
        )
        reconciliations = _overlapping_reconciliations(real_account_ids, date_from, date_to, using)
        _refuse_locked_periods(reconciliations)

        base_revision = _next_revision(event_key, using)
        reversal_result = posting.post_event(
            event_key=event_key,
            revision=base_revision,
            currency=active_currency,
            economic_date=reversal_date,
            actor=actor,
            reason=reason,
            lines=mirrored,
            source_refs=source_refs,
            entry_type=JOURNAL_ENTRY_REVERSAL,
            reverses_id=target_entry.pk,
            using=using,
        )
        replacement_result = posting.post_event(
            event_key=event_key,
            revision=base_revision + 1,
            currency=active_currency,
            economic_date=economic_date,
            actor=actor,
            reason=reason,
            lines=replacement_lines,
            source_refs=source_refs,
            entry_type=JOURNAL_ENTRY_CORRECTION,
            replaces_id=target_entry.pk,
            domain_action=domain_action,
            using=using,
        )
        _record_impact(
            event_key, replacement_result.revision, "reverse_and_replace",
            actor, reason, codes, date_from, date_to, using,
        )
        _mark_recheck(reconciliations, using)

        return CorrectionResult(
            strategy="reverse_and_replace",
            event_key=event_key,
            revision=replacement_result.revision,
            created=True,
            reversal_entry_id=reversal_result.entry_id,
            replacement_entry_id=replacement_result.entry_id,
            posting_record_id=replacement_result.posting_record_id,
        )

    return _serialized_write(_attempt, event_key=event_key, using=using)


def reverse_to_no_post(
    event_key,
    *,
    target_revision,
    actor,
    reason,
    economic_date,
    reversal_economic_date=None,
    currency=None,
    source_refs=None,
    decision_entry_type=JOURNAL_ENTRY_OPENING,
    using="default",
):
    """Correction path 3: reverse a whole posted entry and record the reviewed
    replacement as an explicit no-post decision.

    Used when the reviewed replacement carries no journal movement at all — for
    example a re-verified opening checkpoint whose closing balance is zero. The
    reversal mirrors the target's lines exactly; no zero-amount journal lines are
    invented, because the posting boundary only accepts meaningful movement. The
    decision is a PostingRecord at the next revision of the same event, carrying
    the reviewed evidence, so the stable event identity and the auditable chain
    are preserved instead of the checkpoint silently disappearing. A repeat of
    the same command returns the existing decision and posts nothing new.

    As in path 1, the reversal never predates the entry it reverses: by default
    it carries ``economic_date`` (the reviewed decision date), and
    ``reversal_economic_date`` is an explicit caller-reviewed date for the
    reversal only, so a checkpoint verified at an earlier date can supersede a
    posted opening dated later without back-dating that opening's reversal.

    D4: the target, its links, the overlapping periods and the allocated
    revisions are read inside this command's own write transaction, so a target
    another command has already reversed is refused (or returned as the decision
    that already stands, when the reviewed no-movement decision matches) instead
    of being reversed a second time at a later revision.
    """

    def _attempt():
        target = _target_revision(event_key, target_revision, using)
        target_entry = target.entry
        active_currency = currency or target_entry.currency
        reversal_entry, replacement_entry = _already_linked(target_entry.pk, using)
        if replacement_entry is not None:
            raise LedgerCorrectionBlocked(
                f"Event {event_key} revision {target_revision} already has a linked "
                f"journal replacement; correct the current revision instead of "
                f"branching the chain."
            )
        decision_snapshot = posting._canonical_snapshot(
            active_currency, economic_date, decision_entry_type, []
        )
        if reversal_entry is not None:
            # This revision was already reversed. The command is a repeat only when
            # the reviewed no-movement decision already stands at a later revision
            # with the same posting facts, including where the linked reversal
            # stands; otherwise the entry must not be reversed a second time.
            _require_reversal_date(
                event_key, target_revision, reversal_entry, economic_date,
                reversal_economic_date,
            )
            existing = (
                PostingRecord.objects.using(using)
                .filter(
                    event_key=event_key, revision__gt=target_revision,
                    status=POSTING_STATUS_NO_POST,
                )
                .order_by("revision")
                .first()
            )
            if existing is None or existing.fact_snapshot != decision_snapshot:
                raise LedgerCorrectionBlocked(
                    f"Event {event_key} revision {target_revision} is already "
                    f"reversed; correct the current revision instead of reversing "
                    f"the same entry twice. No posting was made."
                )
            return CorrectionResult(
                strategy="reverse_to_no_post",
                event_key=event_key,
                revision=existing.revision,
                created=False,
                reversal_entry_id=reversal_entry.pk,
                replacement_entry_id=None,
                posting_record_id=existing.pk,
            )

        reversal_date = economic_date if reversal_economic_date is None else reversal_economic_date
        if reversal_date < target_entry.economic_date:
            raise LedgerCorrectionError(
                f"A linked reversal cannot predate the entry it reverses: "
                f"{reversal_date} is earlier than {target_entry.economic_date}."
            )
        codes, real_account_ids, date_from, date_to = _affected_scope(
            target_entry, [], economic_date, using, reversal_economic_date=reversal_date
        )
        reconciliations = _overlapping_reconciliations(real_account_ids, date_from, date_to, using)
        _refuse_locked_periods(reconciliations)

        base_revision = _next_revision(event_key, using)
        reversal_result = posting.post_event(
            event_key=event_key,
            revision=base_revision,
            currency=active_currency,
            economic_date=reversal_date,
            actor=actor,
            reason=reason,
            lines=_mirror_lines(target_entry),
            source_refs=source_refs,
            entry_type=JOURNAL_ENTRY_REVERSAL,
            reverses_id=target_entry.pk,
            using=using,
        )
        decision = posting.post_event(
            event_key=event_key,
            revision=base_revision + 1,
            currency=active_currency,
            economic_date=economic_date,
            actor=actor,
            reason=reason,
            lines=[],
            source_refs=source_refs,
            entry_type=decision_entry_type,
            confirmed=True,
            no_business_posting=True,
            using=using,
        )
        _record_impact(
            event_key, decision.revision, "reverse_to_no_post",
            actor, reason, codes, date_from, date_to, using,
        )
        _mark_recheck(reconciliations, using)

        return CorrectionResult(
            strategy="reverse_to_no_post",
            event_key=event_key,
            revision=decision.revision,
            created=True,
            reversal_entry_id=reversal_result.entry_id,
            replacement_entry_id=None,
            posting_record_id=decision.posting_record_id,
        )

    return _serialized_write(_attempt, event_key=event_key, using=using)


def linked_adjustment(
    event_key,
    *,
    target_revision,
    adjustment_lines,
    actor,
    reason,
    economic_date,
    currency=None,
    source_refs=None,
    domain_action=None,
    using="default",
):
    """Correction path 2: a later economic event adjusts a posted entry without
    reversing real bank history.

    One linked adjustment entry (entry_type correction, replaces the target as a
    correction link) is posted; the target is NOT reversed. Used for the paid-
    invoice amount reduction (Dr Service Revenue / Cr Client Credits). A repeat
    of the same command returns the existing adjustment and posts nothing new. A
    target that was already reversed-and-replaced is refused. Replay with changed
    facts raises LedgerCorrectionConflict.

    D4: the target, its links, the overlapping periods and the allocated revision
    are read inside this command's own write transaction. A target another
    command has already adjusted or reversed is returned as the adjustment that
    stands (identical facts) or refused (changed facts, or a target that was
    reversed), so two competing adjustments can never both post against the same
    real receipt history.
    """

    def _attempt():
        target = _target_revision(event_key, target_revision, using)
        target_entry = target.entry
        active_currency = currency or target_entry.currency
        reversal_entry, replacement_entry = _already_linked(target_entry.pk, using)
        if reversal_entry is not None:
            raise LedgerCorrectionBlocked(
                f"Event {event_key} revision {target_revision} was reversed and "
                f"replaced; post the adjustment against the current revision instead."
            )
        if replacement_entry is not None:
            # Idempotent repeat: verify the requested lines match what was posted.
            _check_idempotent_replay(
                replacement_entry, adjustment_lines, active_currency, economic_date,
                JOURNAL_ENTRY_CORRECTION, using,
            )
            record = PostingRecord.objects.using(using).filter(entry=replacement_entry).first()
            return CorrectionResult(
                strategy="linked_adjustment",
                event_key=event_key,
                revision=record.revision if record else target_revision,
                created=False,
                reversal_entry_id=None,
                replacement_entry_id=replacement_entry.pk,
                posting_record_id=record.pk if record else target.pk,
            )

        codes, real_account_ids, date_from, date_to = _affected_scope(
            target_entry, adjustment_lines, economic_date, using
        )
        reconciliations = _overlapping_reconciliations(real_account_ids, date_from, date_to, using)
        _refuse_locked_periods(reconciliations)

        revision = _next_revision(event_key, using)
        adjustment_result = posting.post_event(
            event_key=event_key,
            revision=revision,
            currency=active_currency,
            economic_date=economic_date,
            actor=actor,
            reason=reason,
            lines=adjustment_lines,
            source_refs=source_refs,
            entry_type=JOURNAL_ENTRY_CORRECTION,
            replaces_id=target_entry.pk,
            domain_action=domain_action,
            using=using,
        )
        _record_impact(
            event_key, adjustment_result.revision, "linked_adjustment",
            actor, reason, codes, date_from, date_to, using,
        )
        _mark_recheck(reconciliations, using)

        return CorrectionResult(
            strategy="linked_adjustment",
            event_key=event_key,
            revision=adjustment_result.revision,
            created=True,
            reversal_entry_id=None,
            replacement_entry_id=adjustment_result.entry_id,
            posting_record_id=adjustment_result.posting_record_id,
        )

    return _serialized_write(_attempt, event_key=event_key, using=using)
