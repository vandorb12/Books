"""Read-only derived facts that make refund and billing review visible (M5-006).

Controlling documents: M5_004_TICKET.md ("where a prior refund or issued billing
conflicts, show the specific conflict and retain authoritative prior history"),
M5_ROADMAP.md (a case the frozen contracts cannot resolve stays in Needs Review),
M0_ACCOUNTING_CONTRACT.md (Corrections), M0_POSTING_RULES.md (source preservation),
V1_PORTABILITY.md (stable IDs, exact source links, correction history) and AGENTS.md
rules 5-7 (reports are derived views, not sources of truth).

Why this seam exists
--------------------
M5-004 records vendor refunds and auditable expense corrections, and the M5 billing
blocker (``core.purchases.purchase_billing_blocker``) already refuses to bill a
linked expense that no longer stands as one wholly business charge. Until now those
rows and that reason were readable only on the pages that write them and on the
invoice draft's expense step. An owner looking at the expense queue, at one capture,
or at the client purchase itself saw a reviewed expense with no trace of the refund
that changed it — the opposite of the mission, which is that a review item must be
visible where the owner is already looking.

This module composes the already-recorded facts into page-ready answers. It reads
through the same read-only services the write paths use (``expense_refunds
.refund_capacity``, ``purchases.purchase_billing_blocker``) so the expense queue, the
capture page, the purchase page and the billing guard can never disagree about what
was recorded. The capture page's "add to client billing" link is offered on the same
current recorded basis the reimbursement service links on
(``purchases.review_billing_blocker``), so a mixed review corrected to wholly business
is rechargeable where the owner is looking, and a wholly business review corrected to
mixed no longer offers a link the books cannot honour.

Boundary: this module writes nothing and decides nothing new. It posts, corrects,
refunds, reserves and releases nothing, opens no billing, and never touches an issued
invoice, its allocations or its rendered PDF. Where the frozen contracts cannot
resolve a mixed-use recoverable or a refund-adjacent billing, the answer here is the
answer the services already give: Needs Review, with the specific recorded facts named.
"""

from django.db.models import Case, Count, IntegerField, Sum, When

from .models import (
    EXPENSE_REVIEW_NEEDS_REVIEW,
    INVOICE_STATUS_FINALIZED,
    INVOICE_STATUS_SUBMITTED,
    ExpenseCapture,
    ExpenseCorrection,
    ExpenseRefund,
    ReimbursablePurchase,
)

ISSUED_STATUSES = (INVOICE_STATUS_FINALIZED, INVOICE_STATUS_SUBMITTED)


# --- One expense capture -----------------------------------------------------


def recorded_corrections(capture_id) -> list[ExpenseCorrection]:
    """Every auditable correction recorded against this capture's review, oldest first.

    Read-only. A reviewed decision is never edited, so each correction is an appended
    row: showing them all in order is what keeps the history auditable, and the newest
    one is the current basis the refund and billing answers measure against. A capture
    with no review has no corrections, and none is ever inferred.
    """
    return list(
        ExpenseCorrection.objects
        .filter(review__capture_id=capture_id)
        .select_related(
            "review", "review__capture", "funding_account", "expense_ledger",
            "posting_record", "target_posting",
        )
        .order_by("effective_date", "pk")
    )


# --- Issued billing and the billing guard -------------------------------------


def issued_billing_rows(purchase) -> list[dict]:
    """The billing this purchase already stands on, as recorded rows.

    An allocation on a finalized or submitted invoice, or a reviewed legacy archive
    that covered this purchase, is issued billing: the M5 refund service marks a
    refund against such a purchase ``billing_review_required`` instead of adjusting
    it, and nothing here re-opens it. A purchase reserved only on a draft is not
    issued billing: the billing guard still refuses to finalize that draft, so the
    draft case is reported as blocked, not as issued. Read-only.
    """
    rows = [
        {"invoice": alloc.invoice, "label": f"invoice #{alloc.invoice_id}",
         "detail_url": None}
        for alloc in purchase.allocations.select_related("invoice")
        if alloc.invoice.status in ISSUED_STATUSES
    ]
    rows.extend(
        {"invoice": None, "label": f"reviewed legacy invoice {archive.number or archive.original_id}",
         "detail_url": None}
        for archive in purchase.legacy_invoices.filter(reviewed_at__isnull=False)
    )
    return rows


def purchase_billing_answer(purchase) -> dict:
    """What this purchase's own recorded facts say about billing it.

    ``blocker`` is the plain-language reason the billing guard would refuse this
    purchase, or ``None``. When the purchase is already on issued billing the guard's
    "cannot be added to an invoice" wording is not the truth the owner needs — that
    billing stands and is never adjusted — so ``blocker`` is ``None``, the issued rows
    are returned instead, and ``review_item`` says whether the linked expense records
    a fact (a refund, a corrected split, an ambiguous posting chain) the owner still
    has to decide about. Read-only, re-read from the database on every call.
    """
    from .purchases import purchase_billing_blocker

    issued = issued_billing_rows(purchase)
    blocker = purchase_billing_blocker(purchase)
    return {
        "purchase": purchase,
        "issued": issued,
        "blocker": blocker if not issued else None,
        "blocked": blocker is not None and not issued,
        "review_item": blocker is not None,
        "billing_review_required": any(
            refund.billing_review_required
            for refund in ExpenseRefund.objects.filter(
                review__capture__linked_purchase_id=purchase.pk,
            )
        ),
    }


def billing_blocker_for_capture(capture) -> str | None:
    """Why the client purchase linked to this capture cannot be billed yet, or ``None``.

    This is the same answer ``allocate_purchases_to_draft`` and ``finalize_invoice``
    enforce, re-read from the database, so the capture page and the billing guard
    cannot disagree. A capture with no linked purchase has nothing blocked, and a
    purchase already on issued billing is reported by ``issued_billing_rows`` instead.
    Read-only.
    """
    if capture is None or capture.linked_purchase_id is None:
        return None
    return purchase_billing_answer(capture.linked_purchase)["blocker"]


def reimbursement_answer(capture) -> dict:
    """Whether this capture may be added to client billing now, and why not.

    This is the same current recorded basis the reimbursement service links on and
    the billing guard refuses on — the confirmed review, or its latest auditable
    correction when one was recorded — read through
    ``core.purchases.review_billing_blocker`` with the capture's own gross amount.
    A page that instead mirrored the original reviewed row would offer the billing
    link for an expense a correction has since moved away from wholly business, and
    hide it for one a correction has since made reimbursable.

    ``reason`` is named only for a reviewed, unlinked capture the current basis
    refuses: an unreviewed capture is answered on this page by the review path, and
    a capture already linked to a client purchase is answered by that purchase's own
    billing rows (``billing_blocker_for_capture``). Read-only: deciding whether to
    offer the link writes, posts, corrects and releases nothing.
    """
    from .purchases import review_billing_blocker, review_billing_blocker_reason

    review = getattr(capture, "expense_review", None)
    if review is None or capture.linked_purchase_id is not None:
        return {"available": False, "reason": None}
    blocked = review_billing_blocker(capture, review, capture.amount_cents)
    if blocked is None:
        return {"available": True, "reason": None}
    return {"available": False, "reason": review_billing_blocker_reason(blocked)}


def capture_expense_facts(capture) -> dict:
    """What this capture's page must show about refunds, corrections and billing.

    ``refund_state`` is ``expense_refunds.refund_capacity``: the current recorded basis
    (the reviewed decision or its latest auditable correction), what has already been
    refunded in total and in each part, what is still unrefunded, and the refund rows
    themselves. ``None`` when no accepted review exists to measure against — an
    unreviewed capture has no refund capacity to state, and none is invented for it.
    ``reimbursement`` is ``reimbursement_answer``: whether the client billing link this
    page offers is one the recorded facts currently support. ``current_posting`` is the
    posting record that basis stands on — the journal entry the books currently hold for
    this expense, or a no-post decision with no entry behind it. It is taken from the
    basis, not from the first review, so a later correction that reversed a posted
    expense to no-post, or that posted an expense first recorded as no-post, is described
    as the books now record it.
    """
    from .expense_refunds import refund_capacity

    state = refund_capacity(capture.pk)
    billing = (purchase_billing_answer(capture.linked_purchase)
               if capture.linked_purchase_id is not None else None)
    return {
        "capture": capture,
        "review": getattr(capture, "expense_review", None),
        "refund_state": state,
        "billing_review_required": bool(
            state and any(refund.billing_review_required for refund in state["refunds"])
        ),
        "corrections": recorded_corrections(capture.pk),
        "billing": billing,
        "billing_blocker": billing["blocker"] if billing else None,
        "issued_billing": billing["issued"] if billing else [],
        "reimbursement": reimbursement_answer(capture),
        "current_posting": state["posting"] if state else None,
    }


# --- The expense queue -------------------------------------------------------


def capture_queue_rows(captures) -> list[dict]:
    """One row per capture, in the order the queue returns them.

    Each row is ``{capture, needs_review, review_item, refund_count, refunded_cents,
    billing_review_required, issued_billing, blocked_reason}``. Refund totals come from
    one aggregate query over the whole queue, so a page of captures does not become a
    query per capture. The billing answer is re-read per linked purchase, because it is
    the same answer the billing guard gives and it must not be cached from an earlier
    page view. Read-only.
    """
    capture_ids = [capture.pk for capture in captures]
    totals = {}
    if capture_ids:
        totals = {
            row["review__capture_id"]: row
            for row in (
                ExpenseRefund.objects
                .filter(review__capture_id__in=capture_ids)
                .values("review__capture_id")
                .annotate(
                    refund_count=Count("pk"),
                    refunded_cents=Sum("amount_cents"),
                    billing_review_count=Sum(
                        Case(When(billing_review_required=True, then=1),
                             default=0, output_field=IntegerField()),
                    ),
                )
            )
        }

    rows = []
    for capture in captures:
        totals_row = totals.get(capture.pk)
        billing = (purchase_billing_answer(capture.linked_purchase)
                   if capture.linked_purchase_id is not None else None)
        rows.append({
            "capture": capture,
            "needs_review": capture.review_status == EXPENSE_REVIEW_NEEDS_REVIEW,
            # The queue's own membership test: this capture is a Needs Review item
            # because its review is not confirmed yet, because a recorded refund
            # touches issued client billing, or because its linked purchase is
            # currently blocked from billing. It is the same test
            # ``core.expenses.get_needs_review_captures`` applies, from the same
            # recorded rows, so the count on this page and the highlighting of
            # these rows cannot drift apart.
            "review_item": (
                capture.review_status == EXPENSE_REVIEW_NEEDS_REVIEW
                or bool(totals_row and totals_row["billing_review_count"])
                or (billing["review_item"] if billing else False)
            ),
            "refund_count": totals_row["refund_count"] if totals_row else 0,
            "refunded_cents": (totals_row["refunded_cents"] or 0) if totals_row else 0,
            "billing_review_required": bool(totals_row and totals_row["billing_review_count"]),
            "issued_billing": billing["issued"] if billing else [],
            "blocked_reason": billing["blocker"] if billing else None,
        })
    return rows


# --- Client purchases --------------------------------------------------------


def purchase_expense_facts(purchase) -> dict | None:
    """The linked expense side of a client purchase, or ``None`` when it has none.

    A purchase captured through M2, before M5 existed, may have no capture at all; an
    unreviewed capture has no review, refund or correction rows. Nothing here infers a
    split, a refund or a posting that was never recorded. Read-only.
    """
    try:
        capture = purchase.expense_capture
    except ExpenseCapture.DoesNotExist:
        return None
    facts = capture_expense_facts(capture)
    facts["purchase"] = purchase
    return facts


def blocked_purchase_facts(purchases) -> dict[int, str]:
    """``{purchase_pk: reason}`` for purchases their own records block from billing.

    Purchases with no linked reviewed expense are simply not in the result: an
    unreviewed historical M2 purchase keeps its accepted M2 billing behaviour. Nor are
    purchases already on issued billing: that billing stands, and a refund that touches
    it is already marked ``billing_review_required`` on its own recorded row. Read-only.
    """
    return {
        purchase.pk: answer["blocker"]
        for purchase in purchases
        if (answer := purchase_billing_answer(purchase))["blocker"] is not None
    }


def blocked_unbilled_purchases() -> list[dict]:
    """Unbilled client purchases that cannot be billed yet, with their reasons.

    "Unbilled" is the same definition the invoice expense step uses: no allocation row
    at all, and no reviewed legacy archive that already covered the purchase. A purchase
    already on issued billing is not listed here — issued billing is never re-opened by
    this view, and a refund that touches it is already marked ``billing_review_required``
    on its own recorded row. Read-only.
    """
    candidates = (
        ReimbursablePurchase.objects
        .filter(allocations=None, legacy_invoices__isnull=True)
        .select_related("client", "engagement")
        .order_by("-purchase_date", "-created_at")
    )
    blocked = []
    for purchase in candidates:
        answer = purchase_billing_answer(purchase)
        if answer["blocker"] is not None:
            blocked.append({"purchase": purchase, "reason": answer["blocker"]})
    return blocked
