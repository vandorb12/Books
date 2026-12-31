"""The canonical CURRENT economic result of one reviewed source receipt.

Controlling documents: M4_005_TICKET.md (guided backfill correction),
M0_CUTOVER_CONTRACT.md (Registers/checkpoints/backfill), M0_ACCOUNTING_CONTRACT.md,
V1_PORTABILITY.md (stable IDs, exact source links, correction history), and AGENTS.md
rules 5 and 7.

Why this seam exists (M4-005 C3 independent review F4)
-----------------------------------------------------
An accepted historical-backfill correction never rewrites the operational receipt:
the original ``ClientPayment`` row and its accepted ``ReceiptComponentReview`` row
are preserved exactly as the evidence they are (F3 decision, AGENTS.md rule 5).
The durable ``HistoricalBatchCorrection`` row is instead the current result of
that source, linked to both the reviewed source and the new journal revision.

That is correct for evidence, but it is only half the story for money: every
operational funds path — available headroom, an application reservation, a refund
reservation, a refund disbursement, a reviewed component pool — must be capped by
what the source is CURRENTLY reviewed to be, not by an amount the owner has
already reviewed as wrong. ``historical_batch`` already derives that current
result for the ledger side (``_current_result_of``); the operational side needs
the same single derivation, or the two halves disagree.

This module is that one derivation. It reads the durable correction chain and
falls back to the receipt's own amount and accepted review when no correction
stands, so an uncorrected backfill and an ordinary (never-backfilled) receipt
behave exactly as they did before.

Import rule (structural, not stylistic)
--------------------------------------
It imports ``core.models`` and nothing else. ``core.historical_batch`` imports
``ledger_cutover``/``ledger_mapping``/``ledger_corrections`` but not ``payments``;
``core.payments`` imports ``ledger_mapping``/``ledger_corrections``. A seam that
imported either service module would close a cycle. Reading the models directly
keeps this the lowest layer: services may use it, it uses no service.
"""
from core.models import HistoricalBatchCorrection, ReceiptComponentReview

COMPONENT_KEYS = ("service_cents", "reimbursement_cents", "credit_cents", "advance_cents")

SOURCE_CORRECTED = "backfill-correction"
SOURCE_RECEIPT = "receipt"


def _latest_correction(payment):
    """The newest accepted correction that stands for this receipt, or None.

    Same ordering the ledger-side derivation uses (``historical_batch``
    ``_current_result_of``): highest posted revision, then highest id. The related
    manager follows the receipt instance's own database, so no alias plumbing needed.
    """
    return payment.backfill_corrections.order_by("-revision", "-pk").first()


def _components_of(row):
    """The four exact component amounts from a durable JSON split, or None.

    A malformed or partial stored split is reported as unresolved rather than
    silently zero-filled: an operational pool that cannot state its reviewed
    amount must not invent one (OPEN M4-PAY-001)."""
    stored = row.components
    if not isinstance(stored, dict):
        return None
    out = {}
    for key in COMPONENT_KEYS:
        value = stored.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        out[key] = value
    if "mileage_cents" in stored:
        value = stored["mileage_cents"]
        if type(value) is not int or value < 0:
            return None
        out["mileage_cents"] = value
    return out


def current_source_result(payment) -> dict:
    """What this receipt's source CURRENTLY is, after any accepted correction.

    Returns ``amount_cents`` (the cap every funds path must respect),
    ``components`` (the current reviewed component pool, or None when nothing
    has been reviewed), ``correction_id`` and which record the result came from.
    Read-only: it writes nothing and mutates no instance."""
    correction = _latest_correction(payment)
    if correction is not None:
        return {
            "amount_cents": int(correction.amount_cents),
            "components": _components_of(correction),
            "correction_id": correction.pk,
            "source": SOURCE_CORRECTED,
        }
    review = (
        ReceiptComponentReview.objects.using(payment._state.db or "default")
        .filter(payment_id=payment.pk)
        .first()
    )
    components = None
    if review is not None:
        components = {key: int(getattr(review, key) or 0) for key in COMPONENT_KEYS}
        if review.mileage_cents:
            components["mileage_cents"] = review.mileage_cents
    return {
        "amount_cents": int(payment.amount_cents),
        "components": components,
        "correction_id": None,
        "source": SOURCE_RECEIPT,
    }


def current_source_amount_cents(payment) -> int:
    """The current reviewed economic amount of this receipt, in cents.

    Equals ``payment.amount_cents`` unless an accepted backfill correction
    stands, in which case it is the corrected amount. The preserved original
    amount is never changed by this function."""
    return current_source_result(payment)["amount_cents"]


def current_source_components(payment) -> dict | None:
    """The current reviewed component split, or None when nothing limits it yet.

    Equals the accepted ``ReceiptComponentReview`` unless a correction stands,
    in which case it is the corrected split."""
    return current_source_result(payment)["components"]


def current_correction_id(payment) -> int | None:
    """The id of the accepted correction that produced the current result."""
    return current_source_result(payment)["correction_id"]
