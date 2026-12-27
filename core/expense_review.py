"""M5-002 expense review preview (prepare) and confirmation (post once).

Prepares a read-only review plan for a single expense capture: the funding
account, the expense ledger account, the business/personal split, the
preview posting lines, overlapping reconciliation rows, the current receipt
evidence, and a salted digest of everything the owner is about to confirm.

Nothing in the prepare path writes to the journal. ``confirm_expense_review``
reuses the same read-only loader and builder unchanged, matches the digest it
shows the owner, and posts exactly ``plan.lines`` inside one transaction.

Funding accounts use the real ``FinancialAccount.account_type`` choices
(checking/savings/other fund asset/asset_cash chart accounts; credit_card
funds a liability/liability_card chart account) and the chart's own
``ledger._role_for_account`` mapping. A personal-ownership funding account
has no linked ``FA-{pk}`` ledger account by design, and an expense ledger
account is only required when the review carries a business part.

M5-003 compatibility: a capture may already be linked to an existing client
purchase (``linked_purchase``). ``purchase_review_blocker`` is the one
plain-language answer for whether that link supports a review here — the capture
and the purchase must describe the same purchase exactly, the purchase must
carry no billing or journal-evidence history of its own, and every ambiguous
case stays in Needs Review with its specific reason. An eligible linked capture
is reviewed only as wholly business, reusing the purchase's identity and its
current receipt as the previewed evidence. A business-funded review also refuses
a capture dated on or before the funding account's verified opening checkpoint:
pre-anchor history is posted through the reviewed historical backfill path, so
the verified opening balance stays truthful. A capture dated exactly on the
checkpoint's closing day is refused here for the same reason — a new ordinary
posting on that day would move the verified closing balance — and the reviewed
closing-balance route in ``core.statement_historical_expense`` is what can post
it, on the owner's decision that the activity is already inside that balance
(``DECISIONS.md`` DEC-M6-ANCHOR-001).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from time import sleep
from typing import Any, Optional

from django.core.exceptions import ValidationError
from django.db import OperationalError, transaction
from django.db.models import Q
from django.utils.crypto import constant_time_compare, salted_hmac

from . import db_conflicts, ledger, ledger_corrections, ledger_mapping, ledger_cutover, posting
from .models import (
    ACCOUNT_TYPE_CHOICES,
    EXPENSE_CLASS_BUSINESS,
    EXPENSE_CLASS_MIXED,
    EXPENSE_CLASS_PERSONAL,
    EvidenceLink,
    ExpenseCapture,
    ExpenseReview,
    FinancialAccount,
    LedgerAccount,
    PostingRecord,
)

DIGEST_SALT = "core.expense_review.preview"
DIGEST_HEX_LENGTH = 64
DEFAULT_PERIOD = "default"
REVIEWED_STATUS = "reviewed"
MAX_CONFIRM_ATTEMPTS = 3

#: Evidence kinds a review binds into its digest and carries as a posting
#: source reference (M5-003): the capture's own current receipt file, or the
#: current receipt its linked client purchase already carries. No other kind is
#: ever previewed or posted here.
EVIDENCE_KIND_CAPTURE_FILE = "expense_receipt_file"
EVIDENCE_KIND_PURCHASE_FILE = "purchase_receipt"

#: Source-reference kinds that prove a linked client purchase (or the capture
#: itself) already stands inside some posted journal entry's evidence.
LINKED_PURCHASE_EVIDENCE_KINDS = (
    "reimbursable_purchase",
    "m2_purchase",
    "reviewed_purchase",
    "purchase",
)

#: Actual FinancialAccount.account_type choices accepted as funding sources.
VALID_ACCOUNT_TYPES = frozenset(dict(ACCOUNT_TYPE_CHOICES))
VALID_OWNERSHIP = ("business", "personal")


class ExpenseReviewError(ValidationError):
    """Raised when an expense review cannot be prepared or confirmed."""


@dataclass(frozen=True)
class ExpenseReviewPlan:
    """Read-only preview handed to the confirmation step.

    ``accounts`` holds every ledger account referenced by the preview
    (funding link, expense category, and any line accounts) for rendering.
    ``reconciliations`` are the overlapping reconciliation rows and
    ``evidence`` is the capture's current receipt (or the current receipt its
    linked client purchase carries), named by ``evidence_kind``. ``digest`` pins
    the exact content that the confirm step must re-derive. ``expense_ledger``
    and the funding ledger link may both be absent for the no-category
    cases described in ``_validate_expense_ledger``.
    """

    capture: ExpenseCapture
    funding_account: FinancialAccount
    expense_ledger: Optional[LedgerAccount]
    classification: str
    business_cents: int
    personal_cents: int
    lines: tuple
    accounts: tuple
    reconciliations: tuple
    evidence: Optional[Any]
    evidence_kind: Optional[str]
    digest: str


def prepare_expense_review(
    capture_id,
    *,
    classification,
    funding_account_id,
    expense_ledger_id,
    business_cents,
    personal_cents,
) -> ExpenseReviewPlan:
    """Validate an expense review request and build its read-only preview.

    This is the explicit prepare entry point: it loads the capture, the
    funding account, and the optional expense ledger account, validates them,
    and only then ensures the accepted chart exists before any preview line
    is derived. It never posts anything.
    """
    capture, funding_account, expense_ledger = _load_review_inputs(
        capture_id,
        classification=classification,
        funding_account_id=funding_account_id,
        expense_ledger_id=expense_ledger_id,
        business_cents=business_cents,
        personal_cents=personal_cents,
    )

    # Explicit prepare: the accepted chart must exist before any preview line
    # is derived. The read-only build itself performs no chart mutation.
    ledger.ensure_chart()

    return _build_expense_review(
        capture,
        funding_account,
        expense_ledger,
        classification,
        business_cents,
        personal_cents,
    )


def _load_review_inputs(
    capture_id,
    *,
    classification,
    funding_account_id,
    expense_ledger_id,
    business_cents,
    personal_cents,
):
    """Shared read-only loader: fetch the rows and run every validation.

    Prepare and confirm both call this so the confirm step validates exactly
    what the preview validated, on freshly loaded rows. A capture linked to a
    client purchase is validated against the same compatibility rules the pages
    report (``purchase_review_blocker``) and, when the link is compatible, may
    only be reviewed as wholly business.
    """
    capture = ExpenseCapture.objects.filter(pk=capture_id).first()
    if capture is None:
        raise ExpenseReviewError(f"Expense capture {capture_id} does not exist.")

    funding_account = FinancialAccount.objects.filter(pk=funding_account_id).first()
    if funding_account is None:
        raise ExpenseReviewError(f"Funding account {funding_account_id} does not exist.")

    if expense_ledger_id is None:
        expense_ledger = None
    else:
        expense_ledger = LedgerAccount.objects.filter(pk=expense_ledger_id).first()
        if expense_ledger is None:
            raise ExpenseReviewError(
                f"Expense ledger account {expense_ledger_id} does not exist."
            )

    _validate_capture(capture)
    _validate_split(capture, classification, business_cents, personal_cents)
    if capture.linked_purchase_id is not None:
        _validate_linked_purchase_review(capture, classification, business_cents, personal_cents)
    _validate_funding_account(funding_account, capture)
    _validate_expense_ledger(expense_ledger, capture, business_cents)

    return capture, funding_account, expense_ledger


def purchase_review_blocker(capture: ExpenseCapture) -> Optional[str]:
    """Plain-language reason a capture linked to a client purchase cannot be
    reviewed here yet, or ``None`` when the link supports one.

    A linked capture is only reviewable when the capture and the purchase still
    describe one and the same purchase (the capture's own date and amount are
    immutable), the capture records the business purpose the review would post,
    and the purchase carries no billing or journal-evidence history of its own:
    no allocation history (a draft or final invoice it is, or was, billed on),
    no historical invoice coverage, and no journal evidence naming this capture
    or that purchase on any posted entry — neither a materialized
    ``EvidenceLink`` nor the original source references ``post_event`` stores in
    the posting's ``evidence_refs`` or its entry's ``source_refs`` before any
    link was appended. Anything ambiguous stays in
    Needs Review with the specific reason named here, and the capture's postings
    for its own event are a separate guard in ``_validate_capture``. Read-only.
    """
    purchase = capture.linked_purchase
    if purchase is None:
        return None

    if purchase.purchase_date != capture.capture_date or purchase.amount_cents != capture.amount_cents:
        return (
            f"This capture is linked to client purchase #{purchase.pk}, whose "
            f"purchase date {purchase.purchase_date} and amount "
            f"{purchase.amount_cents} cents do not match this capture's date "
            f"{capture.capture_date} and amount {capture.amount_cents} cents. A "
            "capture's date and amount are never rewritten, so the linked "
            "purchase has to be corrected through the auditable purchase "
            "correction path first. This capture stays in Needs Review."
        )

    if not (capture.business_purpose or "").strip():
        return (
            f"This capture is linked to client purchase #{purchase.pk}, and a "
            "linked purchase is only reviewed as a business expense — but no "
            "business purpose is recorded on this capture. Record what the "
            "purchase was for first. It stays in Needs Review until then."
        )

    if purchase.allocations.exists():
        return (
            f"Client purchase #{purchase.pk} already has invoice allocation "
            "history: a draft or final invoice it is, or was, billed on. This "
            f"capture #{capture.pk} cannot post a second expense for billing "
            "that already exists. Review the existing billing before reviewing "
            "this capture; it stays in Needs Review."
        )

    if purchase.legacy_invoices.exists():
        return (
            f"Client purchase #{purchase.pk} is named by historical invoice "
            "records, so its billing history is not settled. Invoice coverage "
            "alone never proves what was actually billed or recovered, so no "
            f"expense is posted for capture #{capture.pk} until that history is "
            "reviewed. It stays in Needs Review."
        )

    evidence_link = (
        EvidenceLink.objects.filter(
            Q(kind="expense_capture", ref=str(capture.pk))
            | Q(kind__in=LINKED_PURCHASE_EVIDENCE_KINDS, ref=str(purchase.pk))
        )
        .select_related("posting_record")
        .first()
    )
    if evidence_link is not None:
        record = evidence_link.posting_record
        whose = (
            "This capture"
            if evidence_link.kind == "expense_capture"
            else f"Client purchase #{purchase.pk}"
        )
        return (
            f"{whose} is already attached as evidence to posted journal event "
            f"{record.event_key} revision {record.revision}. That history is "
            "already in the books: it is corrected through the auditable "
            f"correction path, never reviewed a second time. Capture "
            f"#{capture.pk} stays in Needs Review."
        )

    # No materialized EvidenceLink names this capture or purchase. That is not
    # proof the purchase is unposted: post_event persists the original source
    # references in the posting record's evidence_refs and its entry's
    # source_refs, and EvidenceLink rows are only materialized afterwards by
    # attach_evidence. So inspect those original stored lists directly. Any
    # posted record already naming this capture or the linked purchase under
    # the same kind/ref pairs the query above uses is the same already-in-the-
    # books case and stays in Needs Review. Malformed stored refs (not a dict,
    # or missing a kind or a ref) are ignored.
    capture_ref_pair = ("expense_capture", str(capture.pk))
    purchase_ref_pairs = {
        (kind, str(purchase.pk)) for kind in LINKED_PURCHASE_EVIDENCE_KINDS
    }
    for record in PostingRecord.objects.select_related("entry").iterator():
        stored_refs = list(record.evidence_refs or [])
        if record.entry is not None:
            stored_refs.extend(record.entry.source_refs or [])
        whose = None
        for ref in stored_refs:
            if not isinstance(ref, dict):
                continue
            kind = ref.get("kind")
            ref_value = ref.get("ref")
            if not kind or not ref_value:
                continue
            pair = (kind, str(ref_value))
            if pair == capture_ref_pair:
                whose = "This capture"
                break
            if pair in purchase_ref_pairs:
                whose = f"Client purchase #{purchase.pk}"
                break
        if whose is not None:
            return (
                f"{whose} is already attached as evidence to posted journal event "
                f"{record.event_key} revision {record.revision}. That history is "
                "already in the books: it is corrected through the auditable "
                f"correction path, never reviewed a second time. Capture "
                f"#{capture.pk} stays in Needs Review."
            )

    return None


def _validate_capture(capture: ExpenseCapture) -> None:
    blocker = purchase_review_blocker(capture)
    if blocker is not None:
        raise ExpenseReviewError(blocker)

    posted = PostingRecord.objects.filter(event_key=capture.derived_event_key).exists()
    reviewed = ExpenseReview.objects.filter(capture_id=capture.pk).exists()
    if posted and not reviewed:
        raise ExpenseReviewError(
            "This capture already has postings without a matching expense "
            "review; correct the existing postings through the auditable "
            "correction path before starting a new review."
        )


def _validate_linked_purchase_review(
    capture: ExpenseCapture,
    classification,
    business_cents,
    personal_cents,
) -> None:
    """A compatible linked purchase is reviewed only as wholly business.

    The purchase already carries the reimbursable identity of this exact
    purchase, so the review may only confirm the whole capture as a business
    expense: any personal part, mixed split or personal classification stays in
    Needs Review instead of posting a partial expense against a purchase that
    client billing may reference as a whole.
    """
    purchase = capture.linked_purchase
    if (
        classification == EXPENSE_CLASS_BUSINESS
        and business_cents == capture.amount_cents
        and personal_cents == 0
    ):
        return
    raise ExpenseReviewError(
        f"Capture {capture.pk} is linked to client purchase {purchase.pk}, so "
        f"it can only be reviewed as wholly business: {capture.amount_cents} "
        "cents business and 0 cents personal. A mixed or personal use of a "
        "linked purchase stays in Needs Review until its billing history is "
        "resolved."
    )


def _validate_split(
    capture: ExpenseCapture,
    classification,
    business_cents,
    personal_cents,
) -> None:
    valid_classes = (EXPENSE_CLASS_BUSINESS, EXPENSE_CLASS_PERSONAL, EXPENSE_CLASS_MIXED)
    if classification not in valid_classes:
        raise ExpenseReviewError(
            "Classification must be one of: " + ", ".join(valid_classes) + "."
        )

    for label, value in (("business_cents", business_cents), ("personal_cents", personal_cents)):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ExpenseReviewError(f"{label} must be an integer number of cents.")
        if value < 0:
            raise ExpenseReviewError(f"{label} cannot be negative.")

    total = business_cents + personal_cents
    if total != capture.amount_cents:
        raise ExpenseReviewError(
            f"Split of {business_cents} + {personal_cents} cents does not match "
            f"the capture amount of {capture.amount_cents} cents."
        )

    if classification == EXPENSE_CLASS_BUSINESS and personal_cents != 0:
        raise ExpenseReviewError(
            "Business classification cannot carry a personal part; use mixed "
            "classification with an exact split instead."
        )
    if classification == EXPENSE_CLASS_PERSONAL and business_cents != 0:
        raise ExpenseReviewError(
            "Personal classification cannot carry a business part; use mixed "
            "classification with an exact split instead."
        )
    if classification == EXPENSE_CLASS_MIXED and (business_cents == 0 or personal_cents == 0):
        raise ExpenseReviewError(
            "Mixed classification requires both a business and a personal part; "
            "use business or personal classification for a single-sided split."
        )

    if business_cents > 0 and not capture.business_purpose:
        raise ExpenseReviewError(
            "A business part requires a recorded business purpose before the "
            "review can be prepared."
        )


def _validate_funding_account(funding_account: FinancialAccount, capture: ExpenseCapture) -> None:
    if not funding_account.is_active:
        raise ExpenseReviewError(
            f"Funding account {funding_account.name} is not active and cannot "
            "fund an expense review."
        )
    if funding_account.account_type not in VALID_ACCOUNT_TYPES:
        raise ExpenseReviewError(
            f"Funding account {funding_account.name} has account type "
            f"{funding_account.account_type!r}, which is not an accepted "
            "funding account type."
        )
    if funding_account.ownership not in VALID_OWNERSHIP:
        raise ExpenseReviewError(
            f"Funding account {funding_account.name} has ownership "
            f"{funding_account.ownership!r}, which must be business or "
            "personal before it can fund an expense review."
        )
    if funding_account.currency != capture.currency:
        raise ExpenseReviewError(
            f"Funding account {funding_account.name} currency "
            f"{funding_account.currency} does not match the capture currency "
            f"{capture.currency}."
        )


def _validate_expense_ledger(
    expense_ledger: Optional[LedgerAccount],
    capture: ExpenseCapture,
    business_cents: int,
) -> None:
    """An expense ledger account is required only for a business part.

    The two accepted no-category cases are allowed with ``expense_ledger``
    absent: a personal part funded from a business account (a reviewed owner
    draw) and an audited personal review that posts nothing at all. In both
    cases ``business_cents`` is zero and no expense category is dereferenced.
    """
    if expense_ledger is None:
        if business_cents > 0:
            raise ExpenseReviewError(
                "A business part requires an expense ledger account; a review "
                "without one is only valid when the business part is zero."
            )
        return

    if not expense_ledger.is_active or not expense_ledger.posting_allowed:
        raise ExpenseReviewError(
            f"Expense ledger account {expense_ledger.label} ({expense_ledger.code}) "
            "is not available for posting."
        )
    if expense_ledger.role != "expense":
        raise ExpenseReviewError(
            f"Ledger account {expense_ledger.label} ({expense_ledger.code}) is "
            "not an expense category and cannot carry the expense part."
        )
    if expense_ledger.currency != capture.currency:
        raise ExpenseReviewError(
            f"Expense ledger account {expense_ledger.code} currency "
            f"{expense_ledger.currency} does not match the capture currency "
            f"{capture.currency}."
        )


def _resolve_funding_ledger_account(funding_account: FinancialAccount) -> Optional[LedgerAccount]:
    """Resolve the chart account linked to a funding account, or refuse.

    Personal-ownership funding accounts have no linked ``FA-{pk}`` ledger
    account by design and resolve to ``None``. A business-ownership funding
    account must have its existing ``FA-{pk}`` ledger account pointing at the
    same source account, carrying the (category, role) pair the chart itself
    assigns to that account type via ``ledger._role_for_account``, active,
    posting-allowed, and in the same currency.
    """
    if funding_account.ownership == "personal":
        return None

    resolved = ledger._role_for_account(funding_account)
    if resolved is None:
        raise ExpenseReviewError(
            f"Funding account {funding_account.name} has account type "
            f"{funding_account.account_type!r}, which the chart does not map "
            "to a ledger role; it cannot fund an expense review."
        )
    expected_category, expected_role = resolved

    ledger_account = LedgerAccount.objects.filter(code=f"FA-{funding_account.pk}").first()
    if ledger_account is None:
        raise ExpenseReviewError(
            f"Funding account {funding_account.name} has no linked ledger "
            f"account (expected code FA-{funding_account.pk})."
        )
    if ledger_account.source_account_id != funding_account.pk:
        raise ExpenseReviewError(
            f"Ledger account {ledger_account.code} is linked to a different "
            f"source account than {funding_account.name}; refusing the link."
        )
    if ledger_account.category != expected_category or ledger_account.role != expected_role:
        raise ExpenseReviewError(
            f"Ledger account {ledger_account.code} must be "
            f"({expected_category}, {expected_role}) for a "
            f"{funding_account.account_type} funding account."
        )
    if not ledger_account.is_active or not ledger_account.posting_allowed:
        raise ExpenseReviewError(
            f"Ledger account {ledger_account.label} ({ledger_account.code}) is "
            "not available for posting."
        )
    if ledger_account.currency != funding_account.currency:
        raise ExpenseReviewError(
            f"Ledger account {ledger_account.code} currency "
            f"{ledger_account.currency} does not match funding account "
            f"{funding_account.name} currency {funding_account.currency}."
        )
    return ledger_account


def _funding_checkpoint_state(funding_account: FinancialAccount) -> Optional[dict]:
    """The funding account's current opening checkpoint, through the single
    accepted read (``ledger_cutover.current_checkpoint_state``).

    ``None`` means the account has no opening lineage at all. The normalized
    form is what the digest binds, so a newly confirmed, corrected or re-anchored
    checkpoint changes the preview instead of letting a stale preview post
    against a moved anchor. Read-only: nothing here posts, links or charts.
    """
    state = ledger_cutover.current_checkpoint_state(funding_account)
    if state is None:
        return None
    return {
        "revision": state["revision"],
        "has_journal": state["has_journal"],
        "is_checkpoint": state["is_checkpoint"],
        "closing_date": state["closing_date"].isoformat() if state["closing_date"] else None,
        "closing_balance_cents": state["closing_balance_cents"],
    }


def _pre_anchor_blocker(
    capture: ExpenseCapture,
    funding_account: FinancialAccount,
    funding_ledger: Optional[LedgerAccount],
    checkpoint: Optional[dict],
) -> Optional[str]:
    """Refuse a new ordinary posting on or before a verified business anchor.

    Only business funding is guarded: a personal-ownership funding account has
    no ledger account of its own in the chart (``_resolve_funding_ledger_account``
    resolves it to ``None``) and settles against Owner Contribution, so its
    review never moves that account's verified ledger balance. A business-funded
    capture dated on or before the account's current checkpoint closing date
    would post inside the already-verified window: pre-anchor history waits for
    the reviewed historical backfill path, exactly as the accepted receipt review
    refuses it (``core.historical_batch``).
    """
    if funding_ledger is None or checkpoint is None:
        return None
    if not checkpoint["is_checkpoint"] or checkpoint["closing_date"] is None:
        return None
    if capture.capture_date > date.fromisoformat(checkpoint["closing_date"]):
        return None
    return (
        f"{capture.capture_date} is on or before the verified opening "
        f"checkpoint of {funding_account.name} (checkpoint revision "
        f"{checkpoint['revision']} closes {checkpoint['closing_date']}). "
        "History that lands inside an already-verified window is never posted "
        "as a new ordinary entry: it is posted through the reviewed historical "
        "backfill path for that account, so the verified opening balance stays "
        "truthful. This capture stays in Needs Review and nothing was posted."
    )


def _preview_evidence(capture: ExpenseCapture):
    """The receipt evidence this review previews and posts, with its kind.

    The capture's own current receipt file first; otherwise the current receipt
    its linked client purchase already carries (a ``ReceiptDocument`` — the same
    protected stored file client billing uses). Nothing else is ever read as
    evidence here, and nothing is copied, rewritten or written.
    """
    evidence = capture.current_evidence
    if evidence is not None:
        return evidence, EVIDENCE_KIND_CAPTURE_FILE
    purchase = capture.linked_purchase
    if purchase is not None:
        receipt = purchase.current_receipt
        if receipt is not None:
            return receipt, EVIDENCE_KIND_PURCHASE_FILE
    return None, None


def _build_expense_review(
    capture: ExpenseCapture,
    funding_account: FinancialAccount,
    expense_ledger: Optional[LedgerAccount],
    classification: str,
    business_cents: int,
    personal_cents: int,
) -> ExpenseReviewPlan:
    """Build the read-only preview plan from already-validated rows.

    Read-only: performs no writes of any kind. The confirm step calls the
    same loader and this same builder with the confirmed inputs and posts
    exactly the ``plan.lines`` it re-derives, after matching ``plan.digest``.
    Chart-level refusals from the posting and correction layers are converted
    to ``ExpenseReviewError`` so the review boundary has one error type, as is
    the M4 pre-anchor guard that sends business-funded history inside a verified
    checkpoint window to the reviewed backfill path.
    """
    funding_ledger = _resolve_funding_ledger_account(funding_account)

    # The account's current anchor is read before any line is derived: a new
    # ordinary posting may not land on or before a verified business checkpoint.
    checkpoint = _funding_checkpoint_state(funding_account)
    pre_anchor = _pre_anchor_blocker(capture, funding_account, funding_ledger, checkpoint)
    if pre_anchor is not None:
        raise ExpenseReviewError(pre_anchor)

    lines = ledger_mapping.expense_purchase_lines(
        funding_account=funding_account,
        expense_ledger_code=expense_ledger.code if expense_ledger is not None else None,
        business_cents=business_cents,
        personal_cents=personal_cents,
        currency=capture.currency,
        funding_ledger_resolver=lambda account: funding_ledger,
    )

    if lines:
        try:
            posting._validate_lines(lines, capture.currency, DEFAULT_PERIOD)
        except posting.PostingError as exc:
            raise ExpenseReviewError(str(exc)) from exc

    reconciliations = tuple(
        ledger_corrections._overlapping_reconciliations(
            [funding_account.pk],
            capture.capture_date,
            capture.capture_date,
            DEFAULT_PERIOD,
        )
    )
    try:
        ledger_corrections._refuse_locked_periods(list(reconciliations))
    except ledger_corrections.LedgerCorrectionBlocked as exc:
        raise ExpenseReviewError(str(exc)) from exc

    account_ids = {line.account_id for line in lines}
    if funding_ledger is not None:
        account_ids.add(funding_ledger.pk)
    if expense_ledger is not None:
        account_ids.add(expense_ledger.pk)
    accounts = tuple(
        LedgerAccount.objects.filter(pk__in=account_ids).order_by("code")
    )
    accounts_by_id = {account.pk: account for account in accounts}

    evidence, evidence_kind = _preview_evidence(capture)
    digest = _preview_digest(
        capture=capture,
        funding_account=funding_account,
        expense_ledger=expense_ledger,
        funding_ledger=funding_ledger,
        classification=classification,
        business_cents=business_cents,
        personal_cents=personal_cents,
        lines=lines,
        accounts=accounts,
        accounts_by_id=accounts_by_id,
        reconciliations=reconciliations,
        evidence=evidence,
        evidence_kind=evidence_kind,
        purchase=capture.linked_purchase,
        checkpoint=checkpoint,
    )

    return ExpenseReviewPlan(
        capture=capture,
        funding_account=funding_account,
        expense_ledger=expense_ledger,
        classification=classification,
        business_cents=business_cents,
        personal_cents=personal_cents,
        lines=tuple(lines),
        accounts=accounts,
        reconciliations=reconciliations,
        evidence=evidence,
        evidence_kind=evidence_kind,
        digest=digest,
    )


def confirm_expense_review(
    capture_id,
    *,
    classification,
    funding_account_id,
    expense_ledger_id,
    business_cents,
    personal_cents,
    actor,
    expected_digest,
) -> ExpenseReview:
    """Confirm one expense review: re-derive the preview and post it once.

    The confirm step performs no chart mutation (no ``ensure_chart``): it
    reloads fresh rows through the same read-only loader and builder used by
    ``prepare_expense_review``, compares the re-derived digest against
    ``expected_digest`` with a constant-time comparison, and posts exactly
    the previewed lines inside a single transaction. A same-facts replay of
    an already confirmed review returns the stored review; changed facts are
    refused as a conflict. Serialization conflicts are retried with a bounded
    number of attempts, each attempt unwinding and rebuilding from scratch.
    """
    _validate_digest(expected_digest)

    last_conflict: Optional[OperationalError] = None
    for _attempt in range(MAX_CONFIRM_ATTEMPTS):
        try:
            with transaction.atomic():
                return _confirm_expense_review_once(
                    capture_id,
                    classification=classification,
                    funding_account_id=funding_account_id,
                    expense_ledger_id=expense_ledger_id,
                    business_cents=business_cents,
                    personal_cents=personal_cents,
                    actor=actor,
                    expected_digest=expected_digest,
                )
        except OperationalError as exc:
            if not db_conflicts.is_serialization_conflict(exc):
                raise
            last_conflict = exc
            # The atomic block above has already unwound; back off briefly so a
            # retry does not immediately re-collide with the winning writer.
            if _attempt + 1 < MAX_CONFIRM_ATTEMPTS:
                sleep(0.025 * (2 ** _attempt))

    raise ExpenseReviewError(
        "Expense review confirmation kept conflicting with concurrent writes; "
        "reload the review and confirm again."
    ) from last_conflict


def _confirm_expense_review_once(
    capture_id,
    *,
    classification,
    funding_account_id,
    expense_ledger_id,
    business_cents,
    personal_cents,
    actor,
    expected_digest,
) -> ExpenseReview:
    """One complete confirm attempt: replay check, validation, build, post.

    Runs inside the caller's ``transaction.atomic`` block so every write
    below is atomic and any failure unwinds the whole attempt.
    """
    capture = ExpenseCapture.objects.filter(pk=capture_id).first()
    if capture is None:
        raise ExpenseReviewError(f"Expense capture {capture_id} does not exist.")

    # Same-facts replay check happens before the current validation: a replay
    # only returns the stored review when the digest matches in constant time
    # AND the submitted facts are exactly equal to the stored review's facts.
    # A digest alone is not enough — a stale digest paired with changed
    # classification, funding account, expense ledger, or split amounts must be
    # refused as a conflict instead of replaying the stored row.
    existing = ExpenseReview.objects.filter(capture_id=capture.pk).first()
    if existing is not None:
        stored_facts = (
            existing.classification,
            existing.funding_account_id,
            existing.expense_ledger_id,
            existing.business_cents,
            existing.personal_cents,
        )
        submitted_facts = (
            classification,
            funding_account_id,
            expense_ledger_id,
            business_cents,
            personal_cents,
        )
        if (
            existing.preview_digest
            and constant_time_compare(existing.preview_digest, expected_digest)
            and submitted_facts == stored_facts
        ):
            return existing
        raise ExpenseReviewError(
            "This capture already has a confirmed expense review and the "
            "proposed facts differ from it; correct the review through the "
            "auditable correction path instead of confirming again."
        )

    capture, funding_account, expense_ledger = _load_review_inputs(
        capture_id,
        classification=classification,
        funding_account_id=funding_account_id,
        expense_ledger_id=expense_ledger_id,
        business_cents=business_cents,
        personal_cents=personal_cents,
    )

    # Rebuild the read-only plan from freshly loaded rows; no ensure_chart.
    plan = _build_expense_review(
        capture,
        funding_account,
        expense_ledger,
        classification,
        business_cents,
        personal_cents,
    )

    if not constant_time_compare(plan.digest, expected_digest):
        raise ExpenseReviewError(
            "The expense review preview changed since it was shown; nothing "
            "was posted. Re-prepare the review and confirm the new preview."
        )

    source_refs = [{"kind": "expense_capture", "ref": str(capture_id)}]
    if plan.capture.linked_purchase_id is not None:
        # The linked client purchase identity this review reuses (M5-003): the
        # posting names the same reimbursable purchase the capture stands for.
        source_refs.append(
            {"kind": "reimbursable_purchase", "ref": str(plan.capture.linked_purchase_id)}
        )
    if plan.evidence is not None:
        # The exact evidence row and kind the preview bound: the capture's own
        # receipt file, or the purchase's current receipt.
        source_refs.append({"kind": plan.evidence_kind, "ref": str(plan.evidence.pk)})

    no_business_posting = not plan.lines
    reason = "Owner confirmed expense review"
    try:
        result = posting.post_event(
            event_key=plan.capture.derived_event_key,
            revision=1,
            currency=plan.capture.currency,
            economic_date=plan.capture.capture_date,
            actor=actor,
            reason=reason,
            lines=list(plan.lines),
            no_business_posting=no_business_posting,
            source_refs=source_refs,
        )
    except posting.PostingError as exc:
        raise ExpenseReviewError(str(exc)) from exc

    if result is None or result.posting_record_id is None:
        raise ExpenseReviewError(
            "The posting layer did not return a posting record id; the expense "
            "review was not recorded."
        )

    review = ExpenseReview.objects.create(
        capture=plan.capture,
        capture_amount_cents=plan.capture.amount_cents,
        currency=plan.capture.currency,
        classification=plan.classification,
        business_cents=plan.business_cents,
        personal_cents=plan.personal_cents,
        funding_account=plan.funding_account,
        funding_ownership=plan.funding_account.ownership,
        expense_ledger=plan.expense_ledger,
        no_business_posting=no_business_posting,
        preview_digest=plan.digest,
        event_key=plan.capture.derived_event_key,
        revision=1,
        posting_record_id=result.posting_record_id,
        reviewed_by=actor,
    )

    plan.capture.review_status = REVIEWED_STATUS
    plan.capture.save(update_fields=["review_status"])

    if plan.reconciliations:
        ledger_corrections._mark_recheck(list(plan.reconciliations), DEFAULT_PERIOD)
        codes = sorted({account.code for account in plan.accounts})
        ledger_corrections._record_impact(
            plan.capture.derived_event_key,
            1,
            "expense_review",
            actor,
            reason,
            codes,
            plan.capture.capture_date,
            plan.capture.capture_date,
            DEFAULT_PERIOD,
        )

    return review


def _validate_digest(expected_digest) -> None:
    if (
        not isinstance(expected_digest, str)
        or len(expected_digest) != DIGEST_HEX_LENGTH
        or any(char not in "0123456789abcdef" for char in expected_digest.lower())
    ):
        raise ExpenseReviewError(
            "expected_digest must be the 64-character hexadecimal preview "
            "digest from the review plan."
        )


def _account_identity(account: Optional[LedgerAccount]):
    """Canonical identity of a previewed ledger account, bound into the digest."""
    if account is None:
        return None
    return {
        "id": account.pk,
        "code": account.code,
        "label": account.label,
        "role": account.role,
        "category": account.category,
        "currency": account.currency,
        "is_active": account.is_active,
        "posting_allowed": account.posting_allowed,
    }


def _purchase_identity(purchase) -> Optional[dict]:
    """Canonical identity of the linked client purchase, bound into the digest.

    ``None`` for an unlinked capture. A linked purchase whose client, engagement,
    date, amount or recorded facts changed since the preview is a changed fact:
    the preview has to be re-prepared rather than confirmed against a different
    purchase than the one the owner was shown.
    """
    if purchase is None:
        return None
    return {
        "id": purchase.pk,
        "client_id": purchase.client_id,
        "engagement_id": purchase.engagement_id,
        "purchase_date": str(purchase.purchase_date),
        "amount_cents": purchase.amount_cents,
        "vendor": purchase.vendor,
        "description": purchase.description,
        "business_purpose": purchase.business_purpose,
    }


def _preview_digest(
    *,
    capture: ExpenseCapture,
    funding_account: FinancialAccount,
    expense_ledger: Optional[LedgerAccount],
    funding_ledger: Optional[LedgerAccount],
    classification: str,
    business_cents: int,
    personal_cents: int,
    lines,
    accounts,
    accounts_by_id,
    reconciliations,
    evidence,
    evidence_kind,
    purchase,
    checkpoint,
) -> str:
    """Salted HMAC (explicit SHA-256, 64 hex characters) over the preview.

    Every previewed account's identity (code, label, role, category, currency,
    and posting status), the bound evidence row's kind, primary key and file
    hash, the linked client purchase's identity, the funding account's current
    opening checkpoint revision and closing date, and every overlapping
    reconciliation row's period and status are bound into the payload, so a
    renamed, deactivated, re-linked or newly reconciled account, a replaced
    receipt, a moved purchase identity or a re-anchored checkpoint all change
    the digest.
    """
    payload = {
        "capture": {
            "id": capture.pk,
            "event_key": capture.derived_event_key,
            "capture_date": str(capture.capture_date),
            "amount_cents": capture.amount_cents,
            "currency": capture.currency,
            "business_purpose": capture.business_purpose,
            "vendor": capture.vendor,
            "description": capture.description,
        },
        "evidence": {
            "id": evidence.pk if evidence is not None else None,
            "kind": evidence_kind,
            "sha256_hex": evidence.sha256_hex if evidence is not None else None,
        },
        "linked_purchase": _purchase_identity(purchase),
        "funding_account": {
            "id": funding_account.pk,
            "name": funding_account.name,
            "account_type": funding_account.account_type,
            "ownership": funding_account.ownership,
            "currency": funding_account.currency,
            "is_active": funding_account.is_active,
        },
        "funding_checkpoint": checkpoint,
        "expense_ledger": _account_identity(expense_ledger),
        "funding_ledger": _account_identity(funding_ledger),
        "classification": classification,
        "business_cents": business_cents,
        "personal_cents": personal_cents,
        "lines": [
            {
                "account_id": line.account_id,
                "direction": line.direction,
                "amount_cents": line.amount_cents,
                "currency": line.currency,
                "memo": line.memo,
                "account": _account_identity(accounts_by_id.get(line.account_id)),
            }
            for line in lines
        ],
        "accounts": [_account_identity(account) for account in accounts],
        "reconciliations": [
            {
                "id": row.pk,
                "status": row.status,
                "period": getattr(row, "period", DEFAULT_PERIOD),
            }
            for row in reconciliations
        ],
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return salted_hmac(DIGEST_SALT, canonical, algorithm="sha256").hexdigest()
