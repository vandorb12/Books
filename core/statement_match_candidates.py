"""M6-003 (first slice): read-only existing-event candidates for one movement.

One entry point, no UI, no writes, no endpoints, no migrations, no transfers,
no generic journal tools:

``find_existing_candidates(movement_id)``
    Read one registered ``StatementMovement`` and return every *existing*
    recorded economic event that could be this movement, as an ordered list of
    immutable typed candidate facts. Nothing is created, edited, linked,
    registered or posted, and no reading is staged: a candidate is what the
    owner reviews, and the confirmation decision (a later M6-003 slice, through
    ``posting.link_evidence``) is what acts.

What a candidate is
-------------------
One entry per real source event and ordinary service record — a posted receipt
(``ClientPayment``), a historical backfill source (``HistoricalBatchItem``), a
reviewed expense charge (``ExpenseReview`` with its latest
``ExpenseCorrection``), or a vendor refund (``ExpenseRefund``) — never a
synthetic pseudo-event invented from a description. Each entry carries the
exact source identity, the account it names, the gross signed cents under that
account's own balance convention, the currency, the recorded dates, the
optional ``event_key``/``revision`` posting identity, the full posting lineage
(every revision, its status, entry and evidence refs), and an actionable reason
whenever the source is unposted, incompatible or ambiguous.

Corroboration, not duplication
------------------------------
Two source identities can name the *same* economic event (a backfilled
historical receipt is also a live ``ClientPayment`` under the same
``evt-receipt-<pk>``). Candidates are deduplicated by that stable event key
alone, never by the facts recorded beside it: one event gets one entry, and
the second identity is recorded as corroboration inside its lineage. When two
identities of one event disagree about its gross, currency, account or
direction, the disagreement is preserved as a conflict on that single entry —
a source the owner has not yet reconciled is never offered as two selectable
rows. One event is never listed twice, and nothing here claims a settlement
side for a second register movement.

Which sources are read at all
-----------------------------
Only a source that could plausibly be this movement is a candidate: its
recorded gross equals the movement's cents exactly, or one of its own recorded
dates equals the statement date (the economic date, a bank-posted date, a
payment notice date, a capture date, or a correction's effective date). The
same rule shortlists the SQL reads where the shape allows it. There is no
numeric date window, no tolerance and no score, so an unrelated older record
that matches neither the amount nor the statement date is simply not returned
for this movement. A date difference on an otherwise relevant source stays a
review note, because institution-specific windows are still OPEN.

Signs
-----
A candidate is compared against the movement's own convention (``core.
statement_register``): change in funds held for checking/savings/other, change
in the amount owed for a card. An expense charge raises what a card account
owes and lowers funds held in a cash account; a receipt or a vendor refund
lowers what a card owes and raises funds held in a cash account. The candidate
states the signed cents it expects, so an opposite-sign movement is reported as
a direction conflict rather than reinterpreted.

Confirmed-compatible means agreement, not a match
-------------------------------------------------
Account, USD currency, gross cents and balance direction must all agree, the
source's current posting must be a real ``posted`` revision, and nothing about
the source itself may still be unresolved (no open review blocker such as a
duplicate flag or a refund that touches issued billing). A real posted revision
behind the source does not settle an open fact about the source: a pending,
reversed or duplicate-flagged receipt — or a backfilled source whose receipt
behind it carries one of those — keeps its posting lineage visible and is still
never presented as a match. Then ``compatible`` is true — but several
candidates can be genuinely compatible at once, each flagged ``ambiguous`` with
the same actionable "choose one deliberately" note, and the informational
notes each source carries stay separate from that ambiguity. Nothing is ever
ranked, auto-selected, or linked here.

Hard conflicts and review blockers
----------------------------------
Account, currency, gross and direction disagreements are hard conflicts: a
gross, currency or source disagreement is not correctable through the expense
correction path (M5_M6_HANDOFF §5), so it stays in Needs Review. Pending or
unposted sources — a pending receipt, a receipt with no destination account
(LOCKED M3-DEST-001), an unreviewed capture — are surfaced as review blockers
and never treated as posted. An explicit no-business-posting decision is
flagged as personal-only activity, not a business event (rule 8) while it is
the current recorded basis; a later audited correction that posts the movement
replaces that decision, and the original no-post review is then preserved
history inside the lineage and a note, not a blocker on the current posting. A
source whose current basis now funds a different account is kept visible as the
conflicting history it is.

Still open (deliberately not decided in this slice)
---------------------------------------------------
Institution-specific candidate date windows and any date-window tolerance
(M6_ROADMAP: draft until sanitized real CSV samples are reviewed): relevance is
exact amount or an exactly equal recorded date, and any other date difference
on a relevant source is reported as a note, never as a conflict or a score.
Transfer and paired-movement resolution, duplicate-candidate scoring, the
durable movement↔event claim that stops two register movements claiming one
settlement side, period-lock and checkpoint checks, and confirmation itself all
belong to later slices.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from django.db.models import Q

from . import ledger_mapping
from .expense_refunds import refund_capacity
from .models import (
    ACCOUNT_TYPE_CREDIT_CARD,
    CLIENT_PAYMENT_PENDING,
    CLIENT_PAYMENT_REVERSED,
    CURRENCY_USD,
    EXPENSE_REVIEW_NEEDS_REVIEW,
    POSTING_STATUS_NO_POST,
    POSTING_STATUS_POSTED,
    ClientPayment,
    ExpenseCapture,
    ExpenseCorrection,
    ExpenseReview,
    ExpenseRefund,
    HistoricalBatchItem,
    PostingRecord,
    StatementMovement,
)

#: Candidate kinds: one per real source record family.
KIND_HISTORICAL_RECEIPT = "historical_receipt"
KIND_CLIENT_PAYMENT = "client_payment"
KIND_EXPENSE_CHARGE = "expense_charge"
KIND_VENDOR_REFUND = "vendor_refund"

#: Balance direction, in the movement's own convention.
DIRECTION_INCREASE = "increase"
DIRECTION_DECREASE = "decrease"

#: A source with no posting chain at all. ``posted`` and ``no_post`` come
#: straight from ``PostingRecord.status``.
POSTING_UNPOSTED = "unposted"

#: Money spent from the account, versus money that landed in it.
FLOW_SPEND = "spend"
FLOW_RECEIVE = "receive"


class ExistingCandidateError(Exception):
    """A candidate read could not be performed."""


class MovementNotFoundError(ExistingCandidateError):
    """No register movement has that id, so there is nothing to read candidates for."""


@dataclass(frozen=True)
class MatchCandidate:
    """One existing event, exactly as recorded, judged against one movement."""

    kind: str
    source_id: int
    source_label: str
    account_id: int | None
    currency: str
    gross_cents: int
    signed_cents: int
    direction: str
    economic_date: date | None
    recorded_statement_date: date | None
    match_date: date | None
    event_key: str | None
    revision: int | None
    revisions: tuple[int, ...]
    posting_status: str
    lineage: dict
    compatible: bool
    ambiguous: bool
    conflicts: tuple[str, ...]
    blockers: tuple[str, ...]
    notes: tuple[str, ...]


def find_existing_candidates(movement_id) -> list[MatchCandidate]:
    """Return every existing recorded event that could be this movement.

    Read-only: account-scoped selects only, no writes, no staging, no
    confirmation. The list is ordered by recorded economic date, then kind,
    then source id — a stable reviewable order that ranks nothing.
    """
    movement = (
        StatementMovement.objects.select_related("account", "original_row")
        .filter(pk=movement_id)
        .first()
    )
    if movement is None:
        raise MovementNotFoundError(f"No statement movement with id {movement_id!r}.")

    sources = (
        _historical_sources(movement)
        + _receipt_sources(movement)
        + _expense_sources(movement)
        + _refund_sources(movement)
    )
    # Relevance shortlist, applied to every family the same way: the exact gross
    # or one of the source's own recorded dates equal to the statement date. No
    # window, no tolerance, no score.
    sources = [source for source in sources if _is_relevant(movement, source)]
    chains = _posting_chains({s["event_key"] for s in sources if s["event_key"]})
    evaluated = [
        _evaluate(movement, source, chains.get(source["event_key"], ()))
        for source in sources
    ]
    merged = _merge_corroborating(evaluated)
    for candidate in merged:
        # Selectable for review only when the recorded facts agree, the event is
        # really posted, and nothing about the source itself is still unresolved:
        # a blocker such as an open duplicate flag or a refund that touches issued
        # billing keeps the candidate visible but never presents it as a match,
        # and a real posted revision behind such a source does not settle the open
        # fact about the source itself.
        candidate["compatible"] = (
            not candidate["conflicts"]
            and not candidate["blockers"]
            and not candidate["review_open"]
            and candidate["posting_status"] == POSTING_STATUS_POSTED
        )

    compatible = [c for c in merged if c["compatible"]]
    for candidate in compatible:
        candidate["ambiguous"] = len(compatible) > 1
        if len(compatible) > 1:
            # Ambiguity is a fact about the set, not a defect in one source: it is
            # carried by the flag and a review note, never by a score or a pick.
            candidate["notes"].append(
                f"{len(compatible)} distinct recorded events agree with this movement "
                f"exactly: choose one deliberately, because nothing here matches "
                f"automatically."
            )
    candidates = []
    for candidate in merged:
        # The review messages are handed out as immutable tuples, matching the
        # frozen candidate itself. The shortlist dates and the source's own
        # unresolved marker are inputs to this read, not review output: every
        # fact the owner needs is already in the lineage.
        candidate.pop("known_dates", None)
        candidate.pop("review_open", None)
        candidate["conflicts"] = tuple(candidate["conflicts"])
        candidate["blockers"] = tuple(candidate["blockers"])
        candidate["notes"] = tuple(candidate["notes"])
        candidates.append(MatchCandidate(**candidate))
    return sorted(
        candidates,
        key=lambda c: (c.match_date or date.max, c.kind, c.source_id),
    )


# --- account-scoped source reads ---------------------------------------------

def _movement_cents(movement):
    """The unsigned gross this movement's row records, in exact cents."""
    return abs(movement.amount_cents)


def _is_relevant(movement, source):
    """Could this recorded source plausibly be this movement?

    Its gross must equal the movement's cents exactly, or one of the source's
    own recorded dates must equal the statement date. Nothing else qualifies:
    no numeric window, no tolerance, no score, so an unrelated older record on
    the same account is not a candidate for this movement.
    """
    if source["gross_cents"] == _movement_cents(movement):
        return True
    return movement.statement_date in source["known_dates"]


def _dates(*values):
    """The recorded dates one source itself carries, for the relevance read."""
    return tuple(value for value in values if value is not None)


def _payment_relevance_q(movement):
    """SQL shortlist for a receipt: exact gross, or a received, bank-posted or
    payment-notice date equal to the statement date."""
    amount = _movement_cents(movement)
    statement_date = movement.statement_date
    return (
        Q(amount_cents=amount)
        | Q(received_on=statement_date)
        | Q(bank_posted_on=statement_date)
        | Q(notice_date=statement_date)
    )


def _historical_sources(movement):
    """Backfilled historical receipts whose money landed in this account."""
    account = movement.account
    amount = _movement_cents(movement)
    statement_date = movement.statement_date
    items = (
        HistoricalBatchItem.objects
        .select_related("batch", "payment", "payment__destination_account",
                       "payment__client", "entry", "bridge_entry")
        .filter(
            Q(payment__destination_account_id=account.pk)
            & (
                Q(payment__amount_cents=amount)
                | Q(amount_cents=amount)
                | Q(economic_date=statement_date)
                | Q(payment__notice_date=statement_date)
                | Q(payment__received_on=statement_date)
                | Q(payment__bank_posted_on=statement_date)
            )
        )
        .order_by("economic_date", "pk")
    )
    sources = []
    for item in items:
        payment = item.payment
        blockers = []
        if payment.status == CLIENT_PAYMENT_REVERSED:
            blockers.append(
                "The receipt behind this historical source was reversed: the original "
                "is retained, but the money did not stay in this account."
            )
        if payment.needs_review:
            blockers.append(
                "The receipt behind this historical source carries an open duplicate "
                "review flag: confirm which receipt the movement is before any "
                "evidence is attached."
            )
        if payment.destination_account_id != item.batch.account_id:
            blockers.append(
                f"The batch was reviewed against account {item.batch.account_id} while "
                f"the receipt landed in account {payment.destination_account_id}: the "
                f"historical source disagrees about which account moved."
            )
        sources.append(_source(
            kind=KIND_HISTORICAL_RECEIPT, source_id=item.pk,
            source_label=f"Historical backfill item {item.pk} (batch {item.batch.batch_key})",
            account_id=payment.destination_account_id, currency=payment.currency,
            gross_cents=item.amount_cents, flow=FLOW_RECEIVE,
            account_type=account.account_type, economic_date=item.economic_date,
            event_key=item.event_key,
            known_dates=_dates(item.economic_date, payment.notice_date,
                               payment.received_on, payment.bank_posted_on),
            lineage={
                "batch_key": item.batch.batch_key,
                "batch_anchor": {
                    "date": _iso(item.batch.anchor_date),
                    "balance_cents": item.batch.anchor_balance_cents,
                    "revision": item.batch.anchor_revision,
                },
                "payment_id": payment.pk,
                "payment_request_id": payment.request_id,
                "payment_status": payment.status,
                "payment_needs_review": payment.needs_review,
                "payment_duplicate_of": payment.duplicate_of_id,
                "received_on": _iso(payment.received_on),
                "bank_posted_on": _iso(payment.bank_posted_on),
                "entry_id": item.entry_id,
                "bridge_entry_id": item.bridge_entry_id,
            },
            blockers=blockers,
            notes=[
                "Historical source: its posting is balanced against the batch's "
                "balance-only opening bridge, which stays part of this lineage."
            ] if item.bridge_entry_id else [],
        ))
    return sources


def _receipt_sources(movement):
    """Live client receipts recorded against this account, plus pending ones
    whose destination is still unchosen (surfaced as blockers, never as posted)."""
    account = movement.account
    payments = (
        ClientPayment.objects
        .select_related("destination_account", "client")
        .filter(Q(destination_account_id=account.pk) & _payment_relevance_q(movement))
        .order_by("received_on", "pk")
    )
    sources = []
    for payment in payments:
        blockers = []
        if payment.status == CLIENT_PAYMENT_PENDING:
            blockers.append(
                "This receipt is pending: evidence is recorded but the funds are not "
                "confirmed as received (DEC-M3-EVIDENCE-001), so it is not a posted "
                "event and cannot be matched yet."
            )
        elif payment.status == CLIENT_PAYMENT_REVERSED:
            blockers.append(
                "This receipt was reversed: the original row is retained, but the "
                "money did not stay in this account."
            )
        if payment.needs_review:
            blockers.append(
                "This receipt carries an open duplicate review flag: confirm which "
                "receipt the movement is before any evidence is attached."
            )
        if payment.status == CLIENT_PAYMENT_PENDING and payment.received_on is None:
            blockers.append(
                "No owner-confirmed received date is recorded yet, so this source has "
                "no economic date to match."
            )
        sources.append(_source(
            kind=KIND_CLIENT_PAYMENT, source_id=payment.pk,
            source_label=f"Client payment {payment.pk} ({payment.client.name})",
            account_id=payment.destination_account_id, currency=payment.currency,
            gross_cents=payment.amount_cents, flow=FLOW_RECEIVE,
            account_type=account.account_type, economic_date=payment.received_on,
            recorded_statement_date=payment.bank_posted_on,
            event_key=ledger_mapping.derived_receipt_event_key(payment.pk),
            known_dates=_dates(payment.notice_date, payment.received_on,
                               payment.bank_posted_on),
            lineage={
                "request_id": payment.request_id,
                "client": payment.client.name,
                "status": payment.status,
                "needs_review": payment.needs_review,
                "duplicate_of": payment.duplicate_of_id,
                "notice_date": _iso(payment.notice_date),
                "received_on": _iso(payment.received_on),
                "bank_posted_on": _iso(payment.bank_posted_on),
                "destination_account": payment.destination_account.name,
                "consumed_cents": payment.consumed_cents,
                "reserved_cents": payment.reserved_cents,
                "reference": payment.reference,
            },
            blockers=blockers,
            notes=(
                ["A payment notice alone is not received funds: the received date is "
                 "the economic date, and a later bank-posted date is used for the "
                 "statement side."]
                if payment.bank_posted_on else []
            ),
        ))

    # A pending receipt with no destination has no register side to be scoped to.
    # It is still a blocker the owner must clear before this movement can match it.
    unscoped = (
        ClientPayment.objects
        .select_related("client")
        .filter(Q(status=CLIENT_PAYMENT_PENDING, destination_account__isnull=True)
                & _payment_relevance_q(movement))
        .order_by("recorded_at", "pk")
    )
    for payment in unscoped:
        sources.append(_source(
            kind=KIND_CLIENT_PAYMENT, source_id=payment.pk,
            source_label=f"Client payment {payment.pk} ({payment.client.name}, no destination yet)",
            account_id=None, currency=payment.currency,
            gross_cents=payment.amount_cents, flow=FLOW_RECEIVE,
            account_type=account.account_type, economic_date=payment.received_on,
            event_key=ledger_mapping.derived_receipt_event_key(payment.pk),
            known_dates=_dates(payment.notice_date, payment.received_on,
                               payment.bank_posted_on),
            lineage={
                "request_id": payment.request_id,
                "client": payment.client.name,
                "status": payment.status,
                "needs_review": payment.needs_review,
                "duplicate_of": payment.duplicate_of_id,
                "notice_date": _iso(payment.notice_date),
                "received_on": _iso(payment.received_on),
                "bank_posted_on": _iso(payment.bank_posted_on),
                "destination_account": None,
            },
            blockers=[
                "No destination account is chosen yet (LOCKED M3-DEST-001): this "
                "receipt has no register side, so it cannot be confirmed as this "
                "account's movement. Confirm the receiving account first.",
                "This receipt is pending: evidence is recorded but the funds are not "
                "confirmed as received (DEC-M3-EVIDENCE-001), so it is not a posted "
                "event and cannot be matched yet.",
            ],
            notes=[
                f"Shown against this account only as the shape it would take here "
                f"({_amount(payment.amount_cents)} on a {account.account_type} "
                f"account); the account itself is unconfirmed."
            ],
        ))
    return sources


def _expense_sources(movement):
    """Reviewed expense charges whose recorded funding — original or corrected —
    names this account, read through the accepted current-basis service."""
    account = movement.account
    amount = _movement_cents(movement)
    statement_date = movement.statement_date
    # SQL shortlist: the original capture facts, or a correction of this account's
    # own funding that carries the movement's amount or takes effect on the
    # statement date. A corrected charge is relevant from its original *and* its
    # current recorded facts.
    corrected_here = ExpenseCorrection.objects.filter(
        Q(funding_account_id=account.pk)
        & (Q(amount_cents=amount) | Q(effective_date=statement_date))
    ).values("review_id")
    reviews = (
        ExpenseReview.objects
        .select_related("capture", "posting_record", "funding_account", "expense_ledger")
        .filter((Q(funding_account_id=account.pk)
                 | Q(expense_corrections__funding_account_id=account.pk))
                & (Q(capture__amount_cents=amount)
                   | Q(capture__capture_date=statement_date)
                   | Q(pk__in=corrected_here)))
        .distinct()
        .order_by("capture_id")
    )
    sources = []
    for review in reviews:
        capacity = refund_capacity(review.capture_id)  # read-only current basis
        capture = review.capture
        basis_account = capacity["funding_account"]
        basis_is_correction = isinstance(capacity["basis"], ExpenseCorrection)
        basis_posted = (
            capacity["posting"] is not None
            and capacity["posting"].status == POSTING_STATUS_POSTED
        )
        refunds = capacity["refunds"]
        blockers = []
        notes = []
        if basis_account.pk != account.pk:
            blockers.append(
                f"The current recorded basis funds this purchase on "
                f"'{basis_account.name}' (account {basis_account.pk}), not on "
                f"'{account.name}': this account only appears in an earlier revision, "
                f"so the movement cannot be matched to the current posting. Review the "
                f"funding history."
            )
        if review.no_business_posting:
            if basis_is_correction and basis_posted:
                # The audited correction is the current recorded basis and posts the
                # movement this account is asking about. The original no-post review is
                # preserved history inside the lineage, not a blocker on that posting.
                notes.append(
                    "The original review was an audited no-business-posting decision; "
                    "the later audited correction is the current recorded basis and "
                    "posts this movement, so the original decision stays visible as "
                    "history instead of blocking the current posting."
                )
            else:
                blockers.append(
                    "This purchase is an audited no-business-posting decision (personal "
                    "use of personal funds): the ledger records no lines for it, so a "
                    "statement row here is personal-only activity, not a business event."
                )
        if any(refund.billing_review_required for refund in refunds):
            blockers.append(
                "A recorded refund against this purchase touches already-issued client "
                "billing and stays in Needs Review: confirm that review before treating "
                "the charge as settled."
            )
        sources.append(_source(
            kind=KIND_EXPENSE_CHARGE, source_id=capture.pk,
            source_label=f"Expense capture {capture.pk} ({capture.vendor or capture.description})",
            account_id=basis_account.pk, currency=review.currency,
            gross_cents=capacity["amount_cents"], flow=FLOW_SPEND,
            account_type=account.account_type, economic_date=capture.capture_date,
            event_key=capture.derived_event_key,
            known_dates=_dates(capture.capture_date, capacity["effective_date"]),
            lineage={
                "capture_pk": capture.pk,
                "capture_token": capture.capture_token,
                "capture_date": _iso(capture.capture_date),
                "capture_amount_cents": review.capture_amount_cents,
                "vendor": capture.vendor,
                "description": capture.description,
                "business_purpose": capture.business_purpose,
                "review_pk": review.pk,
                "reviewed_classification": review.classification,
                "reviewed_split": [review.business_cents, review.personal_cents],
                "reviewed_funding_account_id": review.funding_account_id,
                "reviewed_no_business_posting": review.no_business_posting,
                "current_basis": "correction" if basis_is_correction else "review",
                "current_classification": capacity["basis"].classification,
                "current_split": [capacity["business_cents"], capacity["personal_cents"]],
                "current_funding_account_id": basis_account.pk,
                "current_funding_ownership": capacity["funding_ownership"],
                "effective_date": _iso(capacity["effective_date"]),
                "correction_request_id": (
                    str(capacity["basis"].request_id) if basis_is_correction else None
                ),
                "expense_ledger_code": (
                    capacity["expense_ledger"].code if capacity["expense_ledger"] else None
                ),
                "linked_purchase_id": capture.linked_purchase_id,
                "refunds": [
                    {
                        "request_id": str(refund.request_id),
                        "amount_cents": refund.amount_cents,
                        "business_cents": refund.business_cents,
                        "personal_cents": refund.personal_cents,
                        "received_on": _iso(refund.received_on),
                        "destination_account_id": refund.destination_account_id,
                        "billing_review_required": refund.billing_review_required,
                    }
                    for refund in refunds
                ],
            },
            blockers=blockers,
            notes=notes + (
                [
                    "The original capture date and amount are preserved source facts; the "
                    "correction only adds a later revision under the same event key."
                ] if basis_is_correction else []
            ),
        ))

    for capture in (
        ExpenseCapture.objects
        .filter(Q(funding_account_id=account.pk,
                  review_status=EXPENSE_REVIEW_NEEDS_REVIEW)
                & (Q(amount_cents=amount) | Q(capture_date=statement_date)))
        .order_by("capture_date", "pk")
    ):
        sources.append(_source(
            kind=KIND_EXPENSE_CHARGE, source_id=capture.pk,
            source_label=f"Unreviewed expense capture {capture.pk} ({capture.vendor or capture.description})",
            account_id=capture.funding_account_id, currency=capture.currency,
            gross_cents=capture.amount_cents, flow=FLOW_SPEND,
            account_type=account.account_type, economic_date=capture.capture_date,
            event_key=capture.derived_event_key,
            known_dates=_dates(capture.capture_date),
            lineage={
                "capture_pk": capture.pk,
                "capture_token": capture.capture_token,
                "capture_date": _iso(capture.capture_date),
                "capture_amount_cents": capture.amount_cents,
                "vendor": capture.vendor,
                "description": capture.description,
                "review_status": capture.review_status,
                "linked_purchase_id": capture.linked_purchase_id,
            },
            blockers=[
                "This capture has no owner review yet: nothing is posted for it, so "
                "there is no event revision to attach statement evidence to. Review and "
                "post the purchase first (M5_M6_HANDOFF §6)."
            ],
        ))
    return sources


def _refund_sources(movement):
    """Recorded vendor refunds whose money actually landed in this account."""
    account = movement.account
    amount = _movement_cents(movement)
    refunds = (
        ExpenseRefund.objects
        .select_related("review__capture", "destination_account", "posting_record",
                       "original_posting")
        .filter(Q(destination_account_id=account.pk)
                & (Q(amount_cents=amount) | Q(received_on=movement.statement_date)))
        .order_by("received_on", "pk")
    )
    sources = []
    for refund in refunds:
        blockers = []
        if refund.billing_review_required:
            blockers.append(
                "This refund touches already-issued client billing: it stays in Needs "
                "Review and never silently adjusts issued billing (M5-004)."
            )
        sources.append(_source(
            kind=KIND_VENDOR_REFUND, source_id=refund.pk,
            source_label=f"Vendor refund {refund.request_id} on capture {refund.review.capture_id}",
            account_id=refund.destination_account_id, currency=refund.currency,
            gross_cents=refund.amount_cents, flow=FLOW_RECEIVE,
            account_type=account.account_type, economic_date=refund.received_on,
            event_key=refund.posting_record.event_key,
            known_dates=_dates(refund.received_on),
            lineage={
                "request_id": str(refund.request_id),
                "review_pk": refund.review_id,
                "capture_pk": refund.review.capture_id,
                "charge_event_key": refund.review.capture.derived_event_key,
                "original_posting": {
                    "event_key": refund.original_posting.event_key,
                    "revision": refund.original_posting.revision,
                },
                "destination_account": refund.destination_account.name,
                "refund_split": [refund.business_cents, refund.personal_cents],
                "billing_review_required": refund.billing_review_required,
                "evidence": refund.evidence,
                "actor": refund.actor,
                "reason": refund.reason,
            },
            blockers=blockers,
            notes=[
                "A refund is its own economic event with its own posting identity; it "
                "reduces what this account owes or raises the funds it holds, and it "
                "never reopens the charge it offsets."
            ],
        ))
    return sources


# --- posting lineage ----------------------------------------------------------

def _posting_chains(event_keys):
    """Every posting revision for these event identities, in one read."""
    chains: dict[str, list[PostingRecord]] = {}
    if not event_keys:
        return chains
    records = PostingRecord.objects.filter(
        event_key__in=event_keys).order_by("event_key", "revision")
    for record in records:
        chains.setdefault(record.event_key, []).append(record)
    return chains


# --- candidate assembly ------------------------------------------------------

def _source(*, kind, source_id, source_label, account_id, currency, gross_cents,
            flow, account_type, economic_date, event_key, lineage, known_dates=(),
            recorded_statement_date=None, blockers=(), notes=()):
    direction = _balance_direction(account_type, flow)
    blockers = list(blockers)
    return {
        "kind": kind,
        "source_id": source_id,
        "source_label": source_label,
        "account_id": account_id,
        "currency": currency,
        "gross_cents": gross_cents,
        "signed_cents": gross_cents if direction == DIRECTION_INCREASE else -gross_cents,
        "direction": direction,
        "economic_date": economic_date,
        "recorded_statement_date": recorded_statement_date,
        "match_date": recorded_statement_date or economic_date,
        "known_dates": _dates(*known_dates),
        "event_key": event_key,
        "lineage": dict(lineage),
        # An unresolved fact about the source itself, kept as a fact rather than
        # inferred from the review wording: a real posted revision elsewhere on the
        # same event never settles it, and it must never become selectable.
        "review_open": bool(blockers),
        "compatible": False,
        "ambiguous": False,
        "conflicts": [],
        "blockers": blockers,
        "notes": list(notes),
    }


def _balance_direction(account_type, flow):
    """The direction this event would register under this account's own convention."""
    owed = account_type == ACCOUNT_TYPE_CREDIT_CARD
    if flow == FLOW_SPEND:
        return DIRECTION_INCREASE if owed else DIRECTION_DECREASE
    return DIRECTION_DECREASE if owed else DIRECTION_INCREASE


def _evaluate(movement, source, chain):
    account = movement.account
    current = chain[-1] if chain else None
    posting_status = current.status if current is not None else POSTING_UNPOSTED
    conflicts: list[str] = []
    blockers = list(source["blockers"])
    notes = list(source["notes"])

    if source["account_id"] is None:
        conflicts.append(
            "The recorded source has no account confirmed yet, so its register side "
            "cannot be checked against this account."
        )
    elif source["account_id"] != account.pk:
        conflicts.append(
            f"The recorded source names account {source['account_id']}, not this "
            f"movement's account {account.pk}."
        )
    if source["currency"] != CURRENCY_USD or movement.currency != CURRENCY_USD:
        conflicts.append(
            f"Currency disagrees: the movement is {movement.currency} and the recorded "
            f"source is {source['currency']}. v1 statements are USD only, and a "
            f"currency disagreement is not correctable (M5_M6_HANDOFF §5)."
        )
    if movement.amount_cents == 0:
        conflicts.append(
            "This movement records no balance change, and no recorded source of this "
            "account has a zero gross amount: nothing here can be its event."
        )
    else:
        if abs(movement.amount_cents) != source["gross_cents"]:
            conflicts.append(
                f"Gross amount disagrees: the statement shows "
                f"{_amount(abs(movement.amount_cents))} and the recorded source is "
                f"{_amount(source['gross_cents'])}. A gross disagreement is not "
                f"correctable through the expense correction path: it stays in Needs "
                f"Review."
            )
        movement_direction = (
            DIRECTION_INCREASE if movement.amount_cents > 0 else DIRECTION_DECREASE
        )
        if movement_direction != source["direction"]:
            conflicts.append(
                f"Direction disagrees: a {source['kind']} on this "
                f"{account.account_type} account would register as "
                f"{_amount(source['signed_cents'])} ({source['direction']}), but the "
                f"movement records {_amount(movement.amount_cents)} "
                f"({movement_direction})."
            )

    if current is None:
        blockers.append(
            f"No posting exists for {source['event_key']}: the ledger has no event "
            f"revision to attach statement evidence to, so this source is not a posted "
            f"event."
        )
    elif current.status == POSTING_STATUS_NO_POST:
        conflicts.append(
            "The current posting is an explicit no-business-posting decision: the "
            "ledger records no lines for this source, so a statement row here is "
            "personal-only activity, not a business event (rule 8)."
        )
    elif source["review_open"]:
        # A posted revision is part of the history of this event; it is not proof
        # that the open fact about the source itself has been settled.
        notes.append(
            f"A real posted revision (revision {current.revision}) exists for "
            f"{source['event_key']}, but something about the source itself is still "
            f"open: the posting lineage keeps the history visible and does not make "
            f"this selectable."
        )

    postings = [
        {
            "revision": record.revision,
            "status": record.status,
            "entry_id": record.entry_id,
            "economic_date": _iso(
                (record.fact_snapshot or {}).get("economic_date")),
            "evidence_refs": list(record.evidence_refs or []),
        }
        for record in chain
    ]
    csv_links = sum(
        1
        for posting in postings
        for ref in posting["evidence_refs"]
        if isinstance(ref, dict) and ref.get("kind") == "csv_row"
    )
    if csv_links:
        notes.append(
            f"This event already carries {csv_links} statement-row evidence link(s): "
            f"another register movement may already claim this settlement side, so "
            f"confirm deliberately instead of reusing it."
        )

    match_date = source["match_date"]
    if match_date is not None and match_date != movement.statement_date:
        notes.append(
            f"Recorded date {match_date.isoformat()} differs from the statement date "
            f"{movement.statement_date.isoformat()}. Institution candidate windows are "
            f"OPEN (M6_ROADMAP), so this is a review note, not a conflict."
        )

    return {
        **source,
        "posting_status": posting_status,
        "revision": current.revision if current is not None else None,
        "revisions": tuple(record.revision for record in chain),
        "lineage": {**source["lineage"], "postings": postings},
        "conflicts": conflicts,
        "blockers": blockers,
        "notes": notes,
    }


def _merge_corroborating(evaluated):
    """Collapse candidates that resolve to one event identity into one entry.

    The key is the stable event identity alone, never the facts recorded beside
    it: the same economic event can be recorded through two source identities (a
    backfilled historical receipt is also a live receipt), and one event gets one
    entry even when the two descriptions differ. Agreement merges into
    corroboration; a disagreement about the gross, currency, account or direction
    is preserved as a conflict on that one entry, so an event the owner has not
    reconciled is never offered as two selectable rows.
    """
    merged: dict[tuple, dict] = {}
    order: list[tuple] = []
    for candidate in evaluated:
        key = (
            ("event", candidate["event_key"]) if candidate["event_key"]
            else ("source", candidate["kind"], candidate["source_id"])
        )
        if key not in merged:
            merged[key] = candidate
            order.append(key)
            continue
        primary = merged[key]
        primary["lineage"].setdefault("corroborated_by", []).append({
            "kind": candidate["kind"],
            "source_id": candidate["source_id"],
            "source_label": candidate["source_label"],
        })
        # One open fact on any identity of the event keeps the whole event open.
        primary["review_open"] = primary["review_open"] or candidate["review_open"]
        disagreement = _identity_disagreement(primary, candidate)
        if disagreement is None:
            primary["notes"].append(
                f"The same event identity is also recorded as {candidate['source_label']}: "
                f"one economic event, corroborated rather than matched twice."
            )
        elif disagreement not in primary["conflicts"]:
            primary["conflicts"].append(disagreement)
        for conflict in candidate["conflicts"]:
            if conflict not in primary["conflicts"]:
                primary["conflicts"].append(conflict)
        for blocker in candidate["blockers"]:
            if blocker not in primary["blockers"]:
                primary["blockers"].append(blocker)
        for note in candidate["notes"]:
            if note not in primary["notes"]:
                primary["notes"].append(note)
    return [merged[key] for key in order]


def _identity_disagreement(primary, other):
    """One reviewable conflict when two identities of one event disagree about the
    facts that decide whether a movement could be that event."""
    differing = []
    if primary["gross_cents"] != other["gross_cents"]:
        differing.append(
            f"a gross of {_amount(primary['gross_cents'])} against "
            f"{_amount(other['gross_cents'])}"
        )
    if primary["currency"] != other["currency"]:
        differing.append(f"currencies {primary['currency']} against {other['currency']}")
    if primary["account_id"] != other["account_id"]:
        differing.append(
            f"account {primary['account_id']} against account {other['account_id']}"
        )
    if primary["direction"] != other["direction"]:
        differing.append(f"direction {primary['direction']} against {other['direction']}")
    if not differing:
        return None
    return (
        f"One event identity ({primary['event_key']}) is recorded with disagreeing "
        f"facts: {', '.join(differing)} between {primary['source_label']} and "
        f"{other['source_label']}. Reconcile the two identities before this event can "
        f"be confirmed as the movement: it stays one conflicted candidate, never two "
        f"selectable rows."
    )


def _iso(value):
    """ISO date text for a review fact. Dates already stored as text (a posting
    fact snapshot) pass through unchanged rather than being re-formatted."""
    if value is None or isinstance(value, str):
        return value
    return value.isoformat()


def _amount(cents):
    """Plain-language money for a review message: derived from exact cents, never float."""
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}${cents // 100}.{cents % 100:02d}"
