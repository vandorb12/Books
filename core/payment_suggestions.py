"""M10-009 · Suggest a payment split by due date (read-only).

Controlling documents:
- M10_009_TICKET.md — the explicit "Suggest earliest due first" action, the
  read-only boundary, editable/clearable/zeroable suggestions, and the rule
  that only the reviewed amounts are confirmed through the existing
  application service.
- DECISIONS.md `DEC-PAY-ORDER-001` (LOCKED 2026-12-16) — option B: earliest
  due date first; customer instructions and manually entered amounts take
  precedence; ties break by earliest issue date, then lowest invoice number,
  then stable record identity; missing due dates show last and are flagged;
  existing eligibility, source constraints and balance checks are retained;
  no late fees and no change to ledger posting.
- M3_002_TICKET.md §Behavior 3, 4, 6, 8 — who may be funded, the caps, the
  durable request identity, and that saving is an explicit confirmation.
- M3_005_TICKET.md §Behavior 1-2 — a reviewed legacy archive with a known open
  balance is an ordinary target; an unknown balance or an externally settled
  archive is not.
- AGENTS.md rules 5 and 7 and the exact-money guardrail — integer cents,
  derived balances, no silent overwrite.

This module only reads. It writes no row, calls no payment mutation, and never
chooses a funding source: a correction credit or a reviewed pool must always be
named by the owner on the apply screen (core/payments.py C2a/C4). Freeform
notes are never read as a designation (M10_009_TICKET: no inference).
"""

import datetime
import json

from django.core import signing

from . import payments
from .models import (
    CLIENT_PAYMENT_RECEIVED,
    CorrectionCredit,
    FUNDING_KIND_ADVANCE,
    FUNDING_KIND_CREDIT,
    FUNDING_KIND_DIRECT,
)

SNAPSHOT_FIELD = "suggest_snapshot"
SNAPSHOT_SALT = "core.payment_suggestions"
NO_DATE = datetime.date.max


class SuggestionError(payments.PaymentServiceError):
    """A suggestion cannot be built or re-checked. Nothing was written."""


class SuggestionStaleError(SuggestionError):
    """The balances, eligibility or available funds moved after the suggestion,
    so the reviewed split must be looked at again (M10_009_TICKET: stop for
    review, never silently recompute or partially apply)."""


# Plain-language row notes for the apply screen. They state where an amount
# came from, so the owner can tell a customer direction from a suggestion.
ORIGIN_NOTES = {
    "manual": "your amount",
    "suggested": "suggested by due date",
    "cleared": "left unapplied on purpose",
    "settled": "nothing left to pay",
    "unapplied": "no unapplied funds left to suggest",
}


def target_identity(kind: str, target) -> str:
    """Stable identity of one application target, as used in a snapshot."""
    return f"{kind}:{target.pk}"


def _canonical(payload) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _number_key(number):
    """DEC-PAY-ORDER-001 tie break 3: lowest invoice number.

    Numbers are compared as the number they end with, so 2026-1001 sorts before
    2026-1002, and an unnumbered record sorts after a numbered one."""
    text = "" if number is None else str(number)
    digits = None
    index = len(text)
    while index and text[index - 1].isdigit():
        index -= 1
    if index != len(text):
        digits = int(text[index:])
    return (digits is None, digits if digits is not None else 0, text)


def _label(kind: str, target) -> str:
    if kind == "legacy":
        return f"legacy archive {target.number or target.original_id or target.pk}"
    return f"Invoice {target.number or target.pk}"


def ordered_targets(payment) -> list[dict]:
    """This customer's eligible targets in DEC-PAY-ORDER-001 order.

    Eligibility is not re-implemented here: `payments.eligible_invoices` and
    `payments.eligible_legacy` decide it (M3_002 behavior 3, M3_005 behavior 2),
    including the reviewed-legacy rules and the exclusion of a legacy archive
    whose balance is unknown. A target with nothing left to pay is reported with
    a zero balance and is never suggested."""
    rows = [
        ("invoice", invoice) for invoice in payments.eligible_invoices(payment)
    ] + [("legacy", archive) for archive in payments.eligible_legacy(payment)]
    ordered = []
    for kind, target in rows:
        balance = payments.target_balance_cents(target)
        if balance is None:
            continue  # unknown total: allocation is blocked until reviewed
        ordered.append(
            {
                "kind": kind,
                "target": target,
                "identity": target_identity(kind, target),
                "label": _label(kind, target),
                "number": target.number,
                "due_date": target.due_date,
                "issue_date": target.issue_date,
                "missing_due_date": target.due_date is None,
                "total_cents": int(payments.target_total_cents(target)),
                "applied_cents": payments.target_applied_cents(target),
                "balance_cents": int(balance),
            }
        )
    # DEC-PAY-ORDER-001: due date, then earliest issue date, then lowest invoice
    # number, then stable record identity. Unknown due dates come last.
    ordered.sort(
        key=lambda row: (
            row["due_date"] is None,
            row["due_date"] or NO_DATE,
            row["issue_date"] is None,
            row["issue_date"] or NO_DATE,
            _number_key(row["number"]),
            row["target"].pk,
            row["kind"],
        )
    )
    return ordered


def funding_limits(payment) -> dict:
    """How much may be suggested without naming a restricted source.

    Correction credits are never suggested automatically, so the ordinary
    budget is the receipt's unapplied funds minus its spendable credits. A
    receipt with an accepted component review has named pools instead, and each
    pool carries its own headroom (core/payments.py C2a). A suggestion never
    exceeds one pool's headroom either, because the owner must name one source
    per row; the engine does not pick it."""
    available = payments.available_funds_cents(payment)
    credits = payments.correction_credit_spendable_cents(payment)
    ordinary = max(available - credits, 0)
    pools = []
    reviewed = payments.reviewed_receipt_components(payment) is not None
    if reviewed:
        for kind in (FUNDING_KIND_DIRECT, FUNDING_KIND_CREDIT, FUNDING_KIND_ADVANCE):
            headroom = payments.reviewed_pool_headroom_cents(payment, kind)
            if headroom:
                pools.append(
                    {
                        "kind": kind,
                        "label": payments.POOL_LABELS.get(kind, kind),
                        "headroom_cents": int(headroom),
                    }
                )
    if reviewed:
        budget = min(sum(pool["headroom_cents"] for pool in pools), ordinary)
        single_cap = max((pool["headroom_cents"] for pool in pools), default=0)
        basis = "reviewed pools"
    else:
        budget = ordinary
        single_cap = ordinary
        basis = "advance/other funds"
    return {
        "available_cents": int(available),
        "credit_cents": int(credits),
        "ordinary_cents": ordinary,
        "pools": pools,
        "budget_cents": int(budget),
        "single_source_cap_cents": int(single_cap),
        "basis": basis,
    }


def suggest_split(payment, *, manual=None, cleared=None, sources=None) -> dict:
    """Suggest the remainder in due-date order, after the owner's own amounts.

    `manual` maps a target identity to a customer-designated or manually entered
    amount in cents: those are reserved first and never overwritten
    (DEC-PAY-ORDER-001). `cleared` holds identities the owner deliberately
    blanked or set to zero; they stay zero through recalculation, and their
    money is left unapplied rather than moved elsewhere. Nothing here is
    written: the result is a proposal the owner confirms on the apply screen."""
    manual = dict(manual or {})
    cleared = set(cleared or set())
    limits = funding_limits(payment)
    sources = sources or {}
    rows = ordered_targets(payment)
    by_identity = {row["identity"]: row for row in rows}

    for identity, cents in manual.items():
        row = by_identity.get(identity)
        if row is None:
            raise SuggestionError(
                f"{identity} is not an eligible target for this payment's client. "
                "Nothing was suggested."
            )
        if type(cents) is not int or cents < 0:
            raise SuggestionError("Use a nonnegative amount in whole cents.")
        if cents > row["balance_cents"]:
            raise SuggestionError(
                f"{row['label']} has only ${row['balance_cents'] / 100:.2f} remaining, "
                f"so ${cents / 100:.2f} cannot be reserved for it."
            )
    manual_total = sum(manual.values())
    if manual_total > limits["available_cents"]:
        raise SuggestionError(
            f"The amounts you entered total ${manual_total / 100:.2f}, but this "
            f"payment has only ${limits['available_cents'] / 100:.2f} unapplied. "
            "Nothing was suggested."
        )

    # Reserve the designations, then suggest what is left, in order, capped by
    # the funds that need no restricted source and by one source's headroom.
    # Track feasibility across rows without selecting a source for the owner.
    # Each row must fit a single remaining pool. Explicit credit draws are
    # separate from the pool budget and never fund automatic suggestions.
    pools = {p["kind"]: p["headroom_cents"] for p in limits["pools"]}
    if not pools:
        pools[None] = limits["budget_cents"]
    credits = {str(c.pk): payments.correction_credit_remaining(c)
               for c in CorrectionCredit.objects.filter(payment=payment)}
    for identity, cents in manual.items():
        source = sources.get(identity)
        if source in credits:
            credits[source] -= cents
            if credits[source] < 0:
                raise SuggestionError("The selected correction credit cannot cover those amounts.")
        elif source in pools and cents <= pools[source]:
            pools[source] -= cents
        else:
            raise SuggestionError("Choose a source with sufficient funds for each amount you entered.")
    remaining = min(limits["available_cents"] - manual_total, sum(pools.values()))
    for row in rows:
        identity = row["identity"]
        pool = max(pools, key=pools.get)
        cap = pools[pool]
        if identity in manual:
            row["cents"] = int(manual[identity])
            row["origin"] = "manual"
        elif identity in cleared:
            # An intentional clear holds this row's slot. Its share is left
            # unapplied rather than pushed on to a later invoice: directing
            # money elsewhere is the owner's own action (typing an amount on
            # another row), not something the suggestion decides (DEC-PAY-ORDER-001).
            row["cents"] = 0
            row["origin"] = "cleared"
            held = min(row["balance_cents"], remaining, cap)
            remaining -= held
            pools[pool] -= held
        elif row["balance_cents"] <= 0:
            row["cents"] = 0
            row["origin"] = "settled"
        else:
            cents = min(row["balance_cents"], remaining, cap)
            row["cents"] = int(cents)
            row["origin"] = "suggested" if cents else "unapplied"
            remaining -= row["cents"]
            pools[pool] -= row["cents"]

    # A manual row's cents are already in `rows`, so the proposed total is the
    # sum of every row exactly once.
    proposed = sum(row["cents"] for row in rows)
    return {
        "rows": rows,
        "limits": limits,
        "manual_cents": int(manual_total),
        "proposed_cents": int(proposed),
        "unapplied_cents": int(limits["available_cents"] - proposed),
    }


# --- Signed suggestion snapshot (M10_009_TICKET: recheck at confirmation) -----


def build_context(payment) -> dict:
    """Everything a suggested split depends on, read live from the database.

    The snapshot is the state the owner was shown. Rebuilding it at confirmation
    and comparing catches a moved balance, a changed reviewed pool, a new
    application, a downward source correction, or a target that lost
    eligibility — even when the new balance would still cover the amount."""
    current = payments.ClientPayment.objects.filter(pk=payment.pk).first()
    if current is None:
        raise SuggestionError("This payment no longer exists. Nothing was applied.")
    limits = funding_limits(current)
    targets = []
    for row in ordered_targets(current):
        target = row["target"]
        entry = {
            "identity": row["identity"],
            "kind": row["kind"],
            "pk": target.pk,
            "number": row["number"],
            "due_date": row["due_date"].isoformat() if row["due_date"] else None,
            "issue_date": row["issue_date"].isoformat() if row["issue_date"] else None,
            "total_cents": row["total_cents"],
            "applied_cents": row["applied_cents"],
            "balance_cents": row["balance_cents"],
        }
        if row["kind"] == "legacy":
            # M3-005 B7: the reviewed baseline the application is applied against.
            entry["review_signature"] = payments.legacy_review_baseline(target)[0]
        else:
            entry["status"] = target.status
            entry["superseded"] = target.superseded_by_id is not None
            entry["retracted"] = target.retracted_at is not None
        targets.append(entry)
    return {
        "payment_pk": current.pk,
        "status": current.status,
        "consumed_cents": int(current.consumed_cents),
        "reserved_cents": int(current.reserved_cents),
        "available_cents": limits["available_cents"],
        "credit_cents": limits["credit_cents"],
        "pools": limits["pools"],
        "credits": [
            {"pk": credit.pk, "remaining_cents": payments.correction_credit_remaining(credit)}
            for credit in CorrectionCredit.objects.filter(payment=current).order_by("pk")
        ],
        "targets": targets,
    }


def build_snapshot(payment, result=None) -> dict:
    context = build_context(payment)
    suggested: dict[str, int] = {}
    cleared: list[str] = []
    if result is not None:
        for row in result["rows"]:
            suggested[row["identity"]] = int(row["cents"])
            if row["origin"] == "cleared":
                cleared.append(row["identity"])
    automatic = [row["identity"] for row in result["rows"]
                 if row["origin"] == "suggested"] if result else []
    return {"v": 1, "context": context, "suggested": suggested,
            "automatic": automatic, "cleared": sorted(cleared)}


def sign_snapshot(snapshot) -> str:
    return signing.dumps(snapshot, salt=SNAPSHOT_SALT)


def refresh_snapshot(payment, signed_value=None) -> str:
    """Re-sign the same reviewed intent against the state shown right now.

    Used after a refusal so the next attempt is re-checked against the balances
    the owner has just been shown, instead of the ones that were already stale."""
    payload = read_snapshot(signed_value) or {}
    snapshot = build_snapshot(payment)
    snapshot["suggested"] = payload.get("suggested", {}) or {}
    snapshot["automatic"] = payload.get("automatic", [])
    snapshot["cleared"] = sorted(payload.get("cleared", []) or [])
    return sign_snapshot(snapshot)


def read_snapshot(value):
    if value is None or str(value).strip() == "":
        return None
    try:
        payload = signing.loads(str(value), salt=SNAPSHOT_SALT)
    except (signing.BadSignature, ValueError):
        raise SuggestionError(
            "This suggestion token is not valid for this payment. Nothing was applied."
        )
    return payload if isinstance(payload, dict) else None


def read_owner_amounts(form, post) -> tuple[dict, set]:
    """Split what the owner actually typed from what is still open.

    A typed positive amount is a customer direction or a manual entry. A typed
    zero is an override. A field left blank is open unless the previous signed
    suggestion had filled it or the owner had cleared it — that is what makes an
    intentional clear or zero survive recalculation (M10_009_TICKET)."""
    previous = read_snapshot(post.get(SNAPSHOT_FIELD)) or {}
    if previous and previous["context"]["payment_pk"] != form.payment.pk:
        raise SuggestionError("This suggestion belongs to a different payment.")
    automatic = set(previous.get("automatic", []))
    suggested_before = previous.get("suggested", {}) or {}
    cleared_before = set(previous.get("cleared", []) or [])

    manual: dict[str, int] = {}
    cleared: set[str] = set()
    for kind, target in form.targets:
        key = form.field_keys[(kind, target.pk)]
        identity = target_identity(kind, target)
        raw = post.get(key)
        text = "" if raw is None else str(raw).strip()
        if text == "":
            if suggested_before.get(identity) or identity in cleared_before:
                cleared.add(identity)
            continue
        try:
            cents = payments.component_dollars_to_cents(text, label="application amount")
        except payments.PaymentServiceError as exc:
            raise SuggestionError(str(exc))
        if cents == 0:
            cleared.add(identity)
        elif identity in automatic and suggested_before.get(identity) == cents and (
            post.get(form.source_keys[(kind, target.pk)]) in (None, "", form.SOURCE_OTHER)
        ):
            continue
        else:
            manual[identity] = cents
    return manual, cleared


def _changes(stored: dict, current: dict) -> list[str]:
    found = []
    if stored.get("available_cents") != current["available_cents"]:
        found.append(
            f"unapplied funds are now ${current['available_cents'] / 100:.2f}"
        )
    if stored.get("credit_cents") != current["credit_cents"]:
        found.append(
            f"correction credits are now ${current['credit_cents'] / 100:.2f}"
        )
    if stored.get("pools") != current["pools"]:
        found.append("a reviewed funding pool limit changed")
    before = {row["identity"]: row for row in stored.get("targets", [])}
    now = {row["identity"]: row for row in current["targets"]}
    for identity, row in before.items():
        fresh = now.get(identity)
        if fresh is None:
            found.append(f"{row['number'] or identity} is no longer an eligible target")
        elif fresh["balance_cents"] != row["balance_cents"]:
            found.append(
                f"{fresh['number'] or identity} now has "
                f"${fresh['balance_cents'] / 100:.2f} remaining"
            )
    for identity, row in now.items():
        if identity not in before:
            found.append(f"{row['number'] or identity} is newly eligible")
    return found


def verify_reviewed_context(payment, signed_value) -> None:
    """Re-check the reviewed split against the live book before any write.

    Called inside the existing application transaction. An empty token means the
    owner allocated everything by hand, which stays the accepted manual path.
    A mismatch refuses the whole save: no silent recompute, no partial split."""
    if not signed_value:
        return
    payload = read_snapshot(signed_value) or {}
    stored = payload.get("context")
    if not stored:
        raise SuggestionError("This suggestion has no recorded review state. Nothing was applied.")
    if stored.get("payment_pk") != payment.pk:
        raise SuggestionError("This suggestion belongs to a different payment. Nothing was applied.")
    if stored.get("status") != CLIENT_PAYMENT_RECEIVED:
        raise SuggestionError("This payment is no longer a confirmed receipt. Nothing was applied.")
    current = build_context(payment)
    if _canonical(stored) != _canonical(current):
        changed = _changes(stored, current)
        detail = "; ".join(changed[:4]) or "the eligibility or funding changed"
        raise SuggestionStaleError(
            f"The book changed after this split was suggested: {detail}. "
            "Nothing was applied. Review the amounts and save again."
        )
