"""Transactional week edits and audit foundation (M10-001).

Controlling documents: M10_001_TICKET.md, M10_ROADMAP.md (owner decisions:
atomic revision checks, duplicate-submission protection, attribution with
automatic fallback, separate audit reference per login), PERMISSIONS.md
(Submission and Change event logical schema; enforcement rules 1-2),
M2_TICKET.md D-1 to D-7, AGENTS.md rule 5.

Single reusable entry point `execute_week_change` for changing an existing
saved work week. It wraps the existing domain services in core.workweeks
(add_adjustment, confirm — with an optional adjustment —, skip, reopen,
start_correction); those stay directly callable and unchanged. Each accepted
command runs inside one atomic transaction:

1. the first database write is a conditional update claiming the exact
   expected revision (``select_for_update`` is ineffective on SQLite —
   M0_TECHNICAL_PLAN.md, core.db_conflicts); a mismatch is a distinct
   conflict, not a silent overwrite;
2. the week is reloaded and current domain restrictions — invoice holds and
   reviewed legacy coverage — are enforced through the domain services on the
   reloaded row;
3. one revision per accepted command, and an append-only WeekChangeReceipt
   with stable actor id and username, source, login reference and label,
   timestamp, action, reason, old/new state, hours, revisions and links to
   the created adjustments and events.

An exact replay of a previously accepted command (same submission id, same
canonical payload digest, same principal) returns its original outcome
without writing again, even after later changes. Changed reuse of a
submission id — different content or a different principal — is refused. A
rejected command rolls back everything: no partial edit, no revision bump,
no false success event, no receipt.

Boundary: M10-002 added the browser forms that route every ordinary week
mutation through ``execute_week_change``. M10-003 B added
``execute_invoice_week_change``, the distinct command an invoice correction uses
for the work week it bills (see the section at the end of this module). No
exports, no app routes, no ledger posting.
"""

import datetime
import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import IntegrityError, OperationalError, transaction

from .daily_entry import build_daily_plan, build_quick_edit_plan
from .db_conflicts import is_serialization_conflict
from .models import (
    WeekChangeReceipt,
    WorkAdjustment,
    WorkWeek,
    WorkWeekEvent,
)
from .workweeks import (
    WorkWeekServiceError,
    add_adjustment,
    confirm_week,
    reopen_week,
    skip_week,
    start_correction,
    start_invoice_work_correction,
)

OP_ADD_ADJUSTMENT = "add_adjustment"
OP_CONFIRM = "confirm"
OP_SKIP = "skip"
OP_REOPEN = "reopen"
OP_START_CORRECTION = "start_correction"
# M10-006 (M10_006_TICKET.md, DEC-WORK-MANUAL-009): manual day-by-day hours for
# the selected week, optionally confirming it in the same command.
OP_DAILY_ENTRY = "daily_entry"
# M10-007 (M10_007_TICKET.md, M10_ROADMAP §Edit week): the calendar's quick edit
# of a never-confirmed saved week. A distinct operation with a distinct
# eligibility check, enforced after the revision claim, that never confirms.
OP_QUICK_EDIT = "quick_edit"
OPERATIONS = (
    OP_ADD_ADJUSTMENT, OP_CONFIRM, OP_SKIP, OP_REOPEN, OP_START_CORRECTION,
    OP_DAILY_ENTRY, OP_QUICK_EDIT,
)

MAX_REASON_LENGTH = 2000
MAX_NOTE_LENGTH = 2000
MAX_CATEGORY_LENGTH = 200
MAX_LABEL_LENGTH = 120


class WeekChangeError(ValidationError):
    """Domain-level error for the M10-001 week-change command."""


class WeekAuthorizationError(WeekChangeError):
    """The actor is not an authenticated, active account. Authorization is
    enforced at the action boundary (PERMISSIONS.md enforcement rule 1);
    there is no privilege by username, device or flag."""


class WeekChangeConflict(WeekChangeError):
    """A distinct conflict: the expected revision no longer stands (a stale
    write) or the database refused this transaction because a competing
    committed change made its read snapshot stale. The saved week is
    unchanged; reload and re-apply."""


class WeekSubmissionReuse(WeekChangeError):
    """The submission id was already accepted with different content or by a
    different principal. PERMISSIONS.md: a retry with the same content
    returns the original result; different content with the same id is
    refused."""


@dataclass
class WeekChangeResult:
    """The outcome of one command. ``replayed`` marks an exact retry that
    returned the original recorded outcome without writing again. ``unchanged``
    marks an accepted quick edit that differed from the saved hours nowhere: it
    wrote no adjustment, no receipt and no revision, so it carries no receipt."""

    receipt: WeekChangeReceipt | None
    week: WorkWeek
    event: WorkWeekEvent | None
    adjustments: list[WorkAdjustment] = field(default_factory=list)
    replayed: bool = False
    unchanged: bool = False


# --- canonical payload validation and digest ---------------------------------
# The digest covers the week id, expected revision, operation and submitted
# fields, in one canonical shape, so a replay is recognisable and a changed
# payload under the same submission id is refused (PERMISSIONS.md Submission).

def _canonical_hours(value):
    """Signed hundredth-hour decimal, canonicalized to its stored 2-place
    form. Binary floats are rejected outright (AGENTS.md money guardrail:
    never binary floating point for persisted values)."""
    if isinstance(value, bool):
        raise ValidationError("Hours must be a decimal number.")
    if isinstance(value, float):
        raise ValidationError(
            "Hours must be given as an exact decimal (a string such as "
            "'-2.5'), not a binary float."
        )
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation:
        raise ValidationError("Hours must be a decimal number.")
    if not dec.is_finite() or dec.copy_abs() > Decimal("9999.99"):
        raise ValidationError("Hours must be finite and fit the adjustment field.")
    if -dec.as_tuple().exponent > 2:
        raise ValidationError("Hours are stored to hundredths; give at most "
                              "two decimal places.")
    return str(dec.quantize(Decimal("0.01")))


def _canonical_date(value, field_name):
    if isinstance(value, datetime.datetime):
        value = value.date()
    if isinstance(value, datetime.date):
        return value.isoformat()
    try:
        return datetime.date.fromisoformat(str(value)).isoformat()
    except ValueError:
        raise ValidationError(f"{field_name} must be a real calendar date.")


def _canonical_text(value, *, field_name, required, max_length):
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} must be text.")
    text = value.strip()
    if required and not text:
        raise ValidationError(f"{field_name} is required.")
    if len(text) > max_length:
        raise ValidationError(f"{field_name} is too long (max {max_length}).")
    return text


def _canonical_adjustment(payload):
    """One adjustment submission in canonical JSON-safe form."""
    if not isinstance(payload, dict):
        raise ValidationError("An adjustment must be given as fields.")
    unknown = set(payload) - {"service_date", "category", "hours", "note", "undated_rate"}
    if unknown:
        raise ValidationError(
            f"Unknown adjustment field(s): {', '.join(sorted(unknown))}."
        )
    choice = payload.get("undated_rate")
    if choice:
        if not isinstance(choice, str) or payload.get("service_date") not in (None, ""):
            raise ValidationError("Choose either a service day or an undated rate.")
    elif payload.get("service_date") in (None, ""):
        raise ValidationError("An adjustment needs service_date.")
    for name in ("category", "hours"):
        if payload.get(name) in (None, ""):
            raise ValidationError(f"An adjustment needs {name}.")
    return {
        "service_date": None if choice else _canonical_date(payload["service_date"], "service_date"),
        **({"undated_rate": choice} if choice else {}),
        "category": _canonical_text(
            payload["category"], field_name="category", required=True,
            max_length=MAX_CATEGORY_LENGTH),
        "hours": _canonical_hours(payload["hours"]),
        "note": _canonical_text(
            payload.get("note"), field_name="note", required=False,
            max_length=MAX_NOTE_LENGTH),
    }


def _canonical_day_rows(days):
    """Canonical, order-insensitive day rows shared by day entry and quick edit.

    Each service day appears once with its exact hours, the category that
    explains any difference and an optional note. Day hours are absolute values,
    never signed deltas: the signed difference against the hours already known
    for that day is worked out against the saved week, so the same submission
    cannot add the standard allocation and the entered total together.
    """
    if not isinstance(days, (list, tuple)) or not days:
        raise ValidationError("Day entry submits one entry per service day.")
    canonical_days = []
    seen: set[str] = set()
    for item in days:
        if not isinstance(item, dict):
            raise ValidationError("Each day entry must be given as fields.")
        item_unknown = set(item) - {"service_date", "hours", "category", "note"}
        if item_unknown:
            raise ValidationError(
                f"Unknown day-entry field(s): {', '.join(sorted(item_unknown))}."
            )
        day = _canonical_date(item.get("service_date"), "service_date")
        if day in seen:
            raise ValidationError("Each service day is entered once.")
        seen.add(day)
        hours = _canonical_hours(item.get("hours"))
        if Decimal(hours) < 0:
            raise ValidationError("A service day cannot have negative hours.")
        canonical_days.append({
            "service_date": day,
            "hours": hours,
            "category": _canonical_text(
                item.get("category"), field_name="category", required=False,
                max_length=MAX_CATEGORY_LENGTH),
            "note": _canonical_text(
                item.get("note"), field_name="note", required=False,
                max_length=MAX_NOTE_LENGTH),
        })
    # Order-insensitive identity: the same week entered in any order is the
    # same request, so a genuine retry replays instead of looking "changed".
    canonical_days.sort(key=lambda day: day["service_date"])
    return canonical_days


def _canonical_daily_entry(payload):
    """One manual day entry in canonical JSON-safe form (M10-006).

    ``confirm`` says whether this week is also confirmed by the same command.
    """
    unknown = set(payload) - {"days", "confirm"}
    if unknown:
        raise ValidationError(
            f"Unknown day-entry field(s): {', '.join(sorted(unknown))}."
        )
    canonical_days = _canonical_day_rows(payload.get("days"))
    # ``confirm`` must be a real boolean when it is supplied. bool("false") is
    # True, so a text flag would silently confirm a week the owner meant to
    # leave open. Absent means not confirmed.
    confirm = payload.get("confirm")
    if confirm is None:
        confirm = False
    if not isinstance(confirm, bool):
        raise ValidationError(
            "The confirm flag for a day entry must be true or false, not text "
            "such as 'false'.")
    return {"days": canonical_days, "confirm": confirm}


def _canonical_quick_edit(payload):
    """The calendar quick week edit in canonical form (M10-007): day rows only.

    "Save applies changes without confirming" (M10_007_TICKET.md): there is no
    confirm flag to quietly ignore. A payload carrying one is refused, so the
    shortcut can never confirm a week it is not allowed to confirm.
    """
    unknown = set(payload) - {"days"}
    if unknown:
        raise ValidationError(
            f"Unknown week-edit field(s): {', '.join(sorted(unknown))}."
        )
    return {"days": _canonical_day_rows(payload.get("days"))}


def _canonical_payload(operation, payload):
    """Validate the submitted fields and reduce them to the single canonical
    shape the digest is computed over."""
    payload = {} if payload is None else payload
    if not isinstance(payload, dict):
        raise ValidationError("The payload must be given as fields.")
    if operation in (OP_ADD_ADJUSTMENT,):
        return _canonical_adjustment(payload)
    if operation == OP_DAILY_ENTRY:
        return _canonical_daily_entry(payload)
    if operation == OP_QUICK_EDIT:
        return _canonical_quick_edit(payload)
    if operation == OP_CONFIRM:
        unknown = set(payload) - {"adjustment"}
        if unknown:
            raise ValidationError(
                f"Unknown confirm field(s): {', '.join(sorted(unknown))}."
            )
        adjustment = payload.get("adjustment")
        return {
            "adjustment": None if adjustment is None
            else _canonical_adjustment(adjustment),
        }
    if operation in (OP_SKIP, OP_REOPEN, OP_START_CORRECTION):
        unknown = set(payload) - {"reason"}
        if unknown:
            raise ValidationError(
                f"Unknown {operation} field(s): {', '.join(sorted(unknown))}."
            )
        # reopen and start_correction require a reason (DEC-WORK-STATE-001,
        # D-6); skip keeps the existing optional reason.
        required = operation in (OP_REOPEN, OP_START_CORRECTION)
        return {
            "reason": _canonical_text(
                payload.get("reason"), field_name="reason",
                required=required, max_length=MAX_REASON_LENGTH),
        }
    raise ValidationError(f"Unknown week-change operation: {operation}.")


def payload_digest(week_id, expected_revision, operation, canonical):
    """SHA-256 of the canonical request: week id, expected revision,
    operation and submitted fields (M10_001_TICKET)."""
    canonical_json = json.dumps(
        {
            "week": int(week_id),
            "expected_revision": int(expected_revision),
            "operation": operation,
            "payload": canonical,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


# --- request-shape validation -------------------------------------------------

def _coerce_week_id(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValidationError("A week change names the saved week's id.")
    try:
        week_id = int(value)
    except ValueError:
        raise ValidationError("A week change names the saved week's id.")
    if week_id <= 0:
        raise ValidationError("A week change names the saved week's id.")
    return week_id


def _coerce_revision(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValidationError(
            "A week change states which revision it expects, counting from 1."
        )
    return value


def _coerce_submission_id(value):
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        raise ValidationError(
            "Every week change carries a unique submission id (a random UUID)."
        )


_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _canonical_login_reference(value):
    """An optional independent random audit reference for one login. It must
    be a UUID so it can never be a session id, cookie or reusable secret
    (M10_ROADMAP: never store a reusable session secret in history)."""
    if value is None:
        return ""
    if isinstance(value, uuid.UUID):
        return str(value)
    text = str(value).strip()
    if not text:
        return ""
    if not _UUID_RE.match(text):
        raise ValidationError(
            "The login audit reference must be an independent random id "
            "(a UUID), never a session key or secret."
        )
    return str(uuid.UUID(text))


def _clean_browser_label(value):
    """An optional friendly browser name (owner-approved, context only)."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValidationError("The browser label must be text.")
    label = value.strip()
    if len(label) > MAX_LABEL_LENGTH:
        raise ValidationError(
            f"The browser label is too long (max {MAX_LABEL_LENGTH}).")
    if any(not ch.isprintable() for ch in label):
        raise ValidationError("The browser label must be readable text.")
    return label


def _require_actor(user):
    """Authorization at the action boundary (PERMISSIONS.md enforcement
    rule 1): only an authenticated, active account may change a week."""
    if not getattr(user, "is_authenticated", False) or not getattr(user, "pk", None):
        raise WeekAuthorizationError(
            "A week change requires an authenticated account."
        )
    if not getattr(user, "is_active", True):
        raise WeekAuthorizationError(
            "This account is deactivated and cannot change a week."
        )
    return user


# --- replay -------------------------------------------------------------------

def _replay(receipt, *, digest, user, submission_id):
    """Return the original recorded outcome of an already accepted command.
    Same submission id + same canonical digest + same principal id replays;
    anything else is changed reuse and is refused (PERMISSIONS.md Submission).
    Principal identity is the stable user id; a later username change never
    breaks a replay of what that same account submitted."""
    if receipt.actor_user_id != user.pk:
        raise WeekSubmissionReuse(
            f"Submission {submission_id} was already accepted by a different "
            "account. A submission id belongs to the principal that used it."
        )
    if receipt.payload_digest != digest:
        raise WeekSubmissionReuse(
            f"Submission {submission_id} was already accepted with different "
            "content. A retry must repeat the exact same request; a changed "
            "payload needs a new submission id."
        )
    week = WorkWeek.objects.get(pk=receipt.work_week_id)
    adjustments = list(WorkAdjustment.objects.filter(
        pk__in=receipt.adjustment_ids))
    events = list(WorkWeekEvent.objects.filter(pk__in=receipt.event_ids))
    return WeekChangeResult(
        receipt=receipt,
        week=week,
        event=events[0] if events else None,
        adjustments=adjustments,
        replayed=True,
    )


# --- the single entry point ----------------------------------------------------

def execute_week_change(
    *,
    week_id,
    expected_revision,
    user,
    submission_id,
    operation,
    payload=None,
    login_reference=None,
    browser_label=None,
    source="service",
):
    """Apply one week-change command to an existing saved week, or replay the
    original outcome of an already accepted identical command.

    Operations: ``add_adjustment``, ``confirm`` (with an optional
    ``{"adjustment": {...}}`` applied first), ``skip``, ``reopen``,
    ``start_correction``, ``daily_entry`` (``{"days": [...], "confirm":
    bool}`` — the M10-006 manual day entry for this week alone) and
    ``quick_edit`` (``{"days": [...]}`` — the M10-007 calendar week editor: the
    same day comparison, never a confirmation, eligibility rechecked on the
    claimed row, and no adjustment, receipt or revision when nothing differed).
    ``payload`` carries the validated submitted fields.
    ``login_reference`` (a UUID) and ``browser_label`` are optional audit
    context stored on the receipt. Returns a WeekChangeResult.

    Raises WeekAuthorizationError for an unauthenticated actor,
    WeekChangeConflict for a stale revision or a refused stale write
    transaction, WeekSubmissionReuse for changed reuse of a submission id,
    WorkWeekServiceError for a prohibited domain state, and ValidationError
    for a malformed command. Any raise rolls back everything.
    """
    if operation not in OPERATIONS:
        raise ValidationError(f"Unknown week-change operation: {operation}.")
    actor = _require_actor(user)
    week_id = _coerce_week_id(week_id)
    expected_revision = _coerce_revision(expected_revision)
    submission_id = _coerce_submission_id(submission_id)
    canonical = _canonical_payload(operation, payload)
    digest = payload_digest(week_id, expected_revision, operation, canonical)
    login_reference = _canonical_login_reference(login_reference)
    browser_label = _clean_browser_label(browser_label)
    source = (source or "service").strip()[:60] or "service"

    try:
        with transaction.atomic():
            # First database write: claim the exact revision with a
            # conditional update. select_for_update is ineffective on SQLite,
            # so the claim is the guard (M0_TECHNICAL_PLAN.md,
            # core.db_conflicts). One revision per accepted command.
            claimed = WorkWeek.objects.filter(
                pk=week_id, revision=expected_revision,
            ).update(revision=expected_revision + 1)
            # Recheck authorization at the action boundary after the claim
            # (PERMISSIONS.md enforcement rule 1): an account retired or
            # deactivated in the meantime cannot write through.
            _require_actor(actor)
            try:
                actor.refresh_from_db()
            except ObjectDoesNotExist:
                raise WeekAuthorizationError(
                    "This account no longer exists and cannot change a week."
                ) from None
            _require_actor(actor)

            # Claim before reading any rows, including receipts. With SQLite
            # WAL a prior read can prevent a concurrent retry from seeing
            # the winner when upgrading its snapshot to a write transaction.
            existing = WeekChangeReceipt.objects.filter(
                submission_id=submission_id).first()
            if existing is not None:
                result = _replay(existing, digest=digest, user=actor,
                                 submission_id=submission_id)
                if claimed:
                    # Defensive guard against an inconsistent restored revision.
                    raise WeekChangeConflict("Unexpected revision for an existing receipt.")
                return result
            if claimed != 1:
                current = WorkWeek.objects.filter(pk=week_id).first()
                if current is None:
                    raise ValidationError(
                        f"There is no saved work week with id {week_id} to "
                        "change."
                    )
                raise WeekChangeConflict(
                    f"This week has already advanced to revision "
                    f"{current.revision}; this command expected revision "
                    f"{expected_revision}. Reload the week and re-apply the "
                    "edit as a fresh submission."
                )

            # Reload the claimed week and enforce the current domain
            # restrictions (invoice holds, reviewed legacy coverage, state
            # rules) through the unchanged domain services on the fresh row.
            ww = WorkWeek.objects.get(pk=week_id)
            if ww.allocations.exists():
                raise WorkWeekServiceError(
                    "This week is held by an invoice. Open the invoice to make changes."
                )
            if ww.legacy_coverage.filter(is_reviewed=True).exists():
                raise WorkWeekServiceError(
                    "This week is covered by a reviewed legacy invoice."
                )

            old_status = ww.status
            old_hours = ww.effective_hours
            username = actor.get_username()

            adjustments = []
            event = None
            receipt_reason = canonical.get("reason", "")
            if operation in (OP_ADD_ADJUSTMENT, OP_CONFIRM):
                submitted = canonical if operation == OP_ADD_ADJUSTMENT else canonical["adjustment"]
                if submitted is not None:
                    day = submitted["service_date"]
                    adjustments.append(add_adjustment(
                        ww,
                        datetime.date.fromisoformat(day) if day else None,
                        submitted["category"],
                        Decimal(submitted["hours"]),
                        submitted["note"],
                        undated_rate=submitted.get("undated_rate"),
                    ))
                if operation == OP_CONFIRM:
                    event = confirm_week(ww, actor=username)
            elif operation == OP_SKIP:
                event = skip_week(ww, actor=username,
                                  reason=canonical["reason"])
            elif operation == OP_REOPEN:
                event = reopen_week(ww, actor=username,
                                    reason=canonical["reason"])
            elif operation == OP_START_CORRECTION:
                # start_correction enforces the invoice-hold restriction on
                # the reloaded row (an allocated week must use its invoice's
                # correction path, D-6).
                event = start_correction(ww, actor=username,
                                         reason=canonical["reason"])
            elif operation == OP_DAILY_ENTRY:
                # M10-006 (DEC-WORK-MANUAL-009): manual day entry for this week
                # alone. The plan compares each entered day with the hours
                # already known for that day, so the standard allocation is
                # replaced rather than added to: a 32-hour weekday total plus 4
                # Saturday hours is 36 for this week, never 76. Each dated
                # difference is an ordinary signed adjustment through the
                # unchanged domain service, and confirmation is the unchanged
                # confirm_week. One command, one revision, one receipt; a
                # refused plan writes nothing.
                plan = build_daily_plan(ww, canonical["days"])
                for change in plan.changes:
                    adjustments.append(add_adjustment(
                        ww, change.date, change.category, change.delta,
                        change.note))
                if canonical["confirm"]:
                    event = confirm_week(ww, actor=username)
                receipt_reason = plan.reason_summary
            else:  # OP_QUICK_EDIT
                # M10-007 (M10_007_TICKET.md, M10_ROADMAP §Edit week): the
                # calendar's shortcut for a saved week that has never been
                # confirmed. Eligibility is rechecked here, on the row this
                # command just claimed, so a week confirmed, skipped, held,
                # reviewed-legacy-covered or reduced to a weekly total in the
                # meantime is refused instead of edited through the shortcut.
                # Each dated difference is an ordinary signed adjustment through
                # the unchanged domain service; this command never confirms.
                plan = build_quick_edit_plan(ww, canonical["days"])
                if not plan.changes:
                    # An unchanged save records nothing: no adjustment, no
                    # receipt and no revision. The claim is put back exactly as
                    # it was found, inside this same transaction.
                    restored = WorkWeek.objects.filter(
                        pk=week_id,
                        revision=expected_revision + 1).update(
                            revision=expected_revision)
                    if restored != 1:
                        raise WeekChangeConflict(
                            "This week changed under this command; reload the "
                            "week and try again.")
                    ww.refresh_from_db()
                    return WeekChangeResult(
                        receipt=None, week=ww, event=None, adjustments=[],
                        replayed=False, unchanged=True)
                for change in plan.changes:
                    adjustments.append(add_adjustment(
                        ww, change.date, change.category, change.delta,
                        change.note))
                receipt_reason = plan.reason_summary

            ww.refresh_from_db()
            receipt = WeekChangeReceipt.objects.create(
                submission_id=submission_id,
                work_week=ww,
                actor_user_id=actor.pk,
                actor_username=username,
                source=source,
                login_reference=login_reference,
                browser_label=browser_label,
                operation=operation,
                reason=receipt_reason,
                old_status=old_status,
                new_status=ww.status,
                old_effective_hours=old_hours,
                new_effective_hours=ww.effective_hours,
                old_revision=expected_revision,
                new_revision=ww.revision,
                payload_digest=digest,
                adjustment_ids=[adj.pk for adj in adjustments],
                event_ids=[event.pk] if event is not None else [],
            )
            return WeekChangeResult(
                receipt=receipt, week=ww, event=event,
                adjustments=adjustments, replayed=False,
            )
    except OperationalError as exc:
        # A competing committed write made this transaction's read snapshot
        # stale: the database refused it. That is the stale-write case and it
        # gets the distinct conflict (nothing else is relabelled —
        # core.db_conflicts classifies narrowly).
        if is_serialization_conflict(exc):
            raise WeekChangeConflict(
                f"This week changed under this command (expected revision "
                f"{expected_revision}); the database refused the stale "
                "write. Reload the week and re-apply as a fresh submission."
            ) from exc
        raise
    except IntegrityError as exc:
        # The unique submission id refused a second concurrent copy of the
        # same command. Re-read in a fresh transaction: the same principal
        # and payload replay the accepted outcome; anything else stays the
        # integrity failure it is.
        existing = WeekChangeReceipt.objects.filter(
            submission_id=submission_id).first()
        if existing is not None:
            return _replay(
                existing, digest=digest, user=actor,
                submission_id=submission_id,
            )
        raise


# --- invoice-originated week changes (M10-003 B) -------------------------------
# An invoice correction changes the hours of the week it bills. That change
# carries the same revision claim and append-only receipt an ordinary week edit
# has, while the invoice's own authorization seam stays in front of it: the
# pending revision, its signature check, the active allocation and the
# payment/unpaid guard are enforced by core.invoice_revisions and
# core.workweeks.start_invoice_work_correction, re-checked on the reloaded row.
# This is a distinct command: an invoice-held week is never routed through the
# ordinary edit path, and no invoice guard is relaxed to make the week edit fit.
# A description-only revision never reaches this command at all, because a
# change that did not change hours invents no hours and bumps no revision.

OP_INVOICE_CORRECTION = "invoice_correction"
INVOICE_WORK_CATEGORY = "invoice-work-correction"
SOURCE_INVOICE_REVISION = "invoice-revision"
SOURCE_FUNDED_CORRECTION = "funded-correction"
INVOICE_COMMAND_SOURCES = (SOURCE_INVOICE_REVISION, SOURCE_FUNDED_CORRECTION)
MAX_STAGED_BY_LENGTH = 150

# Fixed namespace for the derived submission id of an invoice-driven week
# change. One (invoice revision, week) always names the same submission, so a
# duplicate application attempt meets its own recorded outcome instead of
# writing the same hour change a second time.
INVOICE_COMMAND_NAMESPACE = uuid.uuid5(
    uuid.NAMESPACE_URL, "books.workweek.invoice-command.v1"
)


def invoice_submission_id(invoice_revision_id, week_id):
    """The stable submission id of one invoice correction's change to one week."""
    try:
        revision_pk = int(invoice_revision_id)
        week_pk = int(week_id)
    except (TypeError, ValueError):
        raise ValidationError(
            "An invoice week change names its staged correction and its week.")
    if revision_pk <= 0 or week_pk <= 0:
        raise ValidationError(
            "An invoice week change names its staged correction and its week.")
    return uuid.uuid5(
        INVOICE_COMMAND_NAMESPACE,
        f"invoice-revision:{revision_pk}:week:{week_pk}",
    )


def _replay_invoice_receipt(receipt, *, digest, staged_by, actor, submission_id):
    """The recorded outcome of an invoice-driven command already accepted.

    Same submission id, same canonical content, same staged actor and same
    applying account (or the same absence of one) replay; anything else is
    changed reuse and is refused."""
    if receipt.payload_digest != digest:
        raise WeekSubmissionReuse(
            f"Submission {submission_id} was already accepted with different "
            "content. This invoice correction cannot be re-applied with "
            "changed hours, reason or actor."
        )
    if receipt.actor_user_id != (actor.pk if actor is not None else None):
        raise WeekSubmissionReuse(
            f"Submission {submission_id} was already accepted through a "
            "different account. An invoice correction belongs to the account "
            "that applied it."
        )
    if receipt.staged_by != staged_by:
        raise WeekSubmissionReuse(
            f"Submission {submission_id} was already accepted for the actor "
            f"'{receipt.staged_by}'. A correction staged by someone else is a "
            "different correction."
        )
    week = WorkWeek.objects.get(pk=receipt.work_week_id)
    adjustments = list(WorkAdjustment.objects.filter(pk__in=receipt.adjustment_ids))
    events = list(WorkWeekEvent.objects.filter(pk__in=receipt.event_ids))
    return WeekChangeResult(
        receipt=receipt,
        week=week,
        event=events[-1] if events else None,
        adjustments=adjustments,
        replayed=True,
    )


def execute_invoice_week_change(
    *,
    week_id,
    expected_revision,
    invoice_revision,
    hours_delta,
    reason,
    staged_by,
    service_date=None,
    undated_rate=None,
    user=None,
    login_reference=None,
    browser_label=None,
    source=SOURCE_INVOICE_REVISION,
    require_unpaid=True,
):
    """Apply one invoice correction's real hour change to the week it bills.

    Runs inside the caller's invoice-revision transaction. The first database
    write is the conditional claim of the week's exact revision, so a week that
    moved under this command is a distinct conflict and the whole correction
    rolls back: no half-applied invoice, no partial week edit, no revision bump,
    no receipt. One accepted command advances the week revision exactly once
    however many domain steps it runs (correction start, signed adjustment,
    reconfirmation), and its single receipt links all of them.

    ``invoice_revision`` is the pending InvoiceRevision that authorized the
    change; its guards are re-enforced on the reloaded row. ``staged_by`` is the
    actor text recorded when that correction was staged, kept separate from
    ``user``: the signed-in account applying it, when the seam has one. An
    account is rechecked at the action boundary; a retired or deactivated one
    cannot write through. ``source`` names the seam (an ordinary revision or the
    reviewed funded-correction seam).

    ``service_date`` is the actual service day the signed hour change applies
    to. A supplied date is validated and must fall inside the week's stored
    span; its ISO day is bound into the command digest so a date cannot be
    swapped onto an already-recorded correction. ``None`` records the change
    without a day (DEC-WORK-CORRECTION-006): the fabricated Monday is gone, and
    the digest keeps its existing undated shape so an older undated receipt
    still replays.

    ``undated_rate`` is the price the owner chose for a change with no day, in
    the form ``74`` (one rate version's regular price). It is recorded on the
    week's signed adjustment so the week's own record explains the invoice
    amount. It is deliberately not part of the command digest: an undated
    receipt recorded before DEC-WORK-CORRECTION-006 must still replay
    byte-for-byte. A weekend key is refused there — a weekend price needs a
    Saturday or Sunday service date (DEC-WORK-RATE-007).

    Raises WeekAuthorizationError, WeekChangeConflict, WeekSubmissionReuse,
    WorkWeekServiceError (a prohibited invoice/week state) and ValidationError.
    Every raise rolls the command back.
    """
    from .models import InvoiceRevision

    if not isinstance(invoice_revision, InvoiceRevision) or invoice_revision.pk is None:
        raise ValidationError(
            "An invoice week change needs the correction that staged it.")
    if invoice_revision.invoice_id is None:
        raise ValidationError("An invoice week change names the invoice it bills.")
    if source not in INVOICE_COMMAND_SOURCES:
        raise ValidationError(
            "An invoice week change names its seam: "
            f"{', '.join(INVOICE_COMMAND_SOURCES)}.")

    week_id = _coerce_week_id(week_id)
    expected_revision = _coerce_revision(expected_revision)
    actor = _require_actor(user) if user is not None else None
    staged_by = _canonical_text(
        staged_by, field_name="staged actor", required=True,
        max_length=MAX_STAGED_BY_LENGTH)
    reason = _canonical_text(
        reason, field_name="reason", required=True, max_length=MAX_REASON_LENGTH)
    delta = _canonical_hours(hours_delta)
    if Decimal(delta) == 0:
        raise ValidationError(
            "An invoice week change carries a real hour change. A description-"
            "only correction changes no hours and is not a week change.")
    login_reference = _canonical_login_reference(login_reference)
    browser_label = _clean_browser_label(browser_label)
    if service_date is not None:
        service_date_iso = _canonical_date(service_date, "service_date")
        service_date_value = datetime.date.fromisoformat(service_date_iso)
    else:
        service_date_iso = None
        service_date_value = None
    submission_id = invoice_submission_id(invoice_revision.pk, week_id)
    # A supplied day is bound into the canonical request so a correction's date
    # is part of its identity. An undated command keeps the existing canonical
    # shape unchanged, so a receipt recorded before DEC-WORK-CORRECTION-006
    # still replays byte-for-byte.
    canonical = {
        "invoice": int(invoice_revision.invoice_id),
        "invoice_revision": int(invoice_revision.pk),
        "hours_delta": delta,
        "reason": reason,
        "staged_by": staged_by,
        "require_unpaid": bool(require_unpaid),
    }
    if service_date_iso is not None:
        canonical["service_date"] = service_date_iso
    digest = payload_digest(
        week_id, expected_revision, OP_INVOICE_CORRECTION, canonical)

    try:
        with transaction.atomic():
            # First write: claim the exact revision (see core.db_conflicts —
            # select_for_update is ineffective on SQLite). A week that moved
            # under this command is refused before anything else is touched.
            claimed = WorkWeek.objects.filter(
                pk=week_id, revision=expected_revision,
            ).update(revision=expected_revision + 1)
            if actor is not None:
                _require_actor(actor)
                try:
                    actor.refresh_from_db()
                except ObjectDoesNotExist:
                    raise WeekAuthorizationError(
                        "This account no longer exists and cannot apply an "
                        "invoice correction to a week."
                    ) from None
                _require_actor(actor)

            existing = WeekChangeReceipt.objects.filter(
                submission_id=submission_id).first()
            if existing is not None:
                result = _replay_invoice_receipt(
                    existing, digest=digest, staged_by=staged_by, actor=actor,
                    submission_id=submission_id)
                if claimed:
                    raise WeekChangeConflict(
                        "Unexpected revision for an already recorded invoice "
                        "correction.")
                return result
            if claimed != 1:
                current = WorkWeek.objects.filter(pk=week_id).first()
                if current is None:
                    raise ValidationError(
                        f"There is no saved work week with id {week_id} for "
                        "this invoice to change."
                    )
                raise WeekChangeConflict(
                    f"This week has already advanced to revision "
                    f"{current.revision}; this invoice correction expected "
                    f"revision {expected_revision}. Cancel this correction and "
                    "review the current week before trying again."
                )

            # Reload the claimed week and re-enforce the invoice seam on the
            # fresh row: pending revision, allowed() (payment/unpaid guard) and
            # an active allocation of this invoice.
            ww = WorkWeek.objects.get(pk=week_id)
            old_status = ww.status
            old_hours = ww.effective_hours
            start_event = start_invoice_work_correction(
                ww, invoice_revision, require_unpaid=require_unpaid)
            adjustment = add_adjustment(
                ww, service_date_value, INVOICE_WORK_CATEGORY,
                Decimal(delta), reason,
                invoice_correction_reason=reason,
                undated_rate=undated_rate, allow_allocated=True)
            confirm_event = confirm_week(ww, actor=staged_by)

            ww.refresh_from_db()
            receipt = WeekChangeReceipt.objects.create(
                submission_id=submission_id,
                work_week=ww,
                actor_user_id=actor.pk if actor is not None else None,
                actor_username=(actor.get_username() if actor is not None
                                else staged_by)[:MAX_STAGED_BY_LENGTH],
                staged_by=staged_by,
                source=source,
                login_reference=login_reference,
                browser_label=browser_label,
                operation=OP_INVOICE_CORRECTION,
                reason=reason,
                old_status=old_status,
                new_status=ww.status,
                old_effective_hours=old_hours,
                new_effective_hours=ww.effective_hours,
                old_revision=expected_revision,
                new_revision=ww.revision,
                payload_digest=digest,
                adjustment_ids=[adjustment.pk],
                event_ids=[start_event.pk, confirm_event.pk],
            )
            return WeekChangeResult(
                receipt=receipt, week=ww, event=confirm_event,
                adjustments=[adjustment], replayed=False,
            )
    except OperationalError as exc:
        if is_serialization_conflict(exc):
            raise WeekChangeConflict(
                f"This week changed under this invoice correction (expected "
                f"revision {expected_revision}); the database refused the "
                "stale write. Cancel this correction and review the week again."
            ) from exc
        raise
    except IntegrityError as exc:
        existing = WeekChangeReceipt.objects.filter(
            submission_id=submission_id).first()
        if existing is not None:
            return _replay_invoice_receipt(
                existing, digest=digest, staged_by=staged_by, actor=actor,
                submission_id=submission_id)
        raise
