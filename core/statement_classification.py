"""M6-004 (first bounded slice): classify one unmatched register movement as one new
reviewed expense, atomically, through the accepted M5 capture and review path.

Controlling contracts: ``M6_004_TICKET.md``, ``M5_M6_HANDOFF.md`` §§2-7,
``M0_ACCOUNTING_CONTRACT.md`` ("Two scopes, one source event", posting rows 21-22),
``M0_POSTING_RULES.md`` rules 2-4, ``M0_CUTOVER_CONTRACT.md`` (registers/checkpoints).

Two public entry points, no UI, no endpoints, no transfers:

``prepare_classification_preview(movement_id, *, classification, business_cents,
personal_cents, expense_ledger_id, capture_date, vendor, description,
business_purpose)``
    Read the movement and report exactly what this request would create: the reviewed
    split in integer cents, the funding account the movement itself names (never
    inferred), the journal lines the reused M5 review will post (built by the same
    pure builder that service confirms from), the account's current opening
    checkpoint and overlapping reconciliation rows, every existing-event candidate and
    every supported transfer pairing this movement could instead resolve to, and a
    digest binding all of it. Competing candidates are reported in full — the preview
    lists every compatible recorded event and every supported pairing with its own
    identity — and ``review_required`` names the ones the owner must weigh before a new
    expense event is confirmed alongside them, with ``candidates_digest`` fingerprinting
    that exact competing set. Every reason this movement cannot be classified this way
    at all — including the row's own shape, such as a card payment or a deposit that is
    not spending in its own account — is collected in ``blocked`` with its own reason,
    so the owner reads the competing possibilities instead of this slice guessing past
    them. Read-only in every sense: it creates no capture, no review, no posting,
    no claim and no chart row — a funding account whose ``FA-{pk}`` chart link does
    not exist yet is named in ``blocked``, because chart setup belongs to the
    reviewed commands, never to a preview.

``confirm_classification(movement_id, ..., request_id, actor, reason,
expected_digest, reviewed_candidates_ack=None)``
    Re-derive that exact state inside one transaction and refuse anything that moved
    or that a candidate now contradicts; then, as one unit of work, capture the
    purchase (``expenses.capture_expense`` under a register-derived token), review and
    post it (``expense_review.prepare_expense_review`` /
    ``confirm_expense_review``, reused unchanged), record the movement's one
    ``StatementMovementResolution`` claim under its own ``classified`` kind, and attach
    every accepted statement source row of the movement to the exact posting revision
    through ``posting.link_evidence``. Any failure unwinds all four writes: a movement
    is never left claimed against an unposted expense, and an expense is never posted
    for a movement that stayed unresolved.

    Weighing candidates is the owner's decision, not this slice's. A compatible
    recorded event or a supported transfer pairing no longer blocks the confirmation by
    itself: it requires ``reviewed_candidates_ack``, the acknowledgement token the
    preview issues for that exact competing set (``candidates_acknowledgement(preview)``
    or ``preview.as_dict()["candidates_acknowledgement"]``). The acknowledgement is
    re-derived from the state the confirmation re-reads and must match it, so a new or
    changed candidate makes an old acknowledgement stale and the confirmation refuses
    instead of quietly dismissing what appeared. What still refuses outright, whatever
    the acknowledgement, is a duplicate: this movement already claimed, this movement's
    own capture already claimed by a different movement, or the same request id used for
    something else.

The classification facts are always the owner's: this slice never infers a split, a
category, a business purpose, or a funding account, and it never builds journal lines of
its own. The one text it records in the owner's place is ``PERSONAL_PURPOSE_TEXT``
(``"Personal purchase"``): the accepted M5 capture layer requires a nonblank purpose on
every capture, including a wholly personal one, so a wholly personal classification
confirmed with no purpose supplied records that fixed accurate label instead of making
the owner invent a business purpose. It is named in the preview and in the notes, it is
stable so a replayed request matches the recorded capture, and an owner-supplied purpose
is never replaced by it. A business or mixed purchase still refuses without the owner's
own purpose. Where the accepted M5 review already refuses — a business-funded charge landing
on or before a verified checkpoint, a formally locked reconciliation range, an
unusable expense category — this slice refuses toward the reviewed historical or
locked-resolution path instead of constructing a bridge. A charge dated exactly on the
checkpoint's closing day is refused here because a new ordinary posting on that day would
move the verified closing balance; the reviewed closing-balance route in
``core.statement_historical_expense`` is the one that can post it, and only on the owner's
reviewed decision that the activity is already inside that verified closing position
(``DECISIONS.md`` DEC-M6-ANCHOR-001).

Still OPEN here (unchanged from the ticket and ``M6_ROADMAP``): mileage posting,
unknown client-payment purpose, unresolved historical attribution, categories the
accepted chart does not carry, M4-PERIOD-001 locked-period adjustment, institution
candidate windows and transfer pairing thresholds. A movement whose facts do not fit
the accepted capture/review shape stays in Needs Review with the blocking reason named
here; the schema gap is reported, never forced past.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass
from datetime import date

from django.conf import settings
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Q

from . import (
    db_conflicts,
    expense_review,
    expenses,
    ledger_cutover,
    ledger_mapping,
    posting,
    statement_transfers,
)
from .models import (
    ACCOUNT_TYPE_CREDIT_CARD,
    EXPENSE_CLASS_BUSINESS,
    EXPENSE_CLASS_MIXED,
    EXPENSE_CLASS_PERSONAL,
    MOVEMENT_RESOLUTION_CLASSIFIED,
    MOVEMENT_RESOLUTION_EXISTING,
    MOVEMENT_RESOLUTION_TRANSFER,
    OWNERSHIP_BUSINESS,
    RECONCILIATION_LOCKED,
    RESOLUTION_SIDE_OUT,
    RESOLUTION_SIDE_SINGLE,
    ExpenseCapture,
    ExpenseReview,
    EvidenceLink,
    LedgerAccount,
    StatementMovement,
    StatementMovementResolution,
    StatementMovementSource,
    StatementReconciliation,
)
from .statement_match_candidates import find_existing_candidates

DIGEST_LENGTH = 64
MAX_ACTOR_LENGTH = 150
MAX_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = float(getattr(
    settings, "STATEMENT_CLASSIFICATION_RETRY_BACKOFF_SECONDS", 0.05))
RETRY_BACKOFF_MAX_SECONDS = float(getattr(
    settings, "STATEMENT_CLASSIFICATION_RETRY_BACKOFF_MAX_SECONDS", 0.25))

# One movement's expense capture is named by the register, not by the browser: the
# same movement re-confirms against the same capture instead of minting a second one.
CAPTURE_TOKEN_PREFIX = "m6-004-movement"

RESOLUTION_TABLE = "ledger_statement_movement_resolution"
REQUEST_CLAIM_COLUMNS = (f"{RESOLUTION_TABLE}.request_id", f"{RESOLUTION_TABLE}.side")
EVENT_SIDE_COLUMNS = (f"{RESOLUTION_TABLE}.event_key", f"{RESOLUTION_TABLE}.side")

#: The reviewed-candidates acknowledgement is a fingerprint, not a checkbox: it is
#: derived from the exact preview the owner read and the exact competing-candidate facts
#: listed there. A confirmation re-derives it from the state it re-reads, so an
#: acknowledgement carried over from an older preview — or from a preview that showed a
#: different candidate set — no longer matches and the confirmation refuses.
ACKNOWLEDGEMENT_KIND = "m6-004-reviewed-candidates"

#: The purpose text a wholly personal purchase records when the owner supplied none.
#: ``expenses.capture_expense`` (the accepted M5 capture, reused unchanged) requires a
#: nonblank purpose on every capture, and this slice does not change that rule; it stops
#: asking the owner to invent a business purpose for personal spending. The text is
#: fixed and accurate — it says what was recorded, not what the business got out of it —
#: so the same request re-reads the same capture facts on a replay. An owner-supplied
#: purpose is kept exactly as written for every classification, and a business or mixed
#: purchase still needs one.
PERSONAL_PURPOSE_TEXT = "Personal purchase"

HISTORICAL_ROUTE_NOTE = (
    "History that lands inside an already-verified or formally locked window is never "
    "posted as a new ordinary entry: it goes through the reviewed historical batch "
    "path (``core.historical_batch``) or the locked-period resolution, so the verified "
    "window stays truthful. This movement stays in Needs Review."
)

#: The supported transfer pairings in the owner's words, so a competing pairing is
#: reported in plain language (rule 3 / rule 4). Same words the reviewed register uses.
TRANSFER_MAPPING_LABELS = {
    statement_transfers.MAPPING_RESERVE:
        "Between two tracked business accounts — an asset move only, never income or "
        "expense (rule 3)",
    statement_transfers.MAPPING_CARD_SETTLEMENT:
        "Card settlement — paying the business card liability; from a personal account "
        "it credits Owner Contribution (rule 4)",
    statement_transfers.MAPPING_CONTRIBUTION:
        "Owner contribution — personal money into a business account, not revenue",
    statement_transfers.MAPPING_DRAW:
        "Owner draw — business money into a personal account, not an expense",
    statement_transfers.MAPPING_PERSONAL_NO_POST:
        "Personal to personal — an explicit no-business-posting decision, no journal "
        "line",
}


class StatementClassificationError(Exception):
    """Base for every forward-classification refusal."""


class StatementClassificationRequestError(StatementClassificationError):
    """The request is malformed: a classification this slice cannot record, a split
    that does not add up, a missing purpose or category, or an unusable date."""


class StatementClassificationMovementMissing(StatementClassificationError):
    """No register movement has that id."""


class StatementClassificationNotExpense(StatementClassificationError):
    """This movement is not a spending movement in its own account: a deposit, a card
    payment, a verified zero, or an account type the accepted contract does not fund
    purchases from. It stays in Needs Review (or transfer pairing) with the reason."""


class StatementClassificationClaimConflict(StatementClassificationError):
    """This movement already has a claim, or the event this classification would
    create is already claimed by another register movement."""


class StatementClassificationCaptureConflict(StatementClassificationError):
    """A capture already recorded from this register row describes a different
    purchase than the one being confirmed."""


class StatementClassificationCompetingResolution(StatementClassificationError):
    """A compatible recorded event or a supported transfer pairing competes with a new
    expense event and this request carries no acknowledgement of it: the competition is
    named, and the owner either resolves it through the reviewed match or transfer path
    or confirms the new event with an explicit reviewed-candidates acknowledgement."""


class StatementClassificationReviewRequired(StatementClassificationCompetingResolution):
    """This movement has eligible candidates the owner has not acknowledged. Nothing is
    posted and no candidate is dismissed: the preview facts and the acknowledgement the
    current preview issues are reported so the choice is made deliberately."""


class StatementClassificationReviewBlocked(StatementClassificationError):
    """The reused M5 review refuses this posting for a reason the accepted contract
    keeps: a pre-anchor date, a locked period, an unusable category, or funding the
    chart does not map."""


class StatementClassificationStalePreview(StatementClassificationError):
    """The movement, its candidates, its claims or its source rows no longer match the
    digest the owner reviewed."""


class StatementClassificationReplayConflict(StatementClassificationError):
    """This request id already confirmed something else."""


class StatementClassificationRace(StatementClassificationError):
    """Concurrent writes kept refusing this unit of work; nothing was written."""


@dataclass(frozen=True)
class ClassificationPreview:
    """What the owner reviews before classifying one movement as one new expense."""

    movement_id: int
    account_id: int
    account_name: str
    account_type: str
    ownership: str
    statement_date: str
    signed_cents: int
    gross_cents: int
    currency: str
    capture_token: str
    capture_date: str
    vendor: str
    description: str
    business_purpose: str
    classification: str
    business_cents: int
    personal_cents: int
    expense_ledger_code: str | None
    funding_ledger_code: str | None
    checkpoint: dict | None
    reconciliations: tuple
    lines: tuple
    candidates: tuple
    transfer_candidates: tuple
    blocked: tuple
    review_required: tuple
    claims: dict
    source_rows: tuple
    notes: tuple
    candidates_digest: str
    candidates_acknowledgement: str
    digest: str

    def as_dict(self) -> dict:
        return {
            "movement_id": self.movement_id, "account_id": self.account_id,
            "account_name": self.account_name, "account_type": self.account_type,
            "ownership": self.ownership, "statement_date": self.statement_date,
            "signed_cents": self.signed_cents, "gross_cents": self.gross_cents,
            "currency": self.currency, "capture_token": self.capture_token,
            "capture_date": self.capture_date, "vendor": self.vendor,
            "description": self.description,
            "business_purpose": self.business_purpose,
            "classification": self.classification,
            "business_cents": self.business_cents,
            "personal_cents": self.personal_cents,
            "expense_ledger_code": self.expense_ledger_code,
            "funding_ledger_code": self.funding_ledger_code,
            "checkpoint": dict(self.checkpoint) if self.checkpoint else None,
            "reconciliations": [dict(item) for item in self.reconciliations],
            "lines": [dict(item) for item in self.lines],
            "candidates": [dict(item) for item in self.candidates],
            "transfer_candidates": [dict(item) for item in self.transfer_candidates],
            "blocked": list(self.blocked),
            "review_required": list(self.review_required),
            "claims": dict(self.claims),
            "source_rows": [dict(item) for item in self.source_rows],
            "notes": list(self.notes), "digest": self.digest,
            "candidates_digest": self.candidates_digest,
            "candidates_acknowledgement": self.candidates_acknowledgement,
        }


@dataclass(frozen=True)
class ClassificationResult:
    """What one classification did — or, on a replay, what it already did."""

    resolution_id: int
    request_id: str
    movement_id: int
    capture_id: int
    capture_token: str
    expense_review_id: int
    event_key: str
    revision: int
    posting_record_id: int
    no_business_posting: bool
    classification: str
    business_cents: int
    personal_cents: int
    preview_digest: str
    request_digest: str
    facts_digest: str
    evidence_refs: tuple
    attached_rows: tuple
    replayed: bool

    def as_dict(self) -> dict:
        return {
            "resolution_id": self.resolution_id, "request_id": self.request_id,
            "movement_id": self.movement_id, "capture_id": self.capture_id,
            "capture_token": self.capture_token,
            "expense_review_id": self.expense_review_id,
            "event_key": self.event_key, "revision": self.revision,
            "posting_record_id": self.posting_record_id,
            "no_business_posting": self.no_business_posting,
            "classification": self.classification,
            "business_cents": self.business_cents,
            "personal_cents": self.personal_cents,
            "preview_digest": self.preview_digest,
            "request_digest": self.request_digest,
            "facts_digest": self.facts_digest,
            "evidence_refs": [dict(ref) for ref in self.evidence_refs],
            "attached_rows": list(self.attached_rows), "replayed": self.replayed,
        }


# --- public entry points ------------------------------------------------------

def prepare_classification_preview(movement_id, *, classification, business_cents,
                                   personal_cents, expense_ledger_id, capture_date,
                                   vendor="", description="", business_purpose=""):
    """Report the classification this request would create, with its review digest.

    Read-only in every sense: no capture, review, posting, claim or evidence row is
    written, and no chart row is created or relinked. The chart is read as it
    stands — the way the reused M5 review's confirm side reads it — so a
    business-ownership funding account whose ``FA-{pk}`` ledger link does not exist
    yet is named in ``blocked`` with its own reason instead of being charted by a
    preview. Chart setup belongs to the reviewed commands (an account's opening
    command, and the reused M5 review a confirmation runs), never to a read.
    """
    reviewed = _clean_request(
        classification=classification, business_cents=business_cents,
        personal_cents=personal_cents, expense_ledger_id=expense_ledger_id,
        capture_date=capture_date, vendor=vendor, description=description,
        business_purpose=business_purpose)
    movement = _load_movement(movement_id)
    # The movement's own shape is one of the facts the preview reports: a row that is
    # not spending in its own account is named in ``blocked`` with its own reason,
    # alongside the candidates and transfer pairings the owner must weigh, rather than
    # aborting the preview. Confirmation raises that same reason. A funding account the
    # chart has not linked yet is reported the same way: the reason is named, the chart
    # is never mutated here.
    state = _read_state(movement, reviewed, refuse=False)
    return _preview(movement, reviewed, state)


def confirm_classification(movement_id, *, classification, business_cents,
                           personal_cents, expense_ledger_id, capture_date, vendor,
                           description, business_purpose, request_id, actor, reason,
                           expected_digest,
                           reviewed_candidates_ack=None) -> ClassificationResult:
    """Capture, review, post, claim and evidence-link one movement as one unit.

    ``reviewed_candidates_ack`` is the acknowledgement token the preview issued for the
    competing candidates it listed. It is required whenever any eligible candidate exists
    and is checked against the state this call re-reads, so the owner's decision to post
    a new event alongside a recorded candidate — or to dismiss a transfer pairing for
    this row — is recorded rather than assumed.
    """
    reviewed = _clean_request(
        classification=classification, business_cents=business_cents,
        personal_cents=personal_cents, expense_ledger_id=expense_ledger_id,
        capture_date=capture_date, vendor=vendor, description=description,
        business_purpose=business_purpose)
    movement = _load_movement(movement_id)
    # Read the movement's own shape before anything else: a row that is not spending
    # in its own account is refused with that reason, whatever split and whatever
    # reason text were asked for it. (Named apart from the owner's ``reason``.)
    not_spending = _spending_reason(movement)
    if not_spending is not None:
        raise StatementClassificationNotExpense(not_spending)
    request_uuid = _clean_request_id(request_id)
    actor_name = _clean_actor(actor)
    reason_text = _clean_reason(reason)
    digest = _clean_digest(expected_digest, "expected_digest")
    acknowledgement = None
    if reviewed_candidates_ack is not None:
        acknowledgement = _clean_digest(reviewed_candidates_ack,
                                        "reviewed_candidates_ack")
    request_digest = _request_digest(
        movement_id=movement_id, reviewed=reviewed, request_uuid=request_uuid,
        actor=actor_name, reason=reason_text, expected_digest=digest,
        reviewed_candidates_ack=acknowledgement)

    last_error = None
    waited = 0.0
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return _confirm_once(
                movement_id, reviewed, request_uuid=request_uuid, actor_name=actor_name,
                reason_text=reason_text, expected_digest=digest,
                request_digest=request_digest, reviewed_candidates_ack=acknowledgement)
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

    raise StatementClassificationRace(
        f"the expense classification for request {request_uuid} was refused "
        f"{MAX_ATTEMPTS} times by concurrent writes to this register, after a bounded "
        f"wait of {waited:.2f}s: nothing was written, so review the current candidates "
        "and confirm again.") from last_error


# --- one unit of work ---------------------------------------------------------

def _confirm_once(movement_id, reviewed, *, request_uuid, actor_name, reason_text,
                  expected_digest, request_digest,
                  reviewed_candidates_ack) -> ClassificationResult:
    with transaction.atomic():
        # A request that already has a claim is answered from that claim first: the
        # first confirmation changes what this movement previews as, so a retry is
        # recognised by its own recorded request digest, never by re-running the
        # capture or the review.
        recorded = list(StatementMovementResolution.objects.filter(
            request_id=request_uuid).order_by("side", "id"))
        if recorded:
            return _replay_or_refuse(recorded, request_uuid=request_uuid,
                                     request_digest=request_digest)

        movement = _load_movement(movement_id)
        state = _read_state(movement, reviewed)
        preview = _preview(movement, reviewed, state)
        if preview.digest != expected_digest:
            raise StatementClassificationStalePreview(
                f"movement {movement_id} no longer previews as the classification this "
                f"confirmation was asked to apply: expected digest {expected_digest}, "
                f"the current preview is {preview.digest}. Review the current candidates "
                "and confirm that digest instead.")

        # The candidates the preview listed are still listed here, and the acknowledgement
        # is checked against them, not against what the caller claims it saw.
        _require_candidate_acknowledgement(
            preview, movement_id=movement_id, requested_ack=reviewed_candidates_ack)

        capture, review = _capture_and_review(movement, reviewed, state,
                                              actor_name=actor_name)

        # Claim uniqueness is decided by the database inside this transaction: a lost
        # claim unwinds the capture, the review and the posting with it, and the caller
        # classifies the expected request or event-side collision and retries.
        resolution = StatementMovementResolution.objects.create(
            movement=movement, kind=MOVEMENT_RESOLUTION_CLASSIFIED,
            side=RESOLUTION_SIDE_SINGLE, event_key=review.event_key,
            revision=review.revision, posting_id=review.posting_record_id,
            request_id=request_uuid, actor=actor_name, reason=reason_text,
            preview_digest=preview.digest, request_digest=request_digest,
            facts_digest=_facts_digest(movement, reviewed, review, preview))

        refs = tuple({"kind": "csv_row", "ref": str(item["row"])}
                     for item in state["source_rows"])
        for ref in refs:
            # One link per accepted occurrence. A failed link aborts the whole unit:
            # a movement is never left claiming an event whose statement rows were
            # not attached to it.
            posting.link_evidence(resolution.event_key, resolution.revision, ref)

        return _result(resolution, review, replayed=False,
                       attached=tuple(item["row"] for item in state["source_rows"]))


def _capture_and_review(movement, reviewed, state, *, actor_name):
    """Capture, then review and post, reusing the accepted M5 services unchanged."""
    token = _capture_token(movement)
    try:
        capture, _created = expenses.capture_expense(
            token, reviewed["capture_date"], state["gross_cents"],
            vendor=reviewed["vendor"], description=reviewed["description"],
            business_purpose=reviewed["business_purpose"],
            funding_account=movement.account, currency=movement.currency)
    except expenses.CaptureConflictError as exc:
        raise StatementClassificationCaptureConflict(
            f"register movement {movement.pk} already has a saved capture "
            f"({exc.capture.pk}) recording different purchase facts. A capture's "
            "date, amount and vendor are never rewritten by a later request: correct "
            "the saved capture through the auditable correction path, or leave the "
            "movement in Needs Review.") from exc

    # Recovery: a capture and its reviewed posting can already be committed while the
    # claim was the write that failed. The stored review is immutable, so an identical
    # request reuses it instead of preparing a second review whose digest could not
    # match the stored one; different facts are refused toward the correction path.
    stored = ExpenseReview.objects.filter(capture_id=capture.pk).first()
    if stored is not None:
        stored_facts = (stored.classification, stored.funding_account_id,
                        stored.expense_ledger_id, stored.business_cents,
                        stored.personal_cents)
        asked_facts = (reviewed["classification"], movement.account_id,
                       reviewed["expense_ledger_id"], reviewed["business_cents"],
                       reviewed["personal_cents"])
        if stored_facts != asked_facts:
            raise StatementClassificationCaptureConflict(
                f"capture {capture.pk} already carries a confirmed expense review "
                f"({stored.classification}, {stored.business_cents}/{stored.personal_cents} "
                "cents) with different facts than this request. A confirmed review is "
                "corrected through the auditable correction path, never confirmed a "
                "second time.")
        return capture, stored

    fields = dict(
        classification=reviewed["classification"],
        funding_account_id=movement.account_id,
        expense_ledger_id=reviewed["expense_ledger_id"],
        business_cents=reviewed["business_cents"],
        personal_cents=reviewed["personal_cents"])
    try:
        plan = expense_review.prepare_expense_review(capture.pk, **fields)
        review = expense_review.confirm_expense_review(
            capture.pk, actor=actor_name, expected_digest=plan.digest, **fields)
    except expense_review.ExpenseReviewError as exc:
        raise StatementClassificationReviewBlocked(str(exc)) from exc
    return capture, review


def _replay_or_refuse(recorded, *, request_uuid, request_digest) -> ClassificationResult:
    """Answer a repeated request from its recorded claim, or refuse what it cannot mean.

    Only the recorded kind says what that request id already did. A claim written by the
    existing-event match (``existing``) or by a paired transfer (``transfer``) is not this
    classification, and a claim written by an earlier classification under a different
    payload is not this one either: both are refused, never answered with a second,
    differently-shaped claim.
    """
    ours = [row for row in recorded if row.kind == MOVEMENT_RESOLUTION_CLASSIFIED]
    other = [row for row in recorded if row.kind != MOVEMENT_RESOLUTION_CLASSIFIED]
    if ours and all(row.request_digest == request_digest for row in ours):
        claim = ours[0]
        review = ExpenseReview.objects.filter(
            event_key=claim.event_key, revision=claim.revision).first()
        if review is None:
            raise StatementClassificationReplayConflict(
                f"request {request_uuid} claims {claim.event_key} revision "
                f"{claim.revision}, but no expense review records that posting "
                "identity: report this claim instead of replaying it.")
        return _result(claim, review, replayed=True, attached=())
    if other and not ours:
        label = ("paired transfer" if other[0].kind == MOVEMENT_RESOLUTION_TRANSFER
                 else "existing-event match" if other[0].kind == MOVEMENT_RESOLUTION_EXISTING
                 else f"{other[0].kind} resolution")
        raise StatementClassificationReplayConflict(
            f"request {request_uuid} already confirmed a {label} (movement "
            f"{other[0].movement_id} as {other[0].event_key} revision "
            f"{other[0].revision}): one request id cannot mean both a new expense and "
            "something else, so this classification needs its own request id.")
    raise StatementClassificationReplayConflict(
        f"request {request_uuid} already confirmed something else (recorded request "
        f"digest {recorded[0].request_digest}, this one is different): one request id "
        "cannot mean two different classifications.")


def _result(resolution, review, *, attached, replayed) -> ClassificationResult:
    refs = EvidenceLink.objects.filter(
        posting_record_id=resolution.posting_id).order_by("created_at", "id")
    return ClassificationResult(
        resolution_id=resolution.pk, request_id=str(resolution.request_id),
        movement_id=resolution.movement_id, capture_id=review.capture_id,
        capture_token=review.capture.capture_token, expense_review_id=review.pk,
        event_key=resolution.event_key, revision=resolution.revision,
        posting_record_id=resolution.posting_id,
        no_business_posting=review.no_business_posting,
        classification=review.classification, business_cents=review.business_cents,
        personal_cents=review.personal_cents,
        preview_digest=resolution.preview_digest,
        request_digest=resolution.request_digest,
        facts_digest=resolution.facts_digest,
        evidence_refs=tuple({"kind": link.kind, "ref": link.ref} for link in refs),
        attached_rows=attached, replayed=replayed)


# --- the reviewed state and its refusals --------------------------------------

def _read_state(movement, reviewed, *, refuse=True) -> dict:
    """Read everything this classification depends on.

    With ``refuse`` set (the confirmation path) a state that cannot record a new
    expense raises its typed refusal. Without it (the preview path) the same reasons
    are collected into ``blocked`` so the owner reads every competing possibility,
    with its own reason, before anything is offered. Either way nothing is guessed.
    """
    account = movement.account
    gross = abs(movement.amount_cents)
    blocked: list[str] = []

    def refuse_or_note(reason, error_cls):
        if refuse:
            raise error_cls(reason)
        blocked.append(reason)

    reason = _spending_reason(movement)
    if reason is not None:
        refuse_or_note(reason, StatementClassificationNotExpense)

    total = reviewed["business_cents"] + reviewed["personal_cents"]
    if total != gross:
        raise StatementClassificationRequestError(
            f"the split {reviewed['business_cents']} + {reviewed['personal_cents']} cents "
            f"does not match the {gross} cents this movement records: classify the exact "
            "amount the register row itself shows, in integer cents.")

    # Pure reads first: the checkpoint, the overlapping reconciliations and the
    # accepted mapping are reported whatever the outcome, so the owner sees the same
    # state the confirmation would re-read.
    checkpoint = _checkpoint_state(account)
    reconciliations = _reconciliations(movement, reviewed)
    lines: list = []
    mapping_error = None

    own_claim = StatementMovementResolution.objects.filter(movement=movement).first()
    if own_claim is not None:
        refuse_or_note(
            f"movement {movement.pk} is already resolved as {own_claim.event_key} "
            f"revision {own_claim.revision} by request {own_claim.request_id}: a movement "
            "has one current claim, so review that claim instead of classifying it again.",
            StatementClassificationClaimConflict)

    capture = ExpenseCapture.objects.filter(
        capture_token=_capture_token(movement)).first()
    event_claim = None
    if capture is not None:
        _check_saved_capture(capture, movement, reviewed, gross)
        event_claim = StatementMovementResolution.objects.filter(
            event_key=capture.derived_event_key,
            side=RESOLUTION_SIDE_SINGLE).first()
        if event_claim is not None:
            refuse_or_note(
                f"capture {capture.pk} already resolves movement "
                f"{event_claim.movement_id}, a different register movement: one expense "
                "event cannot be claimed as two movements' settlement side.",
                StatementClassificationClaimConflict)

    own_token = _capture_token(movement)
    candidates = find_existing_candidates(movement.pk)
    compatible = [candidate for candidate in candidates if candidate.compatible]
    # A compatible candidate naming this movement's own register-derived capture is not
    # a competing event: it is this slice's own earlier write seen from the candidate
    # side, and confirming reuses that capture and its reviewed posting instead of
    # minting a second one. Every other compatible candidate is a real competition.
    competing = [candidate for candidate in compatible
                 if candidate.lineage.get("capture_token") != own_token]
    own_reviewed = [candidate for candidate in compatible
                    if candidate.lineage.get("capture_token") == own_token]
    # Competition is reported, not decided here. A compatible recorded event and a
    # supported transfer pairing are each named in full — kind, event identity, movement
    # and mapping — and collected in ``review_required``: the confirmation needs the
    # owner's acknowledgement of exactly this set before it posts a new event, and it
    # re-reads the set before checking that acknowledgement. Nothing is refused because a
    # candidate merely exists, and nothing is dismissed because a confirmation was asked
    # for.
    review_required: list[str] = []
    if competing:
        named = "; ".join(
            f"{candidate.source_label} as {candidate.event_key} revision "
            f"{candidate.revision}" for candidate in competing)
        review_required.append(
            f"movement {movement.pk} already has {len(competing)} compatible recorded "
            f"event(s) ({named}). Confirm one of them through the existing-event match "
            "instead of classifying a new expense, or classify a new expense only with "
            "the reviewed-candidates acknowledgement this preview issues: one economic "
            "event posts once, so posting a second one is the owner's weighed decision, "
            f"never this slice's assumption. {len(candidates)} candidate(s) were read in "
            "total; the others are reported with their own conflicts and blockers.")

    transfers, transfer_note = _transfer_candidates(movement)
    if transfers:
        named = "; ".join(
            f"movement {item['movement_id']} on {item['account_name']} "
            f"({item['mapping_label']})" for item in transfers)
        review_required.append(
            f"movement {movement.pk} has an unclaimed supported transfer pairing "
            f"({named}). A transfer between tracked accounts is not income or expense: "
            "resolve the pairing through the reviewed transfer path, or classify this row "
            "as a purchase only with the reviewed-candidates acknowledgement this preview "
            "issues, which records that the pairing was weighed and not taken for this "
            "movement.")

    if reason is None:
        try:
            funding_ledger = _funding_ledger(account)
        except StatementClassificationReviewBlocked as exc:
            refuse_or_note(str(exc), StatementClassificationReviewBlocked)
            funding_ledger = None
        pre_anchor = _pre_anchor_reason(
            movement, reviewed, account, funding_ledger, checkpoint)
        if pre_anchor is not None:
            refuse_or_note(pre_anchor, StatementClassificationReviewBlocked)

        locked = [item for item in reconciliations
                  if item["status"] == RECONCILIATION_LOCKED]
        if locked:
            named = "; ".join(
                f"{item['account_name']} {item['period_start']}..{item['period_end']}"
                for item in locked)
            refuse_or_note(
                f"{reviewed['capture_date']} falls inside a formally locked reconciliation "
                f"range ({named}). A locked period is never mutated by a new ordinary "
                f"posting. {HISTORICAL_ROUTE_NOTE}",
                StatementClassificationReviewBlocked)

        expense_ledger = _expense_ledger(reviewed)
        try:
            lines = ledger_mapping.expense_purchase_lines(
                funding_account=account,
                expense_ledger_code=expense_ledger.code if expense_ledger else None,
                business_cents=reviewed["business_cents"],
                personal_cents=reviewed["personal_cents"],
                currency=movement.currency,
                funding_ledger_resolver=lambda _account: funding_ledger)
        except ledger_mapping.MappingError as exc:
            mapping_error = str(exc)
            refuse_or_note(
                f"the accepted expense mapping refuses this split: {exc}",
                StatementClassificationReviewBlocked)
    else:
        # No expense classification can be offered for this row, so no funding account,
        # category or journal line is derived for it either: a preview that listed lines
        # for a row it refuses to classify would misrepresent the row.
        funding_ledger = None
        expense_ledger = None

    return {
        "gross_cents": gross,
        "blocked": blocked,
        "review_required": review_required,
        "mapping_error": mapping_error,
        "funding_ledger": funding_ledger,
        "expense_ledger": expense_ledger,
        "checkpoint": checkpoint,
        "reconciliations": reconciliations,
        "lines": _line_facts(lines),
        "candidates": candidates,
        "own_reviewed": own_reviewed,
        "transfers": transfers,
        "transfer_note": transfer_note,
        "capture": capture,
        "movement_claim": _claim_facts(own_claim),
        "event_claim": _claim_facts(event_claim),
        "source_rows": _accepted_source_rows(movement),
    }


def _claim_facts(claim):
    """A recorded movement claim as reviewable facts, or ``None`` when there is none."""
    if claim is None:
        return None
    return {"id": claim.pk, "kind": claim.kind, "side": claim.side,
            "event_key": claim.event_key, "revision": claim.revision,
            "posting_record_id": claim.posting_id, "request_id": str(claim.request_id),
            "actor": claim.actor}


def _spending_reason(movement):
    """Why this movement is not a spending movement in its own account, or ``None``.

    A movement's signed amount is its own account's balance convention: a charge
    raises what a card owes, a purchase lowers what cash holds. The opposite sign is
    money arriving — a deposit, a card payment, a refund candidate — and belongs to the
    receipt, refund or transfer paths, never to an expense classification.
    """
    account = movement.account
    if account.account_type == ACCOUNT_TYPE_CREDIT_CARD:
        if movement.amount_cents > 0:
            return None
        if movement.amount_cents == 0:
            return (f"movement {movement.pk} records a verified zero balance change on "
                    f"{account.name}: it is a real no-change record, so it is not a "
                    "purchase. It stays in Needs Review.")
        return (f"movement {movement.pk} lowers what {account.name} owes by "
                f"{abs(movement.amount_cents)} cents: money arriving on a card is a "
                "payment, a refund or a transfer side, never a purchase. Review the "
                "existing-event candidates and the transfer pairing for this row.")
    if account.account_type in statement_transfers.CASH_TYPES:
        if movement.amount_cents < 0:
            return None
        if movement.amount_cents == 0:
            return (f"movement {movement.pk} records a verified zero balance change on "
                    f"{account.name}: it is a real no-change record, so it is not a "
                    "purchase. It stays in Needs Review.")
        return (f"movement {movement.pk} raises the funds {account.name} holds by "
                f"{abs(movement.amount_cents)} cents: money arriving is a receipt, a "
                "refund or a transfer side, never a purchase. Review the "
                "existing-event candidates and the transfer pairing for this row.")
    return (f"{account.name} is a {account.account_type} account: the accepted contract "
            "records purchases funded from tracked cash accounts and card liabilities "
            "only, so this movement stays in Needs Review until the account's role is "
            "reviewed.")


def _transfer_candidates(movement):
    """Every pairing the accepted transfer service could support for this movement.

    Mirrors the reviewed register's own pairing read: only the account types and signs
    ``statement_transfers`` can project as the opposing side, only unclaimed movements,
    never the same account, and never a mapping the accepted contract does not support.
    """
    try:
        own_side = statement_transfers._cash_side(movement)
    except statement_transfers.StatementTransferError as exc:
        return [], str(exc)
    gross = abs(movement.amount_cents)
    if own_side == RESOLUTION_SIDE_OUT:
        opposing = (Q(account__account_type__in=statement_transfers.CASH_TYPES,
                      amount_cents=gross)
                    | Q(account__account_type=ACCOUNT_TYPE_CREDIT_CARD,
                        amount_cents=-gross))
    else:
        opposing = Q(account__account_type__in=statement_transfers.CASH_TYPES,
                     amount_cents=-gross)
    claimed = StatementMovementResolution.objects.values_list("movement_id", flat=True)
    others = (StatementMovement.objects
              .filter(currency=movement.currency).filter(opposing)
              .exclude(account_id=movement.account_id)
              .exclude(pk__in=claimed)
              .exclude(pk=movement.pk)
              .select_related("account")
              .order_by("statement_date", "id"))
    found = []
    for other in others:
        try:
            side = statement_transfers._cash_side(other)
            if side == own_side:
                continue
            out, inn = ((movement, other) if own_side == RESOLUTION_SIDE_OUT
                        else (other, movement))
            mapping, no_business_posting = statement_transfers._mapping_for(
                out.account, inn.account)
        except statement_transfers.StatementTransferError:
            continue
        found.append({
            "movement_id": other.pk, "account_id": other.account_id,
            "account_name": other.account.name,
            "account_type": other.account.account_type,
            "ownership": other.account.ownership,
            "statement_date": other.statement_date.isoformat(),
            "signed_cents": other.amount_cents, "side": side,
            "out_account": out.account.name, "in_account": inn.account.name,
            "mapping": mapping, "no_business_posting": no_business_posting,
            "mapping_label": TRANSFER_MAPPING_LABELS.get(mapping, mapping),
        })
    return found, None


def _funding_ledger(account):
    """The chart account the accepted review will credit, read the same read-only way.

    Personal-ownership accounts have no ledger account of their own by design and settle
    against Owner Contribution/Draw; a business-ownership account must already carry its
    ``FA-{pk}`` account. The preview reads the link as it stands and reports its absence
    in ``blocked``; creating or relinking it belongs to the reviewed commands, so the
    refusal names the missing chart link instead of a read silently adding one.
    """
    if account.ownership != OWNERSHIP_BUSINESS:
        return None
    resolved = LedgerAccount.objects.filter(code=f"FA-{account.pk}").first()
    if resolved is None:
        raise StatementClassificationReviewBlocked(
            f"funding account {account.name} has no linked ledger account "
            f"(expected code FA-{account.pk}), so the accepted expense mapping cannot "
            "credit it. Report the account's chart link instead of classifying this "
            "movement.")
    return resolved


def _expense_ledger(reviewed):
    if reviewed["expense_ledger_id"] is None:
        return None
    ledger_account = LedgerAccount.objects.filter(
        pk=reviewed["expense_ledger_id"]).first()
    if ledger_account is None:
        raise StatementClassificationRequestError(
            f"no ledger account has id {reviewed['expense_ledger_id']!r}: name the "
            "expense category the business part of this purchase belongs to.")
    return ledger_account


def _checkpoint_state(account):
    state = ledger_cutover.current_checkpoint_state(account)
    if state is None:
        return None
    return {
        "revision": state["revision"],
        "has_journal": state["has_journal"],
        "is_checkpoint": state["is_checkpoint"],
        "closing_date": _iso(state["closing_date"]),
        "closing_balance_cents": state["closing_balance_cents"],
    }


def _pre_anchor_reason(movement, reviewed, account, funding_ledger, checkpoint):
    """The same guard the reused M5 review applies, reported before a digest is built.

    Only business funding is guarded: a personally funded purchase settles against
    Owner Contribution and never moves that account's verified ledger balance.
    """
    if funding_ledger is None or checkpoint is None:
        return None
    if not checkpoint["is_checkpoint"] or checkpoint["closing_date"] is None:
        return None
    closing = checkpoint["closing_date"]
    if isinstance(closing, str):
        closing = date.fromisoformat(closing)
    if reviewed["capture_date"] > closing:
        return None
    return (
        f"{reviewed['capture_date']} is on or before the verified opening checkpoint of "
        f"{account.name} (checkpoint revision {checkpoint['revision']} closes "
        f"{checkpoint['closing_date']}): a new ordinary posting would land inside the "
        f"already-verified window. {HISTORICAL_ROUTE_NOTE}")


def _reconciliations(movement, reviewed):
    """Every reconciliation checkpoint overlapping this posting's date on this account."""
    account = movement.account
    rows = StatementReconciliation.objects.filter(
        account=account, period_start__lte=reviewed["capture_date"],
        period_end__gte=reviewed["capture_date"]).order_by("period_start", "id")
    return [{"id": row.pk, "account_id": account.pk, "account_name": account.name,
             "period_start": row.period_start.isoformat(),
             "period_end": row.period_end.isoformat(), "status": row.status}
            for row in rows]


def _check_saved_capture(capture, movement, reviewed, gross):
    """A register-derived capture token already exists: identical facts are a retry."""
    differences = []
    if capture.capture_date != reviewed["capture_date"]:
        differences.append(f"date {capture.capture_date} recorded, "
                           f"{reviewed['capture_date']} asked")
    if capture.amount_cents != gross:
        differences.append(f"amount {capture.amount_cents} cents recorded, "
                           f"{gross} cents asked")
    for label, field, asked in (("vendor", "vendor", reviewed["vendor"]),
                                ("description", "description", reviewed["description"]),
                                ("business purpose", "business_purpose",
                                 reviewed["business_purpose"])):
        recorded = getattr(capture, field)
        if (recorded or "") != asked:
            differences.append(f"{label} {recorded!r} recorded, {asked!r} asked")
    if capture.funding_account_id != movement.account_id:
        differences.append(f"funding account {capture.funding_account_id} recorded, "
                           f"{movement.account_id} asked")
    if differences:
        raise StatementClassificationCaptureConflict(
            f"register movement {movement.pk} already has saved capture {capture.pk} "
            f"recording different facts ({'; '.join(differences)}). A capture is never "
            "rewritten by a later request: correct it through the auditable correction "
            "path, or leave this movement in Needs Review.")


def _line_facts(lines):
    """The previewed journal lines as reviewable facts, keyed by stable chart codes."""
    if not lines:
        return []
    codes = {account.pk: account.code for account in LedgerAccount.objects.filter(
        pk__in={line.account_id for line in lines})}
    return [{"code": codes.get(line.account_id, f"ledger-account-{line.account_id}"),
             "direction": line.direction, "amount_cents": line.amount_cents,
             "currency": line.currency, "memo": line.memo} for line in lines]


def _accepted_source_rows(movement):
    """Every accepted occurrence of this movement, canonical row first."""
    rows = [{"row": movement.original_row_id, "kind": "original"}]
    for source in StatementMovementSource.objects.filter(
            movement=movement).select_related("source_row").order_by("id"):
        if source.source_row_id != movement.original_row_id:
            rows.append({"row": source.source_row_id, "kind": source.kind})
    return rows


# --- the preview and its digests ----------------------------------------------

def _preview(movement, reviewed, state) -> ClassificationPreview:
    account = movement.account
    candidates = tuple(
        {"kind": candidate.kind, "source_id": candidate.source_id,
         "source_label": candidate.source_label, "event_key": candidate.event_key,
         "revision": candidate.revision, "gross_cents": candidate.gross_cents,
         "signed_cents": candidate.signed_cents, "direction": candidate.direction,
         "economic_date": _iso(candidate.economic_date),
         "posting_status": candidate.posting_status,
         "compatible": candidate.compatible, "ambiguous": candidate.ambiguous,
         "conflicts": list(candidate.conflicts),
         "blockers": list(candidate.blockers), "notes": list(candidate.notes)}
        for candidate in state["candidates"])
    notes = [state["transfer_note"]] if state["transfer_note"] else []
    if reviewed["purpose_substituted"]:
        notes.append(
            "No purpose was supplied for this wholly personal purchase, so the accepted "
            f"capture records {PERSONAL_PURPOSE_TEXT} as its purpose: what was recorded, "
            "in the owner's terms, never an invented business purpose. A personal note "
            "written in the description is kept exactly as written.")
    if state["transfers"]:
        notes.append("This movement could instead be one side of a supported transfer "
                     "pairing between tracked accounts; a transfer is never income or "
                     "expense, so the pairing has to be reviewed deliberately.")
    if any(not candidate["compatible"] for candidate in candidates):
        notes.append("Other candidates were read and are not selectable: each one names "
                     "its own conflict or blocker. They do not block this "
                     "classification on their own, and nothing here chooses for the "
                     "owner.")
    if state["capture"] is not None:
        notes.append(f"Capture {state['capture'].pk} already exists for this register "
                     "row with identical facts: confirming reuses that capture and its "
                     "reviewed posting instead of creating a second one.")
    if state["own_reviewed"]:
        notes.append(
            f"{state['own_reviewed'][0].source_label} is the reviewed posting this "
            "register row's own capture already produced: confirming claims this "
            "movement against that event instead of posting a second one.")
    if not state["lines"]:
        if state["mapping_error"]:
            notes.append(
                f"The accepted expense mapping produced no journal lines for this request "
                f"({state['mapping_error']}). Nothing is posted and nothing is guessed: "
                "the category or funding the chart does not carry stays in Needs Review.")
        else:
            notes.append("The accepted mapping produces no journal lines: this is the "
                         "audited no-business-posting decision for personal use of personal "
                         "funds, recorded as an explicit decision, never as an empty "
                         "journal.")
    if state["blocked"]:
        notes.append("This classification is not confirmable as it stands: every blocking "
                     "reason is listed in ``blocked``, and a confirmation refuses with the "
                     "matching reason instead of guessing past it.")
    if state["review_required"]:
        notes.append(
            f"{len(state['review_required'])} competing fact(s) need the owner's "
            "acknowledgement before this new event is confirmed; each one is listed in "
            "``review_required`` with its own identity, and "
            "``candidates_acknowledgement`` is the token that records weighing exactly "
            "what this preview lists. Without it the confirmation refuses; with it the "
            "decision is recorded, and a later candidate change makes the token stale "
            "rather than quietly dismissed.")
    claims = {
        "movement_claim": state["movement_claim"],
        "event_claim": state["event_claim"],
        "existing_capture": state["capture"].pk if state["capture"] is not None else None,
    }
    payload = _preview_payload(movement, reviewed, state, candidates, claims)
    expense_ledger = state["expense_ledger"]
    funding_ledger = state["funding_ledger"]
    digest = _digest(payload)
    return ClassificationPreview(
        movement_id=movement.pk, account_id=account.pk, account_name=account.name,
        account_type=account.account_type, ownership=account.ownership,
        statement_date=movement.statement_date.isoformat(),
        signed_cents=movement.amount_cents, gross_cents=state["gross_cents"],
        currency=movement.currency, capture_token=_capture_token(movement),
        capture_date=reviewed["capture_date"], vendor=reviewed["vendor"],
        description=reviewed["description"],
        business_purpose=reviewed["business_purpose"],
        classification=reviewed["classification"],
        business_cents=reviewed["business_cents"],
        personal_cents=reviewed["personal_cents"],
        expense_ledger_code=expense_ledger.code if expense_ledger else None,
        funding_ledger_code=funding_ledger.code if funding_ledger else None,
        checkpoint=state["checkpoint"], reconciliations=tuple(state["reconciliations"]),
        lines=tuple(state["lines"]), candidates=candidates,
        transfer_candidates=tuple(state["transfers"]),
        blocked=tuple(state["blocked"]), review_required=tuple(state["review_required"]),
        claims=claims, source_rows=tuple(state["source_rows"]), notes=tuple(notes),
        candidates_digest=payload["candidates_digest"],
        candidates_acknowledgement=_candidates_acknowledgement(
            digest, payload["candidates_digest"]),
        digest=digest)


def _preview_payload(movement, reviewed, state, candidates, claims) -> dict:
    """Everything the confirmation must still find unchanged when it re-derives this.

    The reused M5 review derives its own digest from the capture row, which does not
    exist at preview time, so what is bound here is the exact fact set that digest is
    derived from: the register-derived capture identity, the reviewed split, the funding
    account the movement itself names, and the expense category.
    """
    return {
        "movement": {
            "id": movement.pk, "account": movement.account_id,
            "account_type": movement.account.account_type,
            "ownership": movement.account.ownership,
            "statement_date": movement.statement_date.isoformat(),
            "signed_cents": movement.amount_cents, "currency": movement.currency,
            "original_row": movement.original_row_id,
        },
        "resolution": {"kind": MOVEMENT_RESOLUTION_CLASSIFIED,
                       "side": RESOLUTION_SIDE_SINGLE, "origin": "new expense event"},
        "capture": {
            "token": _capture_token(movement),
            "date": reviewed["capture_date"], "gross_cents": state["gross_cents"],
            "vendor": reviewed["vendor"], "description": reviewed["description"],
            "business_purpose": reviewed["business_purpose"],
            "funding_account": movement.account_id, "currency": movement.currency,
        },
        "review_request": {
            "classification": reviewed["classification"],
            "business_cents": reviewed["business_cents"],
            "personal_cents": reviewed["personal_cents"],
            "expense_ledger_code": (state["expense_ledger"].code
                                    if state["expense_ledger"] else None),
            "funding_ledger_code": (state["funding_ledger"].code
                                    if state["funding_ledger"] else None),
        },
        "lines": [dict(line) for line in state["lines"]],
        "checkpoint": dict(state["checkpoint"]) if state["checkpoint"] else None,
        "reconciliations": [dict(item) for item in state["reconciliations"]],
        "claims": dict(claims),
        "sources": list(state["source_rows"]),
        "candidates": [dict(item) for item in candidates],
        "transfer_candidates": [dict(item) for item in state["transfers"]],
        # Fingerprinted separately from the whole preview so the reviewed-candidates
        # acknowledgement can bind to the competing set specifically, and the preview
        # digest still covers everything else the confirmation re-reads.
        "candidates_digest": _candidates_digest(
            [dict(item) for item in candidates],
            [dict(item) for item in state["transfers"]]),
        "review_required": list(state["review_required"]),
        "blocked": list(state["blocked"]),
        "mapping_error": state["mapping_error"],
    }


def _candidates_digest(candidates, transfers) -> str:
    """The fingerprint of the competing-candidate state an acknowledgement is bound to.

    Every candidate the register read is included, selectable or not, together with every
    supported pairing: the owner acknowledges the candidate state they were shown, not a
    filtered version chosen for them. An empty read has its own digest, so an
    acknowledgement issued for a movement with no candidates can never be mistaken for
    one issued after a candidate appeared.
    """
    return _digest({"candidates": list(candidates), "transfer_candidates": list(transfers)})


def _candidates_acknowledgement(preview_digest, candidates_digest) -> str:
    """The token that records the owner weighed exactly this preview's competing set."""
    return _digest({"kind": ACKNOWLEDGEMENT_KIND, "preview_digest": preview_digest,
                    "candidates_digest": candidates_digest})


def candidates_acknowledgement(preview) -> str:
    """The acknowledgement token this preview issues, from the preview or its dict form.

    Pass the result as ``confirm_classification(..., reviewed_candidates_ack=...)``.
    The confirmation re-derives the token from the state it re-reads and compares, so the
    token is only valid while the previewed candidate state is still true.
    """
    if isinstance(preview, dict):
        return _candidates_acknowledgement(preview["digest"], preview["candidates_digest"])
    return _candidates_acknowledgement(preview.digest, preview.candidates_digest)


def _facts_digest(movement, reviewed, review, preview) -> str:
    """The canonical signed facts actually claimed: this movement against this posting."""
    return _digest({
        "movement": {"id": movement.pk, "signed_cents": movement.amount_cents,
                     "statement_date": movement.statement_date.isoformat(),
                     "currency": movement.currency, "account": movement.account_id},
        "event": {"event_key": review.event_key, "revision": review.revision,
                  "account": review.funding_account_id, "currency": review.currency,
                  "gross_cents": review.capture_amount_cents,
                  "economic_date": _iso(review.capture.capture_date)},
        "review": {"id": review.pk, "classification": review.classification,
                   "business_cents": review.business_cents,
                   "personal_cents": review.personal_cents,
                   "no_business_posting": review.no_business_posting},
        "kind": MOVEMENT_RESOLUTION_CLASSIFIED, "side": RESOLUTION_SIDE_SINGLE,
        # Recorded on the claim so the acknowledgement the confirmation required is
        # recoverable from the claim itself: it is the competing-candidate state this
        # new event was posted alongside, fingerprinted.
        "candidates_digest": preview.candidates_digest,
    })


def _require_candidate_acknowledgement(preview, *, movement_id, requested_ack) -> None:
    """Refuse a new event whose competing candidates were not acknowledged, or whose
    acknowledgement no longer matches the state this confirmation re-read.

    Both refusals happen before any write, and neither one decides the competition: the
    first names what the owner has to weigh and issues the token that records weighing it;
    the second reports that the preview the token came from is no longer the current one.
    With no competing candidate nothing is required, but a token that does not belong to
    this preview is still refused rather than waved through.
    """
    if not preview.review_required:
        # Nothing needs weighing here. An acknowledgement is still bound to the preview it
        # claims to come from: a token issued for some other candidate state is refused
        # rather than treated as harmless, because it would record a decision the owner
        # did not make about the facts this preview shows.
        if requested_ack is not None and requested_ack != preview.candidates_acknowledgement:
            raise StatementClassificationStalePreview(
                f"movement {movement_id}: the reviewed-candidates acknowledgement this "
                f"request carries ({requested_ack}) is not the acknowledgement the current "
                f"preview issues ({preview.candidates_acknowledgement}), and this preview "
                "lists no competing candidate to weigh. Re-preview the movement and, if a "
                "candidate appears, acknowledge the candidates actually listed.")
        return
    if requested_ack is None:
        raise StatementClassificationReviewRequired(
            f"movement {movement_id} has competing candidates this request does not "
            f"acknowledge: {'; '.join(preview.review_required)} Confirm the new expense "
            "with reviewed_candidates_ack="
            f"{preview.candidates_acknowledgement} (the acknowledgement this preview "
            "issues), or resolve the candidate through the reviewed existing-event match "
            "or transfer path first. Nothing was posted and no candidate was dismissed.")
    if requested_ack != preview.candidates_acknowledgement:
        raise StatementClassificationStalePreview(
            f"movement {movement_id}: the reviewed-candidates acknowledgement this "
            f"request carries ({requested_ack}) is not the acknowledgement the current "
            f"preview issues ({preview.candidates_acknowledgement}) for the candidates it "
            f"now lists: {'; '.join(preview.review_required)} A candidate appeared, "
            "changed or went away since that acknowledgement was issued. Review the "
            "current candidates and acknowledge them; an old acknowledgement is never "
            "taken as dismissal of a new candidate.")


def _request_digest(*, movement_id, reviewed, request_uuid, actor, reason,
                    expected_digest, reviewed_candidates_ack=None) -> str:
    return _digest({
        "movement": movement_id, "request": str(request_uuid), "actor": actor,
        "reason": reason, "preview_digest": expected_digest,
        # The acknowledgement is part of what the request means: the same request id
        # cannot be retried once with an acknowledgement of the candidates and once
        # without, and a replay is recognised only when both agree.
        "reviewed_candidates_ack": reviewed_candidates_ack,
        "classification": reviewed["classification"],
        "business_cents": reviewed["business_cents"],
        "personal_cents": reviewed["personal_cents"],
        "expense_ledger_id": reviewed["expense_ledger_id"],
        "capture_date": reviewed["capture_date"], "vendor": reviewed["vendor"],
        "description": reviewed["description"],
        "business_purpose": reviewed["business_purpose"],
    })


def _capture_token(movement) -> str:
    return f"{CAPTURE_TOKEN_PREFIX}-{movement.pk}"


def _digest(payload) -> str:
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


# --- request validation and conflict classification ---------------------------

def _load_movement(movement_id) -> StatementMovement:
    movement = (StatementMovement.objects.select_related("account", "original_row")
                .filter(pk=movement_id).first())
    if movement is None:
        raise StatementClassificationMovementMissing(
            f"No statement movement with id {movement_id!r}.")
    return movement


def _clean_request(*, classification, business_cents, personal_cents,
                   expense_ledger_id, capture_date, vendor, description,
                   business_purpose) -> dict:
    """Normalize the owner's reviewed classification facts, refusing what they cannot mean."""
    valid_classes = (EXPENSE_CLASS_BUSINESS, EXPENSE_CLASS_PERSONAL, EXPENSE_CLASS_MIXED)
    if classification not in valid_classes:
        raise StatementClassificationRequestError(
            "classification must be one of: " + ", ".join(valid_classes) + ".")
    for label, value in (("business_cents", business_cents),
                         ("personal_cents", personal_cents)):
        if isinstance(value, bool) or not isinstance(value, int):
            raise StatementClassificationRequestError(
                f"{label} must be an exact integer number of cents.")
        if value < 0:
            raise StatementClassificationRequestError(f"{label} cannot be negative.")
    if classification == EXPENSE_CLASS_BUSINESS and personal_cents:
        raise StatementClassificationRequestError(
            "a business-classified movement cannot carry a personal part: use mixed "
            "classification with an exact split instead.")
    if classification == EXPENSE_CLASS_PERSONAL and business_cents:
        raise StatementClassificationRequestError(
            "a personal-classified movement cannot carry a business part: use mixed "
            "classification with an exact split instead.")
    if classification == EXPENSE_CLASS_MIXED and not (business_cents and personal_cents):
        raise StatementClassificationRequestError(
            "a mixed movement needs a positive business part and a positive personal "
            "part; a single-sided purchase is classified business or personal.")
    if business_cents + personal_cents <= 0:
        raise StatementClassificationRequestError(
            "the reviewed split must be a positive amount: a movement that changes no "
            "balance is not a purchase.")

    if expense_ledger_id is None:
        if business_cents:
            raise StatementClassificationRequestError(
                "a business part needs the expense ledger category named before it can "
                "be posted; a wholly personal movement is the only one recorded without "
                "a category.")
    else:
        if isinstance(expense_ledger_id, bool) or not isinstance(expense_ledger_id, int):
            raise StatementClassificationRequestError(
                "expense_ledger_id must be a ledger account id or None.")
        if business_cents == 0:
            raise StatementClassificationRequestError(
                "a wholly personal movement has no business expense category to record.")

    day = _clean_date(capture_date)
    texts = {}
    for label, value in (("vendor", vendor), ("description", description),
                         ("business_purpose", business_purpose)):
        if not isinstance(value, str) or not value.strip():
            texts[label] = ""
            continue
        cleaned = value.strip()
        if any(ord(char) < 32 or ord(char) == 127 for char in cleaned):
            raise StatementClassificationRequestError(
                f"{label} cannot contain control characters")
        texts[label] = cleaned
    if not texts["vendor"] and not texts["description"]:
        raise StatementClassificationRequestError(
            "a purchase needs a vendor or a description: use the register row's own "
            "text when the institution named one.")
    purpose_substituted = False
    if not texts["business_purpose"]:
        if classification != EXPENSE_CLASS_PERSONAL:
            raise StatementClassificationRequestError(
                "a business or mixed purchase needs the business purpose the owner "
                "reviewed: state what this purchase was for. Only a wholly personal "
                f"purchase may leave it blank, and it then records {PERSONAL_PURPOSE_TEXT} "
                "as its purpose.")
        # Wholly personal spending is not a business purpose the owner has to invent. The
        # accepted capture layer still requires a nonblank purpose, so the fixed accurate
        # label is recorded, and the preview names it as what will be recorded.
        texts["business_purpose"] = PERSONAL_PURPOSE_TEXT
        purpose_substituted = True

    return {
        "classification": classification, "business_cents": business_cents,
        "personal_cents": personal_cents, "expense_ledger_id": expense_ledger_id,
        "capture_date": day, "vendor": texts["vendor"],
        "description": texts["description"],
        "business_purpose": texts["business_purpose"],
        # Reported, never digested: whether the purpose is the owner's own words or the
        # fixed wholly-personal label. Every digest that binds the purpose binds the
        # recorded text itself.
        "purpose_substituted": purpose_substituted,
    }


def _clean_date(value):
    if isinstance(value, bool):
        raise StatementClassificationRequestError(
            "capture_date must be the purchase date the owner reviewed.")
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            pass
    raise StatementClassificationRequestError(
        "capture_date must be a date the owner reviewed for this register row: the "
        "statement date is shown in the preview, but it is never assumed.")


def _clean_request_id(request_id) -> uuid.UUID:
    if isinstance(request_id, uuid.UUID):
        return request_id
    if isinstance(request_id, str) and request_id.strip():
        try:
            return uuid.UUID(request_id.strip())
        except ValueError:
            pass
    raise StatementClassificationRequestError(
        "confirming a classification needs a request_id: a UUID that identifies this "
        "confirmation, so a retried request is recognised instead of posted twice")


def _clean_actor(actor) -> str:
    if not isinstance(actor, str) or not actor.strip():
        raise StatementClassificationRequestError(
            "confirming a classification needs the actual actor: who reviewed this "
            "movement")
    name = actor.strip()
    if len(name) > MAX_ACTOR_LENGTH:
        raise StatementClassificationRequestError(
            f"the actor name is too long ({len(name)} characters, max "
            f"{MAX_ACTOR_LENGTH})")
    if any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise StatementClassificationRequestError(
            "the actor name cannot contain control characters")
    return name


def _clean_reason(reason) -> str:
    if not isinstance(reason, str) or not reason.strip():
        raise StatementClassificationRequestError(
            "confirming a classification needs the owner's reason: why this movement is "
            "this purchase, recorded so the claim explains itself later")
    return reason.strip()


def _clean_digest(value, field: str) -> str:
    if (isinstance(value, str) and len(value) == DIGEST_LENGTH
            and all(char in "0123456789abcdef" for char in value)):
        return value
    raise StatementClassificationRequestError(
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
