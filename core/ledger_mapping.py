"""M4-003 reviewed event mappings (posting adapters).

Controlling documents: M4_003_TICKET.md, M0_ACCOUNTING_CONTRACT.md (Posting
examples table), M0_POSTING_RULES.md (invariants 1-4), M3_M4_HANDOFF.md
(funding provenance), M0_CHART_OF_ACCOUNTS.md. Every write goes through the
single M4-002 boundary `posting.post_event`; nothing here posts on a read,
import, startup or page load.

Scope and gates:
- Adapters translate an *explicitly reviewed* posting intent (exact component
  amounts, exact destination account ownership, exact splits) into balanced
  post_event commands. Automatic/proportional component allocation is OPEN
  M4-PAY-001 and is never invented here: an adapter requires the reviewed
  amounts and refuses when they are missing.
- Reviewed mileage posts within the receipt. A standalone second receipt is refused.
- Personal-only activity produces an explicit no-business-posting decision,
  never an empty or guessed journal (M0_ACCOUNTING_CONTRACT 2, M4-002 no-post).
- Personal funding settles the business side against Owner Contribution; personal
  proceeds settle against Owner Draw. A personal account is never a business
  cash asset (M0_ACCOUNTING_CONTRACT 4).
- Expense posting from existing M2 purchase/mileage selection alone is not a
  posting; these adapters require explicit reviewed input only. M5 supplies real
  expense capture and M6 statement matching; these fixtures do not prove those.
- M5-002 reuses `expense_purchase_lines` as the one pure reviewed-expense line
  builder: the owner's posting preview and the posting command are built by the
  same code, and `post_purchase_on_card` posts exactly those lines. Nothing here
  posts on a capture, review or page load.
"""
from . import ledger, posting
from .models import (
    CURRENCY_USD,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_PERSONAL,
    LEDGER_CATEGORY_EXPENSE,
    LEDGER_ROLE_LIABILITY_CARD,
    JOURNAL_DIRECTION_CREDIT,
    JOURNAL_DIRECTION_DEBIT,
    JOURNAL_ENTRY_NORMAL,
    CLIENT_PAYMENT_RECEIVED,
    COMPONENT_REVIEWED,
    FUNDING_KIND_ADVANCE,
    FUNDING_KIND_CREDIT,
    FUNDING_KIND_DIRECT,
    FUND_PURPOSE_NEEDS_REVIEW,
    POSTING_STATUS_POSTED,
    PostingRecord,
)

# Fixed chart codes (M4-001 STARTER_CHART).
CODE_CLIENT_CREDITS = "2100"
CODE_OWNER_CONTRIBUTIONS = "3100"
CODE_OWNER_DRAWS = "3200"
CODE_SERVICE_REVENUE = "4000"
CODE_CLIENT_MILEAGE = "4110"
CODE_CLIENT_REIMBURSEMENTS = "4100"
CODE_INTEREST_INCOME = "4200"


class MappingError(posting.PostingValidationError):
    """A reviewed posting intent is incomplete or internally inconsistent."""


class MappingBlocked(MappingError):
    """The mapping depends on an unresolved policy gate and must not be guessed."""


class MappingConflict(posting.PostingConflict):
    """A legacy original-receipt posting already exists for this payment with
    different posting facts; a linked correction is required, not a re-post or
    a fresh derived identity."""


def _chart(code):
    """Read-only fixed-code lookup.

    It never ensures the chart: a caller that may create rows (a reviewed
    posting command) calls ``ledger.ensure_chart()`` itself. A missing row is
    reported as a MappingError, so a plan or a confirm refuses with a named
    fact rather than leaking Django's DoesNotExist.
    """
    try:
        return LedgerAccount.objects.get(code=code)
    except LedgerAccount.DoesNotExist:
        raise MappingError(
            f"Ledger account {code} does not exist yet: the chart must be "
            f"initialised before this purchase is planned or posted."
        )


def _ledger_for_fa(fa):
    """Return the business ledger account linked to a business-owned real
    account. Personal accounts deliberately have no business ledger account."""
    ledger.ensure_chart()
    try:
        return LedgerAccount.objects.get(code=f"FA-{fa.pk}")
    except LedgerAccount.DoesNotExist:
        raise MappingError(
            f"Account '{fa.name}' has no business ledger account. Personal "
            f"accounts settle against Owner Contribution/Draw, never as a "
            f"business cash asset."
        )


def _is_business(fa):
    return fa.ownership == OWNERSHIP_BUSINESS


def _line(account_id, direction, amount_cents, currency, memo=""):
    return posting.PostingLine(
        account_id=account_id,
        direction=direction,
        amount_cents=amount_cents,
        currency=currency,
        memo=memo,
    )


def _ref(kind, value):
    return {"kind": kind, "ref": str(value)}


def _expense_ledger(code):
    return _chart(code)


# --- Legacy receipt identity compatibility -----------------------------------
# Before M4-003 a cash receipt could be posted under an arbitrary event_key.
# The current derived key evt-receipt-{payment.pk} cannot find such a legacy
# posting, so an ordinary receipt replay would post the cash a second time.
# These helpers recognize a legacy *original-receipt* posting (a posted NORMAL
# journal whose evidence cites the m3_receipt but cites no application or
# refund) so the same payment is never posted twice. A credit/advance
# application posts no cash (it moves Client Credits or records no_post) and a
# refund posts the repayment, so neither counts as the receipt's cash posting.

def _evidence_pairs(record):
    """Union of the evidence carried in the linked entry's source_refs, the
    cached evidence_refs JSON and the authoritative EvidenceLink rows."""
    pairs = set()
    if record.entry_id:
        for ref in (record.entry.source_refs or []):
            if isinstance(ref, dict) and ref.get("kind") and ref.get("ref") is not None:
                pairs.add((ref["kind"], str(ref["ref"])))
    for ref in (record.evidence_refs or []):
        if isinstance(ref, dict) and ref.get("kind") and ref.get("ref") is not None:
            pairs.add((ref["kind"], str(ref["ref"])))
    for link in record.evidence_links.all():
        pairs.add((link.kind, str(link.ref)))
    return pairs


def _immutable_source_pairs(record):
    """Evidence carried in the linked journal entry's own source_refs. These are
    the original, immutable posting facts written when the event was posted; the
    seal boundary treats source_refs as immutable, so later-appended EvidenceLink
    rows and the rebuilt evidence_refs cache never change them."""
    pairs = set()
    if record.entry_id:
        for ref in (record.entry.source_refs or []):
            if isinstance(ref, dict) and ref.get("kind") and ref.get("ref") is not None:
                pairs.add((ref["kind"], str(ref["ref"])))
    return pairs


def _posted_original_receipt_candidates(*, using="default"):
    """Posted NORMAL journals that were originally an original cash receipt.

    The original-versus-application/refund decision is made from the immutable
    journal source facts only: an original receipt cites the m3_receipt in its
    own source_refs and cites no application or refund, while a credit/advance
    application cites m3_application and a refund cites m3_refund in its own
    source_refs. A later review may append an m3_application/m3_refund
    EvidenceLink to an already-posted receipt record; that mutable link must not
    make the original cash receipt look unposted and invite a duplicate derived-
    key posting. Appended links and the cached evidence_refs are therefore used
    only to look the record up (see _evidence_pairs), never to disqualify it.
    """
    candidates = []
    records = (
        PostingRecord.objects.using(using)
        .filter(status=POSTING_STATUS_POSTED, entry__isnull=False)
        .select_related("entry")
    )
    for record in records:
        if record.entry.entry_type != JOURNAL_ENTRY_NORMAL:
            continue
        origin = _immutable_source_pairs(record)
        if not any(kind == "m3_receipt" for kind, _ in origin):
            continue
        if any(kind in ("m3_application", "m3_refund") for kind, _ in origin):
            continue
        candidates.append((record, _evidence_pairs(record)))
    return candidates


def _legacy_original_receipt_postings(payment_pk, *, exclude_event_key=None, using="default"):
    """Posted original-receipt records that reference this payment but were
    recorded under an event key other than the current derived key."""
    target = ("m3_receipt", str(payment_pk))
    return [
        record
        for record, pairs in _posted_original_receipt_candidates(using=using)
        if target in pairs
        and (exclude_event_key is None or record.event_key != exclude_event_key)
    ]


def _posted_original_receipt_payment_ids(*, using="default"):
    """Payment ids whose cash receipt is already posted as an original receipt,
    under any event key."""
    payment_ids = set()
    for _record, pairs in _posted_original_receipt_candidates(using=using):
        for kind, ref in pairs:
            if kind == "m3_receipt":
                try:
                    payment_ids.add(int(ref))
                except (TypeError, ValueError):
                    continue
    return payment_ids


def posted_original_receipt_payment_ids(*, using="default"):
    """Public read-only form of the accepted legacy-receipt recognition."""
    return _posted_original_receipt_payment_ids(using=using)


def posted_original_receipt_postings(payment_pk, *, exclude_event_key=None, using="default"):
    """Public read-only form of the accepted legacy-receipt recognition: the
    already-posted original-receipt records that cite this receipt."""
    return _legacy_original_receipt_postings(
        payment_pk, exclude_event_key=exclude_event_key, using=using
    )


def derived_receipt_event_key(payment_pk):
    """The one receipt event identity the posting adapter uses. Callers never
    supply a receipt event key or revision (M4-003 C1a)."""
    return f"evt-receipt-{payment_pk}"


def derived_application_event_key(application_pk):
    """The one application event identity the posting adapter uses (M4-003 C2a).

    Derived from the stable application row id, exactly like the receipt key is
    derived from the stable receipt id: the same application can never be posted
    twice under a different identity, and a retried command replays against the
    same key."""
    return f"evt-application-{application_pk}"


def derived_refund_event_key(refund_pk):
    """The one refund event identity the posting adapter uses (M4-003 C2a).

    Derived from the stable refund row id: an actual evidenced disbursement posts
    once, a replayed confirmation replays against the same key, and the reversal
    links back to this same event rather than inventing a new one."""
    return f"evt-refund-{refund_pk}"


def receipt_line_requests(
    payment,
    *,
    service_cents=0,
    reimbursement_cents=0,
    mileage_cents=0,
    credit_cents=0,
    advance_cents=0,
    using="default",
):
    """The exact reviewed receipt effect as stable account-code requests.

    Read-only (M4-005 extended review U5): it never ensures or creates a chart
    row. A business account that is not linked yet is reported with its
    deterministic chart code and ``link_pending=True``, which the command path
    resolves when it posts. Both the C1a review preview and ``post_receipt``
    build from this one function, so a previewed effect is the executed effect.
    """
    destination = payment.destination_account
    if destination is None:
        raise MappingError(
            "Destination account is unresolved; an unknown destination blocks "
            "posting (LOCKED M3-DEST-001)."
        )
    currency = payment.currency
    total = service_cents + reimbursement_cents + mileage_cents + credit_cents + advance_cents
    if total <= 0:
        # No reviewed component amounts, no effect. A preview of an unreviewed
        # receipt shows nothing rather than a zero-amount line (post_receipt
        # refuses this case before building lines).
        return []
    requests = []
    if _is_business(destination):
        linked = LedgerAccount.objects.using(using).filter(source_account=destination).first()
        requests.append({
            "code": linked.code if linked is not None else f"FA-{destination.pk}",
            "direction": JOURNAL_DIRECTION_DEBIT,
            "amount_cents": total,
            "currency": currency,
            "memo": "receipt",
            "link_pending": linked is None,
        })
    else:
        # Personal destination: business revenue recognized, proceeds recorded
        # as owner use of the proceeds (row 29), never a business cash asset.
        requests.append({
            "code": CODE_OWNER_DRAWS,
            "direction": JOURNAL_DIRECTION_DEBIT,
            "amount_cents": total,
            "currency": currency,
            "memo": "personal receipt proceeds",
            "link_pending": False,
        })
    service_total = service_cents + advance_cents
    if service_total:
        requests.append({
            "code": CODE_SERVICE_REVENUE,
            "direction": JOURNAL_DIRECTION_CREDIT,
            "amount_cents": service_total,
            "currency": currency,
            "memo": "service revenue",
            "link_pending": False,
        })
    if mileage_cents:
        if (type(mileage_cents) is not int or mileage_cents < 0
                or not LedgerAccount.objects.using(using).filter(
                    code=CODE_CLIENT_MILEAGE, role="income_mileage", category="income",
                    posting_allowed=True, is_active=True, currency=currency).exists()):
            raise MappingBlocked("Check the Client Mileage Income account and reviewed cents.")
        requests.append({
            "code": CODE_CLIENT_MILEAGE, "direction": JOURNAL_DIRECTION_CREDIT,
            "amount_cents": mileage_cents, "currency": currency,
            "memo": "client mileage income", "link_pending": False,
        })
    if reimbursement_cents:
        requests.append({
            "code": CODE_CLIENT_REIMBURSEMENTS,
            "direction": JOURNAL_DIRECTION_CREDIT,
            "amount_cents": reimbursement_cents,
            "currency": currency,
            "memo": "client reimbursement",
            "link_pending": False,
        })
    if credit_cents:
        requests.append({
            "code": CODE_CLIENT_CREDITS,
            "direction": JOURNAL_DIRECTION_CREDIT,
            "amount_cents": credit_cents,
            "currency": currency,
            "memo": "client credit",
            "link_pending": False,
        })
    return requests


def receipt_lines_from_requests(requests, *, destination=None, using="default"):
    """Command-side resolution of the code requests into posting lines: the
    reviewed command explicitly sets the chart up before it posts (the accepted
    M4-005 behavior), exactly as ``post_receipt`` has always done."""
    lines = []
    for request in requests:
        code = request["code"]
        if code.startswith("FA-") and destination is not None:
            account_id = _ledger_for_fa(destination).pk
        else:
            account_id = _chart(code).pk
        lines.append(
            _line(
                account_id,
                request["direction"],
                request["amount_cents"],
                request["currency"],
                request["memo"],
            )
        )
    return lines


# --- Receipts ----------------------------------------------------------------

def post_receipt(
    *,
    payment,
    service_cents=0,
    reimbursement_cents=0,
    mileage_cents=0,
    credit_cents=0,
    advance_cents=0,
    actor,
    reason,
):
    """Post one confirmed receipt with explicitly reviewed components.

    Cash-basis recognition (M0_ACCOUNTING_CONTRACT rows 28-33): the money side
    is the actual destination (business cash/card) or, for a personal
    destination, Owner Draw on the business side. Components are service,
    client reimbursement, accidental client credit, or an intentional service
    advance (recognized as service revenue at receipt). Amounts must be exact
    and sum to the receipt; nothing is inferred (M4-PAY-001).

    The event_key is derived from the stable source receipt identity
    (payment.pk) so that the same payment cannot be posted twice. A receipt
    posts exactly once; revision allocation is owned by explicit correction
    commands, not by ordinary receipt callers.

    Derived key: evt-receipt-{payment.pk}.
    """
    _require_received(payment)
    currency = payment.currency
    total = service_cents + reimbursement_cents + mileage_cents + credit_cents + advance_cents
    if total <= 0:
        raise MappingBlocked(
            "A receipt cannot be posted without explicitly reviewed component "
            "amounts (OPEN M4-PAY-001). Classify the components first."
        )
    if total != payment.amount_cents:
        raise MappingError(
            f"Reviewed components total {total} but the receipt is "
            f"{payment.amount_cents}; exact allocation is required."
        )

    destination = payment.destination_account
    if destination is None:
        raise MappingError(
            "Destination account is unresolved; an unknown destination blocks "
            "posting (LOCKED M3-DEST-001)."
        )

    requests = receipt_line_requests(
        payment,
        service_cents=service_cents,
        reimbursement_cents=reimbursement_cents,
        mileage_cents=mileage_cents,
        credit_cents=credit_cents,
        advance_cents=advance_cents,
    )
    lines = receipt_lines_from_requests(requests, destination=destination)

    derived_event_key = derived_receipt_event_key(payment.pk)
    snapshot = posting._canonical_snapshot(
        currency, payment.received_on, JOURNAL_ENTRY_NORMAL, lines
    )

    # A canonical derived-key posting already exists (including correction
    # revisions recorded under it): defer to the posting boundary's own
    # idempotency / changed-facts handling so a replay never posts twice.
    if PostingRecord.objects.filter(event_key=derived_event_key, revision=1).exists():
        return posting.post_event(
            event_key=derived_event_key,
            revision=1,
            currency=currency,
            economic_date=payment.received_on,
            actor=actor,
            reason=reason,
            lines=lines,
            source_refs=[_ref("m3_receipt", payment.pk)],
        )

    # No canonical receipt posting yet. The receipt may already have been posted
    # before M4-003 under an arbitrary event key. Recognize that legacy original
    # receipt instead of minting a second cash posting.
    candidates = _legacy_original_receipt_postings(
        payment.pk, exclude_event_key=derived_event_key
    )
    if len(candidates) > 1:
        keys = ", ".join(sorted(f"{c.event_key} rev{c.revision}" for c in candidates))
        raise MappingBlocked(
            f"Receipt for payment {payment.pk} matches more than one posted "
            f"original-receipt record ({keys}); reconcile the duplicate postings "
            f"before posting. No posting was made."
        )
    if len(candidates) == 1:
        record = candidates[0]
        if record.fact_snapshot == snapshot:
            return posting.PostingResult(
                event_key=record.event_key,
                revision=record.revision,
                status=record.status,
                entry_id=record.entry_id,
                posting_record_id=record.pk,
                created=False,
            )
        raise MappingConflict(
            f"Receipt for payment {payment.pk} was already posted as "
            f"{record.event_key} rev{record.revision} with different facts. Post "
            f"a linked correction instead of re-posting under a new key."
        )

    return posting.post_event(
        event_key=derived_event_key,
        revision=1,
        currency=currency,
        economic_date=payment.received_on,
        actor=actor,
        reason=reason,
        lines=lines,
        source_refs=[_ref("m3_receipt", payment.pk)],
    )


def post_credit_application(
    *,
    event_key,
    application,
    service_cents=0,
    reimbursement_cents=0,
    actor,
    reason,
    revision=1,
):
    """Apply a previously recognized client credit to later services.

    Reduces Client Credits and recognizes the reviewed income component with no
    new cash movement (M3_M4_HANDOFF funding-provenance table; row 34 inverse).
    Only the receipt's own reviewed client-credit component qualifies: a
    correction-origin credit is refused here until C2b posts the funded correction
    that created it, because there would otherwise be no ledger credit to reduce.
    """
    if application.funding_kind != FUNDING_KIND_CREDIT:
        raise MappingError(
            "This application is not drawn from a recognized client credit."
        )
    if application.component_review_status != COMPONENT_REVIEWED:
        raise MappingBlocked(
            "Application components are unreviewed; posting needs explicit "
            "reviewed amounts (OPEN M4-PAY-001)."
        )
    if application.correction_credit_id is not None and application.correction_credit.ledger_entry_id is None:
        raise MappingBlocked(
            "This application is funded by a correction-origin credit whose funded "
            "correction posted no ledger credit, so reducing Client Credits here "
            "would debit a credit the ledger never recognized (M4-003 C2b). Review "
            "the funded correction's freed funds so the credit gets its counterpart."
        )
    currency = application.payment.currency
    credit_total = service_cents + reimbursement_cents
    if credit_total != application.amount_cents:
        raise MappingError(
            f"Reviewed components total {credit_total} but the application is "
            f"{application.amount_cents}."
        )
    lines = [_line(_chart(CODE_CLIENT_CREDITS).pk, JOURNAL_DIRECTION_DEBIT,
                   credit_total, currency, "apply client credit")]
    if service_cents:
        lines.append(_line(_chart(CODE_SERVICE_REVENUE).pk, JOURNAL_DIRECTION_CREDIT,
                           service_cents, currency, "service revenue"))
    if reimbursement_cents:
        lines.append(_line(_chart(CODE_CLIENT_REIMBURSEMENTS).pk, JOURNAL_DIRECTION_CREDIT,
                           reimbursement_cents, currency, "client reimbursement"))
    return posting.post_event(
        event_key=event_key,
        revision=revision,
        currency=currency,
        economic_date=application.effective_date,
        actor=actor,
        reason=reason,
        lines=lines,
        source_refs=[_ref("m3_application", application.pk),
                     _ref("m3_receipt", application.payment_id)],
    )


def correction_reduction_lines(*, service_cents, reimbursement_cents, currency):
    """The exact reviewed effect of a funded-correction reduction, as posting lines.

    Money already received stays received: the reduction restates income that was
    over-billed and recognizes the freed part as a client credit liability
    (M0_ACCOUNTING_CONTRACT row 35; M4_004_TICKET $400→$300 example). No cash line
    is ever produced here, so a correction can never reverse or fake a refund of
    real bank history. Only explicitly reviewed components build lines: an
    unstated or partial split is refused (OPEN M4-PAY-001).
    """
    service_cents = int(service_cents)
    reimbursement_cents = int(reimbursement_cents)
    if service_cents < 0 or reimbursement_cents < 0:
        raise MappingError("Reviewed correction components cannot be negative.")
    total = service_cents + reimbursement_cents
    if total <= 0:
        raise MappingError(
            "A funded-correction reduction needs explicit reviewed income "
            "components; nothing is inferred (OPEN M4-PAY-001)."
        )
    lines = []
    if service_cents:
        lines.append(_line(_chart(CODE_SERVICE_REVENUE).pk, JOURNAL_DIRECTION_DEBIT,
                           service_cents, currency, "reduce over-billed service revenue"))
    if reimbursement_cents:
        lines.append(_line(_chart(CODE_CLIENT_REIMBURSEMENTS).pk, JOURNAL_DIRECTION_DEBIT,
                           reimbursement_cents, currency, "reduce over-billed client reimbursement"))
    lines.append(_line(_chart(CODE_CLIENT_CREDITS).pk, JOURNAL_DIRECTION_CREDIT,
                       total, currency, "correction-origin client credit"))
    return lines


def post_advance_application(*, event_key, application, actor, reason, revision=1):
    """Applying a previously recognized intentional service advance records no
    second income and no new cash (M0_ACCOUNTING_CONTRACT row 32)."""
    if application.funding_kind != FUNDING_KIND_ADVANCE:
        raise MappingError("This application is not drawn from a service advance.")
    return posting.post_event(
        event_key=event_key,
        revision=revision,
        currency=application.payment.currency,
        economic_date=application.effective_date,
        actor=actor,
        reason=reason,
        lines=[],
        no_business_posting=True,
        source_refs=[_ref("m3_application", application.pk),
                     _ref("m3_receipt", application.payment_id)],
    )


def post_direct_application(*, event_key, application, actor, reason, revision=1):
    """Apply money the accepted receipt review already posted (M4-003 C2a).

    The cash and the reviewed income components of a direct draw were recognized
    once by the receipt posting (M0_ACCOUNTING_CONTRACT rows 28-31). Applying
    that money to an invoice is an operational receivables fact: posting it again
    would count the same economic event twice (M0_POSTING_RULES invariant 1). The
    decision is recorded as an explicit audited no-post record that carries both
    source identities, never as a missing record.
    """
    if application.funding_kind != FUNDING_KIND_DIRECT:
        raise MappingError("This application is not funded by the receipt's own money.")
    return posting.post_event(
        event_key=event_key,
        revision=revision,
        currency=application.payment.currency,
        economic_date=application.effective_date,
        actor=actor,
        reason=reason,
        lines=[],
        no_business_posting=True,
        source_refs=[_ref("m3_application", application.pk),
                     _ref("m3_receipt", application.payment_id)],
    )


# --- Purchases and card settlement ------------------------------------------

def _exact_cents(name, value):
    """Integer minor units only: never a float or a bool posing as money."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise MappingError(f"{name} must be exact integer cents, not {value!r}.")
    if value < 0:
        raise MappingError(f"{name} cannot be negative.")
    return value


def expense_purchase_lines(
    *,
    funding_account,
    expense_ledger_code,
    business_cents,
    personal_cents=0,
    currency=CURRENCY_USD,
    funding_ledger_resolver=None,
):
    """Build the exact journal lines of one reviewed expense purchase (M5-002).

    A pure line builder: it writes nothing and posts nothing, so the preview an
    owner confirms is the very command the M4 posting service then executes.
    `post_purchase_on_card` reuses it unchanged, and the expense review service
    previews and confirms from it.

    Rules (M0_ACCOUNTING_CONTRACT.md "Two scopes, one source event" and the
    posting examples rows 21-22):
    - the business part of the purchase is always Dr Expense;
    - business funding: the personal part is Dr Owner Draw, and the *full*
      charge credits the funding account's own ledger account — a business cash
      asset for a tracked cash account, a business card liability for a credit
      card (row 22);
    - personal funding: the business part credits Owner Contribution, because a
      personal account is never a business cash asset (row 21, M0_ACCOUNTING_
      CONTRACT 4);
    - a wholly personal purchase funded personally returns NO lines: that is the
      audited no-business-posting decision the review records, never a guessed
      or empty journal.

    Rejects a one-cent mismatch (non-integer or negative parts, zero total) and
    an unusable funding account or expense category.

    `funding_ledger_resolver` selects how the funding account's own ledger
    account is found. The default is the command-side `_ledger_for_fa`, which
    ensures the chart first (the accepted M4-005 command behavior). A read-only
    caller — the M5-002 review confirmation — passes a resolver that returns
    the already-linked account or ``None``, so a confirm can verify the exact
    identities it previewed without creating chart rows on a confirmation path.
    """
    business_cents = _exact_cents("Business amount", business_cents)
    personal_cents = _exact_cents("Personal amount", personal_cents)
    total_cents = business_cents + personal_cents
    if total_cents <= 0:
        raise MappingError("A reviewed expense split needs a positive purchase amount.")
    if funding_account is None or getattr(funding_account, "pk", None) is None:
        raise MappingError("A reviewed expense posting needs the actual funding account.")
    if funding_account.ownership not in (OWNERSHIP_BUSINESS, OWNERSHIP_PERSONAL):
        raise MappingError(
            f"Funding account '{funding_account.name}' has no usable ownership."
        )
    if not funding_account.is_active:
        raise MappingError(f"Funding account '{funding_account.name}' is not active.")
    if funding_account.currency != currency:
        raise MappingError(
            f"Funding account '{funding_account.name}' is {funding_account.currency}, "
            f"not {currency}: review one purchase in one currency with exact splits."
        )

    business_funded = _is_business(funding_account)
    if business_cents == 0 and not business_funded:
        # Wholly personal purchase on personal funds: no business journal lines.
        return []

    lines = []
    if business_cents:
        expense = _expense_ledger(expense_ledger_code)
        if expense.category != LEDGER_CATEGORY_EXPENSE:
            raise MappingError(
                f"Category {expense.code} {expense.label} is not a business expense account."
            )
        if not expense.is_active or not expense.posting_allowed:
            raise MappingError(
                f"Expense category {expense.code} {expense.label} is not usable for a "
                f"new posting."
            )
        lines.append(_line(expense.pk, JOURNAL_DIRECTION_DEBIT, business_cents,
                           currency, "expense"))

    if business_funded:
        if funding_ledger_resolver is None:
            funding_ledger = _ledger_for_fa(funding_account)
        else:
            funding_ledger = funding_ledger_resolver(funding_account)
            if funding_ledger is None:
                raise MappingError(
                    f"Account '{funding_account.name}' has no business ledger account. "
                    f"Personal accounts settle against Owner Contribution/Draw, never "
                    f"as a business cash asset."
                )
        on_card = funding_ledger.role == LEDGER_ROLE_LIABILITY_CARD
        if personal_cents:
            lines.append(_line(
                _chart(CODE_OWNER_DRAWS).pk, JOURNAL_DIRECTION_DEBIT, personal_cents,
                currency,
                "personal use of business card" if on_card
                else "personal use of business funds",
            ))
        lines.append(_line(
            funding_ledger.pk, JOURNAL_DIRECTION_CREDIT, total_cents, currency,
            "business card charge" if on_card else "business cash purchase",
        ))
    else:
        # Personal funding: only the business part posts, credited as owner funding.
        lines.append(_line(_chart(CODE_OWNER_CONTRIBUTIONS).pk, JOURNAL_DIRECTION_CREDIT,
                           business_cents, currency, "owner-funded business purchase"))
    return lines


def post_purchase_on_card(
    *,
    event_key,
    charge_date,
    card_account,
    expense_ledger_code,
    business_cents,
    personal_cents=0,
    currency=CURRENCY_USD,
    actor,
    reason,
    source_refs=None,
    revision=1,
):
    """Post a purchase charged to a card with an exact reviewed split.

    Business card (row 22): Dr Expense (business part) + Dr Owner Draw (personal
    part); Cr Business Card Liability (full charge). Personal card (row 21):
    only the business part posts, Dr Expense / Cr Owner Contribution; the
    personal part creates no business posting. Expense occurs at charge, not
    again at settlement. The lines come from `expense_purchase_lines`, the same
    pure builder the M5-002 expense review previews and confirms from.
    """
    if business_cents <= 0:
        raise MappingError("A business purchase posting needs a positive business amount.")
    lines = expense_purchase_lines(
        funding_account=card_account,
        expense_ledger_code=expense_ledger_code,
        business_cents=business_cents,
        personal_cents=personal_cents,
        currency=currency,
    )
    return posting.post_event(
        event_key=event_key,
        revision=revision,
        currency=currency,
        economic_date=charge_date,
        actor=actor,
        reason=reason,
        lines=lines,
        source_refs=source_refs or [_ref("reviewed_purchase", event_key)],
    )


def post_card_settlement(
    *,
    event_key,
    settlement_date,
    card_account,
    from_account,
    amount_cents,
    currency=CURRENCY_USD,
    actor,
    reason,
    source_refs=None,
    revision=1,
):
    """Pay a business card liability from a tracked account (rows 24-25).

    One settlement, not a second expense. From a business account: Dr Business
    Card Liability / Cr Business Checking. From a personal account: Dr Business
    Card Liability / Cr Owner Contribution (no business cash movement).
    """
    if amount_cents <= 0:
        raise MappingError("Settlement amount must be positive.")
    liability = _ledger_for_fa(card_account)
    lines = [_line(liability.pk, JOURNAL_DIRECTION_DEBIT, amount_cents, currency, "card settlement")]
    if _is_business(from_account):
        lines.append(_line(_ledger_for_fa(from_account).pk, JOURNAL_DIRECTION_CREDIT,
                           amount_cents, currency, "business cash"))
    else:
        lines.append(_line(_chart(CODE_OWNER_CONTRIBUTIONS).pk, JOURNAL_DIRECTION_CREDIT,
                           amount_cents, currency, "owner funding"))
    return posting.post_event(
        event_key=event_key,
        revision=revision,
        currency=currency,
        economic_date=settlement_date,
        actor=actor,
        reason=reason,
        lines=lines,
        source_refs=source_refs or [_ref("reviewed_settlement", event_key)],
    )


def post_purchase_refund(
    *,
    event_key,
    disbursed_on,
    card_account,
    original_expense_ledger_code,
    amount_cents,
    currency=CURRENCY_USD,
    actor,
    reason,
    source_refs=None,
    revision=1,
):
    """Refund of a prior business-card purchase (row 37): Dr Business Card
    Liability / Cr original Expense. No new expense."""
    if amount_cents <= 0:
        raise MappingError("Refund amount must be positive.")
    liability = _ledger_for_fa(card_account)
    expense = _expense_ledger(original_expense_ledger_code)
    lines = [
        _line(liability.pk, JOURNAL_DIRECTION_DEBIT, amount_cents, currency, "purchase refund"),
        _line(expense.pk, JOURNAL_DIRECTION_CREDIT, amount_cents, currency, "reduce original expense"),
    ]
    return posting.post_event(
        event_key=event_key,
        revision=revision,
        currency=currency,
        economic_date=disbursed_on,
        actor=actor,
        reason=reason,
        lines=lines,
        source_refs=source_refs or [_ref("reviewed_refund", event_key)],
    )


def post_credit_refund(*, event_key, refund, actor, reason, revision=1):
    """Refund an accidental client credit (rows 34 and 36).

    From a business account: Dr Client Credits / Cr Business Checking. From a
    personal account: Dr Client Credits / Cr Owner Contribution (business cash
    assets never include a personal balance). No new expense and no reduction of
    the original revenue.
    """
    currency = refund.currency
    source = refund.source_account
    lines = [_line(_chart(CODE_CLIENT_CREDITS).pk, JOURNAL_DIRECTION_DEBIT,
                   refund.amount_cents, currency, "refund client credit")]
    if _is_business(source):
        lines.append(_line(_ledger_for_fa(source).pk, JOURNAL_DIRECTION_CREDIT,
                           refund.amount_cents, currency, "business cash"))
    else:
        lines.append(_line(_chart(CODE_OWNER_CONTRIBUTIONS).pk, JOURNAL_DIRECTION_CREDIT,
                           refund.amount_cents, currency, "personal refund"))
    return posting.post_event(
        event_key=event_key,
        revision=revision,
        currency=currency,
        economic_date=refund.disbursed_on,
        actor=actor,
        reason=reason,
        lines=lines,
        source_refs=[_ref("m3_refund", refund.pk), _ref("m3_receipt", refund.payment_id)],
    )


# --- Transfers and owner flows ----------------------------------------------

def post_reserve_transfer(
    *,
    event_key,
    transfer_date,
    from_account,
    to_account,
    amount_cents,
    currency=CURRENCY_USD,
    actor,
    reason,
    source_refs=None,
    revision=1,
):
    """Move money between two business accounts (row 48 / rule 3). Asset
    movement only; no income or expense."""
    if not (_is_business(from_account) and _is_business(to_account)):
        raise MappingError(
            "A reserve transfer is between two business accounts; a movement "
            "across the personal/business boundary uses Owner Contribution/Draw."
        )
    if amount_cents <= 0:
        raise MappingError("Transfer amount must be positive.")
    lines = [
        _line(_ledger_for_fa(to_account).pk, JOURNAL_DIRECTION_DEBIT, amount_cents, currency, "reserve in"),
        _line(_ledger_for_fa(from_account).pk, JOURNAL_DIRECTION_CREDIT, amount_cents, currency, "reserve out"),
    ]
    return posting.post_event(
        event_key=event_key,
        revision=revision,
        currency=currency,
        economic_date=transfer_date,
        actor=actor,
        reason=reason,
        lines=lines,
        source_refs=source_refs or [_ref("reviewed_transfer", event_key)],
    )


def post_owner_contribution(
    *,
    event_key,
    transfer_date,
    business_account,
    amount_cents,
    currency=CURRENCY_USD,
    actor,
    reason,
    source_refs=None,
    revision=1,
):
    """Personal money into a business account (row 26): Dr Business Checking /
    Cr Owner Contribution. Not revenue."""
    if amount_cents <= 0:
        raise MappingError("Contribution amount must be positive.")
    lines = [
        _line(_ledger_for_fa(business_account).pk, JOURNAL_DIRECTION_DEBIT, amount_cents, currency, "owner contribution in"),
        _line(_chart(CODE_OWNER_CONTRIBUTIONS).pk, JOURNAL_DIRECTION_CREDIT, amount_cents, currency, "owner contribution"),
    ]
    return posting.post_event(
        event_key=event_key,
        revision=revision,
        currency=currency,
        economic_date=transfer_date,
        actor=actor,
        reason=reason,
        lines=lines,
        source_refs=source_refs or [_ref("reviewed_contribution", event_key)],
    )


def post_owner_draw(
    *,
    event_key,
    transfer_date,
    business_account,
    amount_cents,
    currency=CURRENCY_USD,
    actor,
    reason,
    source_refs=None,
    revision=1,
):
    """Business money into a personal account (row 27): Dr Owner Draw / Cr
    Business Checking. Not an expense."""
    if amount_cents <= 0:
        raise MappingError("Draw amount must be positive.")
    lines = [
        _line(_chart(CODE_OWNER_DRAWS).pk, JOURNAL_DIRECTION_DEBIT, amount_cents, currency, "owner draw"),
        _line(_ledger_for_fa(business_account).pk, JOURNAL_DIRECTION_CREDIT, amount_cents, currency, "business cash out"),
    ]
    return posting.post_event(
        event_key=event_key,
        revision=revision,
        currency=currency,
        economic_date=transfer_date,
        actor=actor,
        reason=reason,
        lines=lines,
        source_refs=source_refs or [_ref("reviewed_draw", event_key)],
    )


def post_business_interest(
    *,
    event_key,
    posted_on,
    cash_account,
    amount_cents,
    currency=CURRENCY_USD,
    actor,
    reason,
    source_refs=None,
    revision=1,
):
    """Business interest income: Dr Business Checking / Cr Interest Income."""
    if amount_cents <= 0:
        raise MappingError("Interest amount must be positive.")
    lines = [
        _line(_ledger_for_fa(cash_account).pk, JOURNAL_DIRECTION_DEBIT, amount_cents, currency, "interest received"),
        _line(_chart(CODE_INTEREST_INCOME).pk, JOURNAL_DIRECTION_CREDIT, amount_cents, currency, "interest income"),
    ]
    return posting.post_event(
        event_key=event_key,
        revision=revision,
        currency=currency,
        economic_date=posted_on,
        actor=actor,
        reason=reason,
        lines=lines,
        source_refs=source_refs or [_ref("reviewed_interest", event_key)],
    )


# --- Explicit no-post and blocked mappings ----------------------------------

def post_personal_only(*, event_key, event_date, actor, reason, revision=1):
    """A wholly personal event produces an explicit no-business-posting
    decision, never an empty or guessed journal (M0_ACCOUNTING_CONTRACT 2)."""
    return posting.post_event(
        event_key=event_key,
        revision=revision,
        currency=CURRENCY_USD,
        economic_date=event_date,
        actor=actor,
        reason=reason,
        lines=[],
        no_business_posting=True,
        source_refs=[_ref("personal_only", event_key)],
    )


def post_mileage_receipt(*args, **kwargs):
    """Keep the standalone entry point closed to avoid double recognition."""
    raise MappingBlocked("Post mileage as a reviewed receipt component, never as another receipt.")


# --- Preview / confirmation for existing unposted M3 history ----------------

def preview_unposted_history():
    """Reviewable preview of confirmed-but-unposted M3 receipts.

    It lists each receipt, whether it is postable, and the exact missing facts.
    Unresolved events are reported and omitted from posting; nothing is posted
    here and no fact is guessed (M4_003_TICKET preview requirement).
    """
    from .models import ClientPayment

    posted_receipt_ids = _posted_original_receipt_payment_ids()

    preview = []
    for payment in ClientPayment.objects.filter(status=CLIENT_PAYMENT_RECEIVED):
        missing = []
        if payment.destination_account_id is None:
            missing.append("destination account (M3-DEST-001)")
        if payment.received_on is None:
            missing.append("confirmed received date")
        classification = getattr(payment, "classification", None)
        if classification is None or classification.purpose == FUND_PURPOSE_NEEDS_REVIEW:
            missing.append("reviewed purpose/classification")
        reviewed_apps = [
            app for app in payment.applications.all()
            if app.component_review_status == COMPONENT_REVIEWED
        ]
        reviewed_service = sum(app.service_cents or 0 for app in reviewed_apps)
        reviewed_reimb = sum(app.reimbursement_cents or 0 for app in reviewed_apps)
        if reviewed_service + reviewed_reimb == 0:
            missing.append("reviewed component amounts (M4-PAY-001)")
        preview.append({
            "event_key": f"evt-receipt-{payment.pk}",
            "payment_id": payment.pk,
            "amount_cents": payment.amount_cents,
            # Read-only display fact for the journal review queue (M4-005 UI);
            # it changes no posting decision and guesses nothing.
            "received_on": payment.received_on,
            "already_posted": payment.pk in posted_receipt_ids,
            "postable": not missing,
            "missing_facts": missing,
            "reviewed_service_cents": reviewed_service,
            "reviewed_reimbursement_cents": reviewed_reimb,
        })
    return preview


def _require_received(payment):
    if payment.status != CLIENT_PAYMENT_RECEIVED:
        raise MappingError(
            "Only a confirmed received payment can be posted; pending/notice "
            "evidence never becomes a receipt on its own (DEC-M3-EVIDENCE-001)."
        )
    if payment.received_on is None:
        raise MappingError("A posted receipt needs a confirmed received date.")
