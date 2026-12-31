"""M4-003 C1a — durable explicit receipt-component review and posting service.

Controlling documents: ``M4_EXECUTION_PLAN.md`` C1a, ``M4_003_TICKET.md`` (Inputs
and implementation), ``M3_M4_HANDOFF.md`` (facts M3 preserves; funding
provenance), ``M0_ACCOUNTING_CONTRACT.md`` posting examples rows 28-33,
``M0_POSTING_RULES.md`` invariants 1-4, LOCKED M3-DEST-001, OPEN M4-PAY-001 and
M4-MILE-001.

This is the SERVICE gate only. It owns no queue, form, URL or confirmation page:
C1b signs a preview produced here and drives it through the real routes.

What the service owns
---------------------
``prepare_receipt_review``
    Read-only validation and the exact preview of one owner-supplied component
    split. It writes nothing: no chart row, no review, no posting, no period
    impact (the M4-005 extended-review U5 read boundary).

``confirm_receipt_review``
    One atomic command. Inside its own write transaction it re-reads every
    effect-determining fact (payment, client, destination account and its ledger
    link, standing fund purpose, posting state, opening checkpoint), refuses if
    anything the preview was produced against has moved (the C0 execution-
    freshness lesson), and then records the accepted immutable component review
    together with the posting it reviewed. Both commit or neither does.

Guarantees this module never breaks
-----------------------------------
* It never allocates. A missing component amount is a named missing fact — never
  all-service income and never a proportional default (OPEN M4-PAY-001).
* Service and an intentional advance stay separate durable components even
  though both are recognized as service revenue; a purchase reimbursement is its
  own income role; an accidental credit is a client liability (M4-003 matrix).
* It never infers anything from ``Paid``/applied status. An accepted M3
  operational receipt or application may exist with unreviewed components and
  stays exactly that (M3_M4_HANDOFF 2026-09-29 clarification).
* It never re-posts an already-posted original receipt — canonical or arbitrary
  historical event key — and never mints a replacement review for one. The
  accepted M4-003 legacy-receipt recognition is reused, not re-audited.
* It never reviews a receipt against canonical history that no longer stands:
  a derived-key chain that was reversed, corrected forward, or decided no-post
  is refused before any chart, classification, review or impact write, so a
  superseded revision can never be reported as the receipt's posted facts
  (C1a-F1). An unchanged canonical original is still attached, not reposted.
* The preview signature and the durable review bind the receipt's own source
  evidence (reference and evidence note) alongside the other source facts, so
  evidence changed after the preview is a stale-plan refusal (C1a-F2).
* The destination is bound by the account's own facts plus its ledger link's
  full row identity (id, code, role) when a link exists. The single exception is
  the deterministic initial link this command itself creates for a not-yet-linked
  business destination: the durable review stores the exact destination identity
  its own posting stood on, and an exact retry of that previewed command replays
  only while the live destination equals that recorded identity - so a moved,
  replaced or retyped link, or an ownership/type/currency change after the fact,
  is a refusal (C1a-F3).
* It never posts business-account movement earlier than that account's opening
  anchor: that history waits for the reviewed C3 backfill.
* It never edits a reviewed fact. A change is a later explicit correction.
"""
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.utils import timezone

from . import db_conflicts
from . import funds
from . import ledger
from . import ledger_corrections as corrections
from . import ledger_cutover
from . import ledger_mapping as lm
from . import posting
from .models import (
    CLIENT_PAYMENT_RECEIVED,
    FUND_PURPOSE_ACCIDENTAL_CREDIT,
    FUND_PURPOSE_NEEDS_REVIEW,
    FUND_PURPOSE_OTHER_REVIEWED,
    FUND_PURPOSE_SERVICE_ADVANCE,
    JOURNAL_ENTRY_NORMAL,
    JournalEntry,
    ACCOUNT_TYPE_CREDIT_CARD,
    LEDGER_ROLE_ASSET_CASH,
    LEDGER_ROLE_LIABILITY_CARD,
    ClientFundClassification,
    ClientPayment,
    OWNERSHIP_BUSINESS,
    POSTING_STATUS_NO_POST,
    RECONCILIATION_LOCKED,
    RECONCILIATION_NEEDS_RECHECK,
    PostingRecord,
    ReceiptComponentReview,
    StatementReconciliation,
)

# Contract mileage is reviewed separately from purchases and service.
COMPONENT_FIELDS = ("mileage_cents", "service_cents", "reimbursement_cents", "credit_cents", "advance_cents")

RECEIPT_REVIEW_STRATEGY = "receipt_review_posting"

# Names a guided caller can display. Every refusal names at least one.
MISSING_PAYMENT = "payment_not_received"
MISSING_DATE = "missing_receipt_date"
MISSING_DESTINATION = "missing_destination_account"
MISSING_COMPONENTS = "missing_reviewed_components"
MISSING_COMPONENT = "missing_component"
COMPONENT_TOTAL = "component_total_mismatch"
MIXED_PURPOSES = "mixed_remainder_purposes"
CONFLICTING_PURPOSE = "conflicting_fund_purpose"
UNMAPPED_PURPOSE = "unmapped_fund_purpose"
ALREADY_POSTED = "already_posted_receipt"
CHANGED_FACTS = "changed_reviewed_facts"
STALE_PLAN = "stale_review_plan"
SUPERSEDED_REVIEW = "review_superseded_by_correction"
CANONICAL_SUPERSEDED = "canonical_receipt_history_superseded"
CANONICAL_NO_POST = "canonical_receipt_history_no_post"
PRE_ANCHOR = "pre_anchor_history_requires_c3"
LOCKED_PERIOD = "locked_reconciliation_period"
MILEAGE_BLOCKED = "mileage_mapping_blocked"


class ReceiptReviewError(ValidationError):
    """A receipt-component review is incomplete, inconsistent or gated."""

    def __init__(self, message, *, missing_facts=()):
        super().__init__(message)
        self.missing_facts = tuple(missing_facts)


class ReceiptReviewUnresolved(ReceiptReviewError):
    """Required reviewed facts are missing: the receipt stays unposted and Needs
    Review. Nothing was posted and nothing was reviewed."""


class ReceiptReviewInvalid(ReceiptReviewUnresolved):
    """A supplied component value is not an exact, non-negative integer-cent
    amount. Binary floats are never accepted (M0_TECHNICAL_PLAN.md)."""


class ReceiptReviewBlocked(ReceiptReviewError):
    """The review depends on a gate this package must not cross (already-posted
    history, pre-anchor history, a locked period, mileage policy)."""


class ReceiptReviewConflict(ReceiptReviewError):
    """The reviewed facts no longer match what actually stands, or a competing
    reviewed command reached the same conclusion first."""


# --- Component input ----------------------------------------------------------


def _clean_component(name, value):
    """One exact integer-cent component amount, or a named refusal."""
    if isinstance(value, bool):
        raise ReceiptReviewInvalid(
            f"{name} must be an exact integer-cent amount, not a boolean."
        )
    if isinstance(value, int):
        cents = value
    elif isinstance(value, Decimal):
        if not value.is_finite():
            raise ReceiptReviewInvalid(f"{name} must be a finite amount.")
        try:
            cents = int(value.scaleb(2))
        except InvalidOperation:
            raise ReceiptReviewInvalid(f"{name} is not a valid amount.")
        if Decimal(cents) != value.scaleb(2):
            raise ReceiptReviewInvalid(
                f"{name} has sub-cent precision ({value}); money is stored in "
                f"exact integer cents."
            )
    else:
        raise ReceiptReviewInvalid(
            f"{name} must be an exact integer-cent amount (got {type(value).__name__}). "
            f"Binary floats are never accepted."
        )
    if cents < 0:
        raise ReceiptReviewInvalid(f"{name} cannot be negative ({cents}).")
    return cents


def _canonical_components(components):
    """Explicit components as a complete dict, or ``None`` for 'no review given'.

    A supplied mapping must name every component it means to assert; an omitted
    key is an unresolved fact, never a default (OPEN M4-PAY-001)."""
    if components is None:
        return None
    if not isinstance(components, Mapping):
        raise ReceiptReviewInvalid(
            "Components must be supplied as a mapping of the reviewed amounts: "
            + ", ".join(COMPONENT_FIELDS)
            + "."
        )
    unknown = sorted(set(components) - set(COMPONENT_FIELDS))
    if unknown:
        if any("mileage" in key for key in unknown):
            raise ReceiptReviewBlocked(
                "Mileage remains its own explicitly reviewed component type and "
                "has no accepted posting mapping yet (OPEN M4-MILE-001). It never "
                "falls back to service income.",
                missing_facts=(MILEAGE_BLOCKED,),
            )
        raise ReceiptReviewInvalid(
            f"Unknown receipt component(s): {', '.join(unknown)}. The reviewed "
            f"components are {', '.join(COMPONENT_FIELDS)}."
        )
    out = {}
    for name in COMPONENT_FIELDS:
        if name in components:
            out[name] = _clean_component(name, components[name])
        else:
            out[name] = 0 if name == "mileage_cents" else None
    return out


# --- Read-only source facts ---------------------------------------------------


def _fresh_payment(payment, using):
    """The payment is always re-read from the database, never trusted from a
    caller's cached ORM object (the C0 lesson)."""
    try:
        return (
            ClientPayment.objects.using(using)
            .select_related("client", "destination_account")
            .get(pk=payment.pk)
        )
    except ClientPayment.DoesNotExist:
        raise ReceiptReviewConflict(
            f"Receipt {payment.pk} no longer exists, so no review can be confirmed "
            f"against it. Nothing was recorded."
        )


def _fund_purpose(payment, using):
    classification = (
        ClientFundClassification.objects.using(using).filter(payment_id=payment.pk).first()
    )
    return classification.purpose if classification is not None else None


def _canonical_chain(event_key, target, chain_records, using):
    """What actually stands under one receipt posting identity (C1a-F1).

    The chain is inspected as a chain, not as a largest-revision number: the
    revision a new review would attach to is live only while no linked reversal
    stands against its entry and no later linked revision (replacement,
    adjustment or no-post decision) has moved the chain past it."""
    reversed_pk = None
    if target is not None and target.entry_id is not None:
        reversed_pk = (
            JournalEntry.objects.using(using)
            .filter(reverses_id=target.entry_id)
            .values_list("pk", flat=True)
            .first()
        )
    return {
        "event_key": event_key,
        "revisions": [record.revision for record in chain_records],
        "target_revision": target.revision if target is not None else None,
        "target_reversed": reversed_pk is not None,
        "later_revisions": [
            record.revision
            for record in chain_records
            if target is not None and record.revision > target.revision
        ],
    }


def _canonical_history_blocker(posting_state):
    """Named blocked fact when canonical receipt history cannot carry a new
    review, or ``None`` when it can.

    A canonical original receipt that still stands unchanged at the revision a
    review would attach to is supported: the review links to it without
    reposting. A chain that was reversed, corrected forward, or explicitly
    decided no-post is not: its superseded facts are not the receipt's posted
    facts, and only the accepted correction chain says what stands."""
    derived = posting_state["derived"]
    if derived is None:
        return None
    if derived["status"] == POSTING_STATUS_NO_POST:
        return CANONICAL_NO_POST
    chain = posting_state["chain"]
    if chain["target_reversed"] or chain["later_revisions"]:
        return CANONICAL_SUPERSEDED
    return None


def _posting_state(payment, using):
    """Canonical and legacy posting identity for this receipt, read from the
    accepted M4-003 recognition helpers rather than a second implementation.
    The canonical chain is read whole so a review can tell which revision
    actually stands (C1a-F1)."""
    derived_key = lm.derived_receipt_event_key(payment.pk)
    chain_records = list(
        PostingRecord.objects.using(using)
        .filter(event_key=derived_key)
        .order_by("revision")
    )
    derived = next((record for record in chain_records if record.revision == 1), None)
    state = {
        "derived_key": derived_key,
        "derived": (
            None
            if derived is None
            else {
                "event_key": derived.event_key,
                "revision": derived.revision,
                "status": derived.status,
                "entry_id": derived.entry_id,
                "fact_snapshot": derived.fact_snapshot,
            }
        ),
        "legacy": [
            {
                "event_key": record.event_key,
                "revision": record.revision,
                "status": record.status,
                "entry_id": record.entry_id,
                "fact_snapshot": record.fact_snapshot,
            }
            for record in lm.posted_original_receipt_postings(
                payment.pk, exclude_event_key=derived_key, using=using
            )
        ],
        "current_revision": chain_records[-1].revision if chain_records else None,
        "chain": _canonical_chain(derived_key, derived, chain_records, using),
    }
    return state


def _checkpoint_state(account, using):
    """This account's current opening checkpoint, through the single accepted
    read (``current_checkpoint_state``). ``None`` means no opening lineage."""
    if account is None:
        return None
    state = ledger_cutover.current_checkpoint_state(account, using=using)
    if state is None:
        return None
    return {
        "revision": state["revision"],
        "has_journal": state["has_journal"],
        "is_checkpoint": state["is_checkpoint"],
        "closing_date": (
            state["closing_date"].isoformat() if state["closing_date"] else None
        ),
        "closing_balance_cents": state["closing_balance_cents"],
    }


def _operational_state(payment, using):
    """The accepted M3 operational facts this review must preserve untouched:
    applications, reserved/consumed funds and correction-origin credits. They
    are context only — never a component classification (M3_M4_HANDOFF)."""
    applications = list(
        payment.applications.using(using).values(
            "id", "amount_cents", "status", "funding_kind", "component_review_status"
        )
    )
    return {
        "applications": applications,
        "consumed_cents": payment.consumed_cents,
        "reserved_cents": payment.reserved_cents,
        "correction_credits": list(
            payment.correction_credits.using(using).values("id", "amount_cents", "remaining_cents")
        ),
        "needs_review_flag": payment.needs_review,
    }


def _canonical_lines(requests):
    return sorted(
        [r["code"], r["direction"], r["amount_cents"], r["currency"]] for r in requests
    )


# The durable marker for the one link transition a confirmation command may
# produce itself: the deterministic chart link it gives a not-yet-linked
# business-owned real account (C1a-F3). It is never a real LedgerAccount id.
COMMAND_OWNED_LINK_MODE = "command-owned-initial-link"
COMMAND_OWNED_LINK_ID = COMMAND_OWNED_LINK_MODE


def _deterministic_link_facts(identity):
    """The exact ledger link the accepted chart (``core.ledger.ensure_chart``)
    gives a business-owned real account: code ``FA-<account id>`` and the role
    derived from the account type. ``None`` for personal-owned accounts, which
    deliberately have no business ledger account."""
    if identity["account_ownership"] != OWNERSHIP_BUSINESS:
        return None
    role = (
        LEDGER_ROLE_LIABILITY_CARD
        if identity["account_type"] == ACCOUNT_TYPE_CREDIT_CARD
        else LEDGER_ROLE_ASSET_CASH
    )
    return {"code": f"FA-{identity['account_id']}", "role": role}


def _bound_destination_identity(identity):
    """The destination facts the review signature binds (C1a-F3).

    The account's own effect-determining facts are bound exactly. When a ledger
    link exists it is bound by its full row identity - id, code and role - the
    same facts the accepted C0 cutover commands bind
    (``ledger_cutover._source_identity``), so a moved, replaced or retyped link
    is a changed fact needing a fresh preview. When no link exists yet the
    binding names the deterministic link the accepted chart will give this
    account (code and derived role) under the ``COMMAND_OWNED_LINK_ID`` marker:
    the first posting to a not-yet-linked business destination is then the
    confirmation's own accepted link transition, and an exact retry of that
    previewed command stays valid - realized only by that exact code and role,
    never by an arbitrary chart row or role movement wearing the same code.
    """
    missing = [
        key
        for key in (
            "account_id", "account_ownership", "account_type", "account_currency",
            "ledger_account",
        )
        if key not in identity
    ]
    if missing:
        raise ReceiptReviewInvalid(
            "A receipt review's expected destination identity is incomplete: "
            + ", ".join(missing)
            + ". Preview again against the current account."
        )
    bound = {key: value for key, value in identity.items() if key != "ledger_account"}
    linked = identity["ledger_account"]
    if linked is not None:
        for key in ("id", "code", "role"):
            if linked.get(key) is None:
                raise ReceiptReviewInvalid(
                    "A receipt review's expected destination identity carries an "
                    f"incomplete ledger link ({key} missing). Preview again."
                )
        bound["link_mode"] = "linked"
        bound["link_id"] = linked["id"]
        bound["link_code"] = linked["code"]
        bound["link_role"] = linked["role"]
        return bound
    deterministic = _deterministic_link_facts(identity)
    if deterministic is not None:
        # Previewed with no link: only this command's own deterministic initial
        # link may realize it, and only with exactly these facts.
        bound["link_mode"] = COMMAND_OWNED_LINK_MODE
        bound["link_id"] = COMMAND_OWNED_LINK_ID
        bound["link_code"] = deterministic["code"]
        bound["link_role"] = deterministic["role"]
    else:
        # Personal-owned destinations deliberately stay unlinked.
        bound["link_mode"] = "no-link"
        bound["link_id"] = None
        bound["link_code"] = None
        bound["link_role"] = None
    return bound


def _destination_bindings_match(expected, actual):
    """True when ``actual`` is exactly what the previewed ``expected`` binding
    bound, with the single command-owned initial-link transition as the only
    exception (C1a-F3). A linked binding must match id, code and role exactly;
    a command-owned binding may only stay unlinked (the transition has not run
    yet) or be realized by the deterministic code and chart-derived role for
    the bound account facts - never by an arbitrary row or a moved role."""
    for key in ("account_id", "account_ownership", "account_type", "account_currency"):
        if expected[key] != actual[key]:
            return False
    if expected["link_mode"] == "linked":
        return actual["link_mode"] == "linked" and all(
            expected[key] == actual[key]
            for key in ("link_id", "link_code", "link_role")
        )
    if expected["link_mode"] == COMMAND_OWNED_LINK_MODE:
        if actual["link_mode"] == COMMAND_OWNED_LINK_MODE:
            # Still unlinked: the same account facts name the same deterministic
            # link, and this command's own posting is what will create it.
            return True
        deterministic = _deterministic_link_facts(expected)
        return (
            deterministic is not None
            and actual["link_mode"] == "linked"
            and actual["link_code"] == deterministic["code"]
            and actual["link_role"] == deterministic["role"]
        )
    return expected["link_mode"] == actual["link_mode"]


def _review_source_identity(payment, components, purpose, posting_state, checkpoint, requests, using):
    """The canonical reviewed source identity. It carries every fact that
    determines the posting effect plus the receipt's source identity, and it is
    stored durably on the accepted review."""
    destination = payment.destination_account
    raw_destination = (
        None if destination is None else ledger_cutover._source_identity(destination, using=using)
    )
    return {
        "payment_id": payment.pk,
        "client_id": payment.client_id,
        "receipt_amount_cents": payment.amount_cents,
        "currency": payment.currency,
        "status": payment.status,
        "received_on": payment.received_on.isoformat() if payment.received_on else None,
        "notice_date": payment.notice_date.isoformat() if payment.notice_date else None,
        "bank_posted_on": (
            payment.bank_posted_on.isoformat() if payment.bank_posted_on else None
        ),
        "request_id": payment.request_id,
        # The receipt's own source evidence (M3_M4_HANDOFF: preserve source
        # links; DEC-M3-EVIDENCE-001). The review is bound to the evidence the
        # owner actually reviewed, so a reference or note changed after the
        # preview is a stale-plan refusal, never a silent re-binding (C1a-F2).
        "evidence": {
            "reference": payment.reference,
            "evidence_note": payment.evidence_note,
        },
        "destination": raw_destination,
        # What the signature actually binds about the destination (C1a-F3). The
        # raw identity above stays in the durable record for audit; the binding is
        # the same command's own chart-link transition seen from either side.
        "destination_binding": (
            None if raw_destination is None else _bound_destination_identity(raw_destination)
        ),
        "components": dict(components),
        "fund_purpose": purpose,
        "posting": posting_state,
        "checkpoint": checkpoint,
        "lines": _canonical_lines(requests),
    }


def _signature(payload):
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


# The facts the review signature actually binds (C1a-F3). The raw destination
# identity, the realized post-link destination identity, the posting state and
# the funding purpose stay in the durable record for audit but are not signed:
# the destination binding carries every destination fact the posting effect
# depends on, and the realized identity carries the exact destination the
# posting itself stood on.
SIGNED_FACT_EXCLUSIONS = ("posting", "fund_purpose", "destination", "destination_realized")


def _signed_subset(source_identity):
    return {
        key: value
        for key, value in source_identity.items()
        if key not in SIGNED_FACT_EXCLUSIONS
    }


# --- The plan -----------------------------------------------------------------


@dataclass(frozen=True)
class ReceiptReviewPlan:
    """Read-only prepare/validation result: what one exact confirmation would do,
    or exactly which facts block it."""

    payment_id: int
    components: dict
    source_identity: dict
    signed_facts: dict
    signature: str
    requests: list
    posting_state: dict
    checkpoint: dict
    reconciliations: list
    operational: dict
    missing_facts: tuple
    blocked: tuple

    @property
    def ok(self):
        return not self.missing_facts and not self.blocked

    @property
    def preview_lines(self):
        return [dict(r) for r in self.requests]

    @property
    def already_posted(self):
        return bool(self.posting_state["legacy"]) or self.posting_state["derived"] is not None


def _build_plan(payment, components, *, using="default", has_accepted_review=False):
    """Assemble the plan from freshly read facts. Never writes anything.

    ``has_accepted_review`` records that an accepted durable review already
    stands for this receipt. Such a review dominates: its own supersession
    guard decides what a later command may do, so it is never refused through
    a canonical-history gate it already satisfied."""
    missing = []
    blocked = []

    purpose = _fund_purpose(payment, using)
    posting_state = _posting_state(payment, using)
    destination = payment.destination_account
    checkpoint = _checkpoint_state(destination, using)
    operational = _operational_state(payment, using)

    if payment.status != CLIENT_PAYMENT_RECEIVED:
        missing.append(MISSING_PAYMENT)
    if payment.received_on is None:
        missing.append(MISSING_DATE)
    if destination is None:
        missing.append(MISSING_DESTINATION)

    if components is None:
        missing.append(MISSING_COMPONENTS)
        components = {name: None for name in COMPONENT_FIELDS}
    unresolved = [name for name in COMPONENT_FIELDS if components[name] is None]
    if unresolved and MISSING_COMPONENTS not in missing:
        missing.extend(f"{MISSING_COMPONENT}:{name}" for name in unresolved)

    canonical = {name: (components[name] or 0) for name in COMPONENT_FIELDS}
    total = sum(canonical.values())
    if not unresolved:
        if total == 0:
            missing.append(MISSING_COMPONENTS)
        elif total != payment.amount_cents:
            missing.append(COMPONENT_TOTAL)

    # Standing funding purpose is never silently overwritten.
    if canonical["credit_cents"] and canonical["advance_cents"]:
        blocked.append(MIXED_PURPOSES)
    elif purpose == FUND_PURPOSE_OTHER_REVIEWED:
        blocked.append(UNMAPPED_PURPOSE)
    elif not unresolved and purpose == FUND_PURPOSE_ACCIDENTAL_CREDIT and not canonical["credit_cents"]:
        blocked.append(CONFLICTING_PURPOSE)
    elif not unresolved and purpose == FUND_PURPOSE_SERVICE_ADVANCE and not canonical["advance_cents"]:
        blocked.append(CONFLICTING_PURPOSE)

    if canonical["mileage_cents"] and not has_accepted_review and payment.applications.filter(status="applied").exists():
        raise ReceiptReviewBlocked(
            "Reverse prior applications before assigning mileage income to this receipt."
        )
    requests = []
    if MISSING_DESTINATION not in missing:
        try:
            requests = lm.receipt_line_requests(payment, **canonical, using=using)
        except lm.MappingError as exc:
            blocked.append(f"unresolved_ledger_account: {exc}")

    # Already-posted original receipts (canonical or an arbitrary historical key)
    # never acquire a second cash posting or a replacement review.
    if posting_state["legacy"]:
        blocked.append(ALREADY_POSTED)

    # Canonical history that no longer stands cannot carry a new review (C1a-F1):
    # a reversed, corrected-forward or no-post derived chain is refused here,
    # before any chart, classification, review or period-impact write, rather
    # than being reviewed against its superseded first revision. An unchanged
    # canonical original stays supported (attached, never reposted).
    if not has_accepted_review:
        history_blocker = _canonical_history_blocker(posting_state)
        if history_blocker is not None:
            blocked.append(history_blocker)

    # Pre-anchor business movement waits for the reviewed C3 backfill.
    if (
        destination is not None
        and destination.ownership == OWNERSHIP_BUSINESS
        and payment.received_on is not None
        and checkpoint is not None
        and checkpoint["is_checkpoint"]
        and checkpoint["closing_date"] is not None
        and payment.received_on < date.fromisoformat(checkpoint["closing_date"])
    ):
        blocked.append(PRE_ANCHOR)

    # Accepted affected-account period safety (M4-004 seam, reused not reinvented).
    reconciliations = []
    if destination is not None and payment.received_on is not None:
        for reconciliation in corrections._overlapping_reconciliations(
            [destination.pk], payment.received_on, payment.received_on, using
        ):
            reconciliations.append(
                {
                    "id": reconciliation.pk,
                    "account_id": reconciliation.account_id,
                    "period_start": reconciliation.period_start.isoformat(),
                    "period_end": reconciliation.period_end.isoformat(),
                    "status": reconciliation.status,
                }
            )
            if reconciliation.status == corrections.RECONCILIATION_LOCKED:
                blocked.append(LOCKED_PERIOD)

    source_identity = _review_source_identity(
        payment, canonical, purpose, posting_state, checkpoint, requests, using
    )
    # The signature covers every effect-determining fact *except* the posting
    # state, the standing funding purpose, and the raw destination identity.
    # Posting state and purpose are what the confirmation itself produces (the
    # posting, and completing a needs-review remainder into the purpose its own
    # supplied components state), and the raw destination identity contains the
    # chart link this command may itself create; the destination binding carries
    # every destination fact that was effect-determining at preview time. So an
    # exact replay after posting - or after this command's own deterministic
    # chart link - still recognizes the preview it was shown. A destination or
    # purpose that contradicts the previewed facts is refused live by the gates
    # and the freshness comparison below, never silently carried into the posting.
    signed_facts = _signed_subset(source_identity)
    return ReceiptReviewPlan(
        payment_id=payment.pk,
        components=canonical,
        source_identity=source_identity,
        signed_facts=signed_facts,
        signature=_signature(signed_facts),
        requests=requests,
        posting_state=posting_state,
        checkpoint=checkpoint,
        reconciliations=reconciliations,
        operational=operational,
        missing_facts=tuple(dict.fromkeys(missing)),
        blocked=tuple(dict.fromkeys(blocked)),
    )


def _refuse(plan):
    if plan.blocked:
        details = ", ".join(plan.blocked)
        raise ReceiptReviewBlocked(
            f"Receipt {plan.payment_id} cannot be reviewed and posted yet: {details}. "
            f"Nothing was posted.",
            missing_facts=plan.blocked,
        )
    if plan.missing_facts:
        details = ", ".join(plan.missing_facts)
        raise ReceiptReviewUnresolved(
            f"Receipt {plan.payment_id} stays unposted and Needs Review: {details}. "
            f"No component is inferred (OPEN M4-PAY-001).",
            missing_facts=plan.missing_facts,
        )


# --- Public read-only prepare -------------------------------------------------


def _existing_review(payment_id, using):
    return (
        ReceiptComponentReview.objects.using(using).filter(payment_id=payment_id).first()
    )


def _refuse_replaced_review(existing, canonical, plan):
    """An accepted review dominates: it is the durable record of what was
    reviewed. A newer command carrying different component amounts, or standing
    over receipt facts the accepted review no longer matches, is a conflict to
    be resolved by an explicit linked correction - never a re-review, and never
    re-litigated through the gates the accepted review already satisfied."""
    if canonical is None:
        return
    if _components_of(existing) != canonical:
        raise ReceiptReviewConflict(
            f"Receipt {existing.payment_id} already has an accepted component "
            f"review with different amounts. Reviewed posted facts are corrected "
            f"explicitly (core.ledger_corrections), never re-reviewed or edited.",
            missing_facts=(CHANGED_FACTS,),
        )
    if not _signature_covers_preview(existing.review_signature, existing, plan):
        raise ReceiptReviewConflict(
            f"Receipt {existing.payment_id} already has an accepted component "
            f"review ({existing.review_signature[:8]}) whose underlying receipt "
            f"facts no longer match the current receipt ({plan.signature[:8]}). "
            f"Post a linked correction against the history instead.",
            missing_facts=(CHANGED_FACTS,),
        )


def prepare_receipt_review(payment, components, *, using="default"):
    """Read-only prepare/validation of one explicit component review.

    Returns the ``ReceiptReviewPlan`` whose ``signature`` a guided confirmation
    must carry, or raises ``ReceiptReviewUnresolved`` / ``ReceiptReviewBlocked``
    naming every missing or gated fact. It performs no write of any kind."""
    fresh = _fresh_payment(payment, using)
    canonical = _canonical_components(components)
    existing = _existing_review(fresh.pk, using)
    plan = _build_plan(
        fresh, canonical, using=using, has_accepted_review=existing is not None
    )
    if existing is not None:
        _refuse_replaced_review(existing, canonical, plan)
    _refuse(plan)
    return plan


def receipt_review_status(payment, *, using="default"):
    """Read-only review/posting state of one receipt, for a queue that must show
    missing facts without raising. Never writes, never posts."""
    fresh = _fresh_payment(payment, using)
    review = ReceiptComponentReview.objects.using(using).filter(payment_id=fresh.pk).first()
    plan = _build_plan(
        fresh,
        review is not None and _components_of(review) or None,
        using=using,
        has_accepted_review=review is not None,
    )
    return {
        "payment_id": fresh.pk,
        "reviewed": review is not None,
        "review_id": review.pk if review is not None else None,
        "components": _components_of(review) if review is not None else None,
        "review_signature": review.review_signature if review is not None else None,
        "posted": plan.already_posted,
        "posting": plan.posting_state,
        "checkpoint": plan.checkpoint,
        "fund_purpose": plan.source_identity["fund_purpose"],
        "operational": plan.operational,
        "missing_facts": plan.missing_facts,
        "blocked": plan.blocked,
        "preview_lines": plan.preview_lines,
        "signature": plan.signature,
    }


def _components_of(review):
    if review is None:
        return None
    return {
        "service_cents": review.service_cents,
        "mileage_cents": review.mileage_cents,
        "reimbursement_cents": review.reimbursement_cents,
        "credit_cents": review.credit_cents,
        "advance_cents": review.advance_cents,
    }


# --- The atomic confirm/post command -----------------------------------------


def _is_review_identity_collision(exc):
    """True only when the refused write is the one-review-per-receipt uniqueness
    that a concurrent retry of the same confirmation would hit."""
    text = db_conflicts.error_chain_text(exc)
    return "unique" in text and "ledger_receipt_component_review.payment_id" in text


@dataclass(frozen=True)
class ReceiptReviewOutcome:
    """What one confirmation did. ``replayed=True`` means nothing new was
    reviewed, posted or impacted."""

    payment_id: int
    event_key: str
    revision: int
    status: str
    entry_id: int
    posting_record_id: int
    review_id: int
    review_signature: str
    components: dict
    posting_created: bool
    review_created: bool
    replayed: bool
    period_recheck: tuple


def _outcome(review, *, posting_created, review_created, replayed, period_recheck):
    return ReceiptReviewOutcome(
        payment_id=review.payment_id,
        event_key=review.event_key,
        revision=review.revision,
        status="posted",
        entry_id=review.entry_id,
        posting_record_id=review.posting_record_id,
        review_id=review.pk,
        review_signature=review.review_signature,
        components=_components_of(review),
        posting_created=posting_created,
        review_created=review_created,
        replayed=replayed,
        period_recheck=period_recheck,
    )


def confirm_receipt_review(
    payment,
    components,
    *,
    actor,
    reason,
    expected_signature,
    reviewed_on=None,
    note="",
    expected_source_identity=None,
    using="default",
):
    """Confirm one explicit receipt review and post it, atomically and once.

    ``expected_signature`` is the signature of the preview the owner was shown:
    it is required, because the confirmation must be bound to what was actually
    reviewed. Inside the write transaction the payment, its client, destination
    account and ledger link, standing funding purpose, posting state and opening
    checkpoint are all read fresh; if the recomputed plan no longer matches that
    signature the confirmation is refused before any chart row, review, journal,
    posting, evidence or period impact exists (the C0 lesson). ``expected_source_identity``
    additionally binds the destination account identity, exactly as the accepted
    cutover commands do: a previewed link is bound by its id, code and role, and
    only the deterministic initial link this command creates for a not-yet-linked
    business destination - exactly the chart code and derived role - is accepted
    as the command's own transition (C1a-F3). The durable review additionally
    stores the exact destination identity its own posting realized; a replay of
    that transition is valid only while the live destination still equals the
    recorded identity.

    The event key and revision are derived from the receipt identity by the
    posting adapter; a caller can never supply them. An identical repeat returns
    the same result with no second review, posting or period impact; changed
    reviewed facts under the same receipt identity are a conflict that needs an
    explicit correction.
    """
    if not isinstance(actor, str) or not actor.strip():
        raise ReceiptReviewInvalid("A receipt review needs an actor.")
    if not isinstance(reason, str) or not reason.strip():
        raise ReceiptReviewInvalid("A receipt review needs a reason.")
    if not isinstance(expected_signature, str) or len(expected_signature) != 64:
        raise ReceiptReviewInvalid(
            "confirm_receipt_review needs the 64-character signature of the "
            "preview that was reviewed."
        )
    if reviewed_on is not None and not isinstance(reviewed_on, date):
        raise ReceiptReviewInvalid("reviewed_on must be a date.")

    attempt = 1
    while True:
        try:
            with transaction.atomic(using=using):
                return _confirm_once(
                    payment,
                    components,
                    actor=actor.strip(),
                    reason=reason.strip(),
                    expected_signature=expected_signature,
                    reviewed_on=reviewed_on or timezone.localdate(),
                    note=(note or "").strip(),
                    expected_source_identity=expected_source_identity,
                    using=using,
                )
        except IntegrityError as exc:
            claimed = _is_review_identity_collision(exc) or db_conflicts.is_revision_identity_collision(exc)
            if not claimed:
                raise
            if attempt >= corrections.MAX_WRITE_ATTEMPTS:
                raise ReceiptReviewConflict(
                    f"Receipt {payment.pk} could not claim its single review and "
                    f"posting identity: competing confirmations kept colliding. "
                    f"Nothing was posted; re-read the current review and preview again."
                ) from exc
        except OperationalError as exc:
            if not db_conflicts.is_serialization_conflict(exc):
                raise
            if attempt >= corrections.MAX_WRITE_ATTEMPTS:
                raise ReceiptReviewConflict(
                    f"A competing change committed against receipt {payment.pk} "
                    f"while this review was running, and the database refused this "
                    f"stale write. Nothing was posted; preview again against the "
                    f"state that now stands."
                ) from exc
        attempt += 1


def _signature_covers_preview(previewed_signature, durable, current):
    """True when ``current``'s signature is exactly the previewed signature the
    caller presented, or the only difference is the previewed plan's own
    command-owned initial link being realized by this command's own posting
    (C1a-F3). ``durable`` is the accepted ``ReceiptComponentReview`` standing on
    this receipt, or ``None``. Any other movement - a link's id, code or role,
    an account id/ownership/type/currency change, source evidence, the
    components - makes the plan stale."""
    if previewed_signature == current.signature:
        return True
    if durable is None:
        return False
    # The one permitted movement, seen from the durable record: the accepted
    # preview bound no link (only this command's deterministic initial link),
    # and the live destination is exactly the identity this review's own
    # posting stood on - stored as ``destination_realized`` when the review was
    # created, and compared as a whole C0 destination identity (account facts
    # plus the realized link's id, code and role). The caller's signature must
    # be the one the durable review recorded, and every other signed fact must
    # be unchanged.
    previewed_binding = durable.source_identity.get("destination_binding")
    if previewed_binding is None or previewed_binding["link_mode"] != COMMAND_OWNED_LINK_MODE:
        return False
    if previewed_signature != durable.review_signature:
        return False
    realized = durable.source_identity.get("destination_realized")
    live_destination = current.source_identity.get("destination")
    if realized is None or live_destination != realized:
        return False
    residual = {
        key: value
        for key, value in current.signed_facts.items()
        if key != "destination_binding"
    }
    return _signature(residual) == _signature(
        {
            key: value
            for key, value in _signed_subset(durable.source_identity).items()
            if key != "destination_binding"
        }
    )


def _confirm_once(
    payment, components, *, actor, reason, expected_signature, reviewed_on, note,
    expected_source_identity, using,
):
    fresh = _fresh_payment(payment, using)
    canonical = _canonical_components(components)
    existing = _existing_review(fresh.pk, using)
    plan = _build_plan(
        fresh, canonical, using=using, has_accepted_review=existing is not None
    )
    if canonical is None:
        # A confirmation with no explicit component amounts is unresolved before
        # anything else: nothing is inferred (OPEN M4-PAY-001).
        _refuse(plan)

    # An accepted review dominates the confirmation, ahead of the gates: a
    # receipt that already stands reviewed is recognized, changed or superseded
    # - never re-reviewed, and never refused through a purpose gate or the
    # canonical-history gate its accepted review already satisfied.
    if existing is not None:
        _refuse_replaced_review(existing, canonical, plan)
        if plan.posting_state["current_revision"] != existing.revision:
            raise ReceiptReviewConflict(
                f"Receipt {fresh.pk} has been corrected to revision "
                f"{plan.posting_state['current_revision']} since its review at "
                f"revision {existing.revision}. Confirm against the current chain.",
                missing_facts=(SUPERSEDED_REVIEW,),
            )
        if not _signature_covers_preview(expected_signature, existing, plan):
            raise ReceiptReviewConflict(
                f"The receipt facts behind payment {fresh.pk} changed after the "
                f"review was previewed. Nothing was posted or reviewed; preview "
                f"again against the current receipt.",
                missing_facts=(STALE_PLAN,),
            )
        return _outcome(
            existing, posting_created=False, review_created=False, replayed=True,
            period_recheck=(),
        )

    # Execution freshness: with no accepted review standing, the plan the owner
    # was shown must still be the plan exactly (the C0 lesson), ahead of every
    # gate refusal. The command-owned initial link only ever moves between a
    # preview and a confirmation through this command's own posting, which the
    # accepted-review branch above recognizes from the durable record; a link
    # that changed by anyone else before this confirm makes the plan stale.
    if expected_signature != plan.signature:
        raise ReceiptReviewConflict(
            f"The receipt facts behind payment {fresh.pk} changed after the review "
            f"was previewed. Nothing was posted or reviewed; preview again against "
            f"the current receipt.",
            missing_facts=(STALE_PLAN,),
        )
    if not plan.ok:
        _refuse(plan)
    if expected_source_identity is not None:
        actual = ledger_cutover._source_identity(fresh.destination_account, using=using)
        # Both sides are compared as destination *bindings* (C1a-F3): the one
        # deterministic initial link this command creates itself is not a changed
        # fact, while any movement of the account's facts or of a previewed
        # link's id, code or role is refused here, ahead of any chart row,
        # review, journal, posting or impact write.
        if not _destination_bindings_match(
            _bound_destination_identity(expected_source_identity),
            _bound_destination_identity(actual),
        ):
            raise ReceiptReviewConflict(
                f"The destination account facts behind receipt {fresh.pk} changed "
                f"after the review was previewed. Nothing was posted; preview again "
                f"against the current account.",
                missing_facts=(STALE_PLAN,),
            )

    # Resolve the exact posting effect through the same adapter code that posts.
    lines = lm.receipt_lines_from_requests(
        plan.requests, destination=fresh.destination_account, using=using
    )
    planned_snapshot = posting._canonical_snapshot(
        fresh.currency, fresh.received_on, JOURNAL_ENTRY_NORMAL, lines
    )

    derived = plan.posting_state["derived"]
    posting_created = False
    if derived is not None:
        if derived["fact_snapshot"] != planned_snapshot:
            raise ReceiptReviewConflict(
                f"Receipt {fresh.pk} is already posted as {derived['event_key']} "
                f"rev{derived['revision']} with different posting facts. Post a "
                f"linked correction instead of re-reviewing it under the same "
                f"receipt identity.",
                missing_facts=(CHANGED_FACTS,),
            )
        event_key = derived["event_key"]
        revision = derived["revision"]
        entry_id = derived["entry_id"]
        posting_record_id = PostingRecord.objects.using(using).filter(
            event_key=event_key, revision=revision
        ).values_list("id", flat=True).first()
    else:
        result = lm.post_receipt(
            payment=fresh,
            service_cents=canonical["service_cents"],
            mileage_cents=canonical["mileage_cents"],
            reimbursement_cents=canonical["reimbursement_cents"],
            credit_cents=canonical["credit_cents"],
            advance_cents=canonical["advance_cents"],
            actor=actor,
            reason=reason,
        )
        posting_created = result.created
        event_key = result.event_key
        revision = result.revision
        entry_id = result.entry_id
        posting_record_id = result.posting_record_id

    # Complete the standing funding purpose only from facts this confirmation
    # genuinely supplies, through the accepted M3 classification operation. A
    # conflicting purpose was refused above; it is never overwritten.
    purpose = plan.source_identity["fund_purpose"]
    if canonical["credit_cents"] and purpose in (None, FUND_PURPOSE_NEEDS_REVIEW):
        funds.classify_funds(
            fresh, FUND_PURPOSE_ACCIDENTAL_CREDIT,
            reviewed_on=reviewed_on, note=reason, actor=actor,
        )
    elif canonical["advance_cents"] and purpose in (None, FUND_PURPOSE_NEEDS_REVIEW):
        funds.classify_funds(
            fresh, FUND_PURPOSE_SERVICE_ADVANCE,
            reviewed_on=reviewed_on, note=reason, actor=actor,
        )

    # The durable record also stores the exact destination identity this
    # posting stood on - read fresh after the chart ran and this command's own
    # initial link (if any) exists - so a later replay of the command-owned
    # transition is compared against what was actually realized, never against
    # a re-derived guess (C1a-F3).
    stored_source_identity = dict(plan.source_identity)
    if fresh.destination_account_id is not None:
        stored_source_identity["destination_realized"] = ledger_cutover._source_identity(
            fresh.destination_account, using=using
        )

    review = ReceiptComponentReview.objects.using(using).create(
        payment=fresh,
        client_id=fresh.client_id,
        receipt_amount_cents=fresh.amount_cents,
        currency=fresh.currency,
        received_on=fresh.received_on,
        destination_account_id=fresh.destination_account_id,
        service_cents=canonical["service_cents"],
        mileage_cents=canonical["mileage_cents"],
        reimbursement_cents=canonical["reimbursement_cents"],
        credit_cents=canonical["credit_cents"],
        advance_cents=canonical["advance_cents"],
        source_identity=stored_source_identity,
        review_signature=plan.signature,
        event_key=event_key,
        revision=revision,
        posting_record_id=posting_record_id,
        entry_id=entry_id,
        reviewed_by=actor,
        reviewed_on=reviewed_on,
        note=note,
    )

    # Accepted period safety: a locked range could not have got this far, a
    # reconciled range moves to Needs Recheck with its prior review retained, and
    # the affected account/date range is recorded through the accepted seam.
    period_recheck = ()
    if plan.reconciliations:
        rows = [
            row
            for row in corrections.StatementReconciliation.objects.using(using).filter(
                pk__in=[r["id"] for r in plan.reconciliations]
            )
        ]
        corrections._mark_recheck(rows, using)
        period_recheck = tuple(
            (row.pk, row.status) for row in rows if row.status == corrections.RECONCILIATION_NEEDS_RECHECK
        )
        corrections._record_impact(
            event_key,
            revision,
            RECEIPT_REVIEW_STRATEGY,
            actor,
            reason,
            sorted({request["code"] for request in plan.requests}),
            fresh.received_on,
            fresh.received_on,
            using,
        )

    return _outcome(
        review,
        posting_created=posting_created,
        review_created=True,
        replayed=False,
        period_recheck=period_recheck,
    )
