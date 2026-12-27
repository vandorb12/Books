"""M6-004 (UI half): the owner's guided historical expense confirmation page.

Controlling documents: ``M6_004_TICKET.md`` ("Route eligible pre-anchor business
events through the M4 historical batch with exact dates and bridge preview"; closing
note: "Before supporting another pre-anchor event, verify that its domain review,
canonical event, bridge preview and confirmation stay in the same write boundary.
Never send a pre-anchor expense through the normal M5 forward review or use
browser-supplied journal lines"), ``M6_PROGRESS.md`` (the seam this page fronts was
verified as ``core.statement_historical_expense``), ``M0_ACCOUNTING_CONTRACT.md``
("Two scopes, one source event", the backfill rows), ``M0_POSTING_RULES.md`` rules
2/4/7 and ``M0_CUTOVER_CONTRACT.md`` (the verified checkpoint, the bridge that keeps
it balanced, and Coverage).

This page is a plain front end for that accepted service. It makes no matching,
classification, bridge or posting decision of its own:

* GET reads only. It shows the movement's own identity (account and balance
  direction, statement date, exact signed cents, description, source-row lineage)
  and its current claim when it already has one, and offers the reviewed-facts form.
  Nothing is previewed or written on a plain visit.
* A preview submit runs only the read-only ``prepare_historical_expense_review`` for
  the exact facts the owner entered. It shows the exact event lines the accepted
  mapping would post, the separately dated opening bridge against Opening Equity at
  the verified anchor, the anchor facts (date, closing balance, revision), the
  reconciliations and source rows the confirmation will re-read, the competing
  existing-event candidates and supported transfer pairings, and every blocking
  reason (a deposit or card payment, a personal-ownership account, no verified
  checkpoint, a post-anchor date, a formally locked range, an existing claim) with its
  own wording. A preview that is blocked as it stands issues no confirmation token: the
  row stays in Needs Review. A row dated exactly on the
  date the verified checkpoint closes is not blocked: a statement closing balance covers
  the statement through its closing date (DECISIONS.md DEC-M6-ANCHOR-001), so the preview
  records that question and issues the acknowledgement that answers it. The page shows the
  question with the exact checkpoint facts, and confirmation proceeds only when the owner
  ticks that this activity is included in the verified closing balance — inclusion is never
  inferred from the date, and an unticked same-date row stays in Needs Review.
* A confirm submit is the only write, and it goes through the accepted service
  once, from the facts the signed token carries — never from re-read browser
  fields. The token binds the action, the movement, the actor and reviewer, a
  fresh request UUID, the preview signature, every reviewed value (classification,
  the exact business/personal cents, the expense category, the owner-typed purchase
  date, vendor, description, business purpose) and, when competing candidates were
  listed, the reviewed-candidates acknowledgement this preview issued, and when the
  reviewed date is exactly the checkpoint's closing date, the closing-balance
  acknowledgement this preview issued.
  Before the service is asked for anything, the re-submitted reviewed fields are compared
  against the signed payload, so a genuine token replayed with changed details is
  refused as a changed decision rather than presented as the replay of what already
  stands. A forged, expired, foreign-movement, wrong-action, wrong-actor or
  malformed token is refused before any write; a blank reason is refused and the
  reviewed preview is kept; a preview whose candidates or facts moved is refused as
  stale by the service. Confirming the exact same token again replays the recorded
  claim, never a second posting, and every landing — fresh or replayed — points at
  the account's reviewed backfill history.

The event key, revision, journal lines, bridge lines, anchor date, anchor balance
and anchor revision are derived by the service from the register movement and the
canonical checkpoint state. No form field, hidden input or token payload on this
page carries a journal line, an event key or an anchor fact, and any such browser
supplied field is simply not part of what the confirmation sends.

Money uses the standard dollar form fields and integer cents throughout, through
the same reviewed-facts form the forward classification page uses: dollars in,
exact integer cents to the service, never binary float. The split must equal the
exact cents the register row itself records.

The purchase date is never prefilled. The statement date is shown as the
movement's own fact, and the form names it beside the field, but a preview without
an owner-typed economic (purchase) date is refused rather than quietly dated from
the statement — on this route that date decides which side of the verified anchor
the event belongs to.
"""
from __future__ import annotations

import re
import uuid

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.shortcuts import get_object_or_404, redirect, render

from core import statement_historical_expense as historical_service
from core.models import (
    MOVEMENT_SOURCE_CHOICES,
    MOVEMENT_RESOLUTION_KIND_CHOICES,
    StatementMovement,
    StatementMovementResolution,
)
from .statement_classification_views import (
    CLASSIFICATION_LABELS,
    ClassificationForm,
    _balance_noun,
    _dollars,
    _is_spending,
)

#: This page's own signer salt: distinct from the forward classification page's salt
#: and from every correction page's salt, so a confirmation token issued on another
#: page is never accepted here and vice versa.
PREVIEW_SIGNER_SALT = "core.statement_historical_expense_views.m6-004"
PREVIEW_MAX_AGE_SECONDS = int(getattr(
    settings, "STATEMENT_HISTORICAL_EXPENSE_PREVIEW_MAX_AGE_SECONDS", 900))
DIGEST_PATTERN = re.compile(r"\A[0-9a-f]{64}\Z")
DATE_PATTERN = re.compile(r"\A\d{4}-\d{2}-\d{2}\Z")

ACTION_PREVIEW = "preview"
ACTION_CONFIRM = "confirm"

SOURCE_KIND_LABELS = dict(MOVEMENT_SOURCE_CHOICES)
RESOLUTION_KIND_LABELS = dict(MOVEMENT_RESOLUTION_KIND_CHOICES)

#: The reviewed facts the confirm submit re-posts as hidden inputs, and the signed
#: token field each one must match exactly before the service is asked for anything.
#: These echo the token's own values: they are compared, never trusted, and none of
#: them is a journal line, an event key or an anchor fact.
REVIEWED_FACT_FIELDS = {
    "review_classification": "classification",
    "review_business_cents": "business_cents",
    "review_personal_cents": "personal_cents",
    "review_expense_ledger_id": "expense_ledger_id",
    "review_capture_date": "capture_date",
    "review_vendor": "vendor",
    "review_description": "description",
    "review_business_purpose": "business_purpose",
}


def _row_facts(row, kind_label):
    statement_import = row.statement_import
    return {
        "row_id": row.pk,
        "kind": kind_label,
        "ordinal": row.ordinal,
        "import_id": statement_import.pk,
        "filename": statement_import.original_filename,
    }


def _movement_facts(movement):
    """Everything one movement explains about itself, read-only."""
    account = movement.account
    rows = [_row_facts(movement.original_row, "original row")]
    for source in movement.sources.select_related(
            "source_row__statement_import").order_by("id"):
        if source.source_row_id != movement.original_row_id:
            rows.append(_row_facts(
                source.source_row, SOURCE_KIND_LABELS.get(source.kind, source.kind)))
    return {
        "id": movement.pk,
        "account_name": account.name,
        "account_type": account.account_type,
        "account_pk": account.pk,
        "ownership": account.ownership,
        "balance_noun": _balance_noun(account),
        "statement_date": movement.statement_date,
        "amount": _dollars(movement.amount_cents),
        "amount_cents": movement.amount_cents,
        "gross_cents": abs(movement.amount_cents),
        "currency": movement.currency,
        "description": movement.description or "",
        "external_id": movement.external_id or "",
        "external_namespace": movement.external_namespace or "",
        "rows": rows,
        "is_spending": _is_spending(movement),
    }


def _claim_facts(resolution):
    """A recorded claim, shown exactly as recorded."""
    if resolution is None:
        return None
    return {
        "id": resolution.pk,
        "kind": resolution.kind,
        "kind_label": RESOLUTION_KIND_LABELS.get(resolution.kind, resolution.kind),
        "side": resolution.side,
        "event_key": resolution.event_key,
        "revision": resolution.revision,
        "request_id": str(resolution.request_id),
        "actor": resolution.actor,
        "reason": resolution.reason,
        "created_at": resolution.created_at,
    }


# --- the reviewed-facts form (the forward page's own, with the historical ask) ----


class HistoricalExpenseReviewForm(ClassificationForm):
    """The same reviewed purchase facts the forward classification page collects,
    asked for with the historical route's own date wording.

    The split, category, vendor/description and purpose rules are inherited
    unchanged from ``statement_classification_views.ClassificationForm`` — one
    reviewed-facts form for both routes — and the historical service re-checks every
    rule this form checks. Only the purchase-date field speaks differently here,
    because on this route that date is the economic date that decides which side of
    the verified opening checkpoint the event belongs to.
    """

    def __init__(self, *args, movement=None, **kwargs):
        super().__init__(*args, movement=movement, **kwargs)
        self.fields["capture_date"].label = (
            "Purchase date — the economic date (you name it)")
        base_help = (
            "Type the date this purchase actually happened. Nothing is prefilled: "
            "the statement date is the date the institution reported, and it is "
            "never assumed to be the purchase date. On this historical route that "
            "date falls before the account's verified opening checkpoint — a date "
            "inside the verified window belongs on the forward review path, and the "
            "preview refuses it rather than moving the event. A date exactly on the "
            "day the checkpoint closes needs your reviewed decision about whether it "
            "is already inside the verified closing balance, which the preview asks.")
        if movement is not None:
            self.fields["capture_date"].help_text = (
                base_help + f" (The statement date {movement.statement_date} is "
                "shown above as the row's own fact.)")
        else:
            self.fields["capture_date"].help_text = base_help


# --- the signed confirmation token -------------------------------------------------
#
# The token signs exactly what the owner reviewed: the action it authorizes, the
# movement, the actor and reviewer, a fresh request UUID, the preview signature,
# every reviewed value, and — when competing candidates were listed — the
# reviewed-candidates acknowledgement this preview issued, and when the reviewed date is
# exactly the checkpoint's closing date the closing-balance acknowledgement it issued.
# A token signed with another page's salt, an expired token, a token for another movement
# or for the other action is refused before any write.


def _issue_token(preview, *, movement, actor, reviewed, review_required,
                 acknowledgement, closing_balance_review, closing_balance_ack):
    """Sign the reviewed facts exactly as the preview shows them.

    The plan's reviewed values are the accepted service's normalized form of what the
    owner entered: stripped text, the exact split, the date as typed. For a wholly
    personal purchase the purpose is the accepted fixed accurate text the capture record
    stores (``PERSONAL_PURPOSE_TEXT``), not the blank field the form submitted. Signing
    what the preview displays is what holds the confirmation together: the text shown,
    the hidden field, the token and the signature the service derived all name the same
    facts, and re-applying the accepted rule to that recorded text derives the identical
    signature. The expense category is the one exception: the plan reports it only as a
    resolved code, so the id the confirmation hands the service is the one the owner
    chose on the form. No journal line, event key or anchor fact is in this payload. The
    closing-balance entry is a flag and the acknowledgement token for the question the
    preview asked, never the closing balance itself or a date the service would trust.
    """
    payload = {
        "v": 1,
        "action": ACTION_CONFIRM,
        "movement_id": movement.pk,
        "actor": actor,
        "reviewer": reviewed["reviewer"],
        "request_uuid": str(uuid.uuid4()),
        "signature": preview.signature,
        "classification": preview.classification,
        "business_cents": preview.business_cents,
        "personal_cents": preview.personal_cents,
        "expense_ledger_id": reviewed["expense_ledger_id"],
        "capture_date": preview.capture_date,
        "vendor": preview.vendor,
        "description": preview.description,
        "business_purpose": preview.business_purpose,
        "review_required": bool(review_required),
        "ack": acknowledgement,
        # The closing-balance decision, exactly as the preview asked it: a flag naming that
        # the reviewed date is the checkpoint's closing date, and the acknowledgement token
        # this preview issued for that question. The closing balance, checkpoint revision and
        # anchor date are not carried here — the service re-reads them and the signature
        # already binds them.
        "closing_balance_review": bool(closing_balance_review),
        "closing_balance_ack": closing_balance_ack,
    }
    return signing.dumps(payload, salt=PREVIEW_SIGNER_SALT)


def _read_token(submitted):
    """Return ``(payload, refusal_message)`` for a submitted token."""
    if not submitted:
        return None, ("No reviewed historical preview was attached to this "
                      "confirmation: press Preview (reads only) and confirm the "
                      "exact facts it shows.")
    try:
        payload = signing.loads(submitted, salt=PREVIEW_SIGNER_SALT,
                                max_age=PREVIEW_MAX_AGE_SECONDS)
    except signing.SignatureExpired:
        return None, ("That reviewed historical preview has expired. Nothing was "
                      "confirmed: review the current facts and confirm a fresh "
                      "preview.")
    except (signing.BadSignature, ValueError, TypeError):
        return None, ("That confirmation token was not signed by this historical "
                      "expense page for this movement review. Nothing was confirmed.")
    if not isinstance(payload, dict):
        return None, _malformed_token_refusal()
    ack = payload.get("ack")
    closing_balance_ack = payload.get("closing_balance_ack")
    if (payload.get("v") != 1
            or payload.get("action") != ACTION_CONFIRM
            or not isinstance(payload.get("movement_id"), int)
            or isinstance(payload.get("movement_id"), bool)
            or not isinstance(payload.get("signature"), str)
            or not DIGEST_PATTERN.match(payload["signature"])
            or not isinstance(payload.get("request_uuid"), str)
            or not isinstance(payload.get("actor"), str)
            or not isinstance(payload.get("reviewer"), str)
            or payload.get("classification") not in CLASSIFICATION_LABELS
            or isinstance(payload.get("business_cents"), bool)
            or not isinstance(payload.get("business_cents"), int)
            or isinstance(payload.get("personal_cents"), bool)
            or not isinstance(payload.get("personal_cents"), int)
            or not (payload.get("expense_ledger_id") is None
                    or (isinstance(payload.get("expense_ledger_id"), int)
                        and not isinstance(payload.get("expense_ledger_id"), bool)))
            or not isinstance(payload.get("capture_date"), str)
            or not DATE_PATTERN.match(payload["capture_date"])
            or not isinstance(payload.get("vendor"), str)
            or not isinstance(payload.get("description"), str)
            or not isinstance(payload.get("business_purpose"), str)
            or not isinstance(payload.get("review_required"), bool)
            or not (ack is None
                    or (isinstance(ack, str) and DIGEST_PATTERN.match(ack)))
            or not isinstance(payload.get("closing_balance_review"), bool)
            or not (closing_balance_ack is None
                    or (isinstance(closing_balance_ack, str)
                        and DIGEST_PATTERN.match(closing_balance_ack)))):
        return None, _malformed_token_refusal()
    return payload, None


def _malformed_token_refusal():
    return ("That confirmation token is incomplete or was not issued by this "
            "historical expense page's preview. Nothing was confirmed.")


def _token_is_for(request, movement, payload):
    """Refuse a token that was not issued for this movement and this action."""
    submitted_action = request.POST.get("action") or ""
    if payload["action"] != submitted_action:
        return ("That confirmation token was issued for a different action than the "
                "one submitted. Nothing was confirmed.")
    if payload["movement_id"] != movement.pk:
        return ("That confirmation token belongs to a different movement's review. "
                "Nothing was confirmed.")
    if payload["actor"] != request.user.get_username():
        return ("That confirmation token was issued for a different actor than the "
                "signed-in owner. Nothing was confirmed.")
    return None


def _facts_from_token(payload):
    return {
        "classification": payload["classification"],
        "business_cents": payload["business_cents"],
        "personal_cents": payload["personal_cents"],
        "expense_ledger_id": payload["expense_ledger_id"],
        "capture_date": payload["capture_date"],
        "vendor": payload["vendor"],
        "description": payload["description"],
        "business_purpose": payload["business_purpose"],
    }


def _reviewed_facts_match(post, payload):
    """Compare the re-submitted reviewed fields against the signed payload exactly.

    This happens before any replay recognition: a genuine, unexpired token replayed
    with a changed split, category, date or text is a changed decision, and it is
    refused as one — never presented as the exact replay of a confirmation that
    already stands. The comparison is against the token's own values; the submitted
    strings are never converted, defaulted or trusted.
    """
    for field, key in REVIEWED_FACT_FIELDS.items():
        expected = payload[key]
        if key == "expense_ledger_id":
            expected = "" if expected is None else str(expected)
        else:
            expected = str(expected)
        if (post.get(field) or "") != expected:
            return False
    return True


# --- preview context ---------------------------------------------------------------


def _preview_context(preview, reviewed):
    context = preview.as_dict()
    context["business_dollars"] = _dollars(preview.business_cents)
    context["personal_dollars"] = _dollars(preview.personal_cents)
    context["classification_label"] = CLASSIFICATION_LABELS.get(
        preview.classification, preview.classification)
    # The reviewed category id the confirmation re-posts and re-signs; the plan
    # itself names the resolved code, which is what the preview displays.
    context["expense_ledger_id"] = reviewed["expense_ledger_id"]
    context["blocked"] = list(preview.blocked)
    context["review_required"] = list(preview.review_required)
    # The closing-balance question is the plan's own, already in the context through
    # as_dict(): the exact checkpoint facts the preview weighed the row against, and the
    # acknowledgement that answers it. The page shows what the accepted service asked and
    # never rewrites it as a rule of its own.
    return context


# --- preview submit (read-only) ----------------------------------------------------


def _preview(request, movement):
    """Run the accepted read-only prepare for exactly the facts the owner entered."""
    form = HistoricalExpenseReviewForm(request.POST, movement=movement)
    if not form.is_valid():
        return {"form": form}
    reviewed = form.service_kwargs()
    reviewed["reviewer"] = request.user.get_username()
    # A wholly personal purchase carries no purpose in the form, and the accepted
    # service records its fixed accurate purpose text. The preview signature signed
    # into the token below already covers that recorded text, and the confirmation
    # re-applies the same rule to the same facts, so the token stays the owner's own
    # reviewed values while the preview and the audit show what is recorded.
    try:
        preview = historical_service.prepare_historical_expense_review(
            movement.pk, **reviewed)
    except historical_service.HistoricalExpenseError as exc:
        messages.error(request, f"{exc} No historical preview was shown, and nothing "
                                "was confirmed.")
        return {"form": form}
    context = _preview_context(preview, reviewed)
    acknowledgement = None
    if preview.review_required:
        acknowledgement = preview.candidates_acknowledgement
    closing_balance_ack = None
    if preview.closing_balance_review is not None:
        # The question this preview asked has an answer the owner can give: the
        # acknowledgement this preview issues. It is signed into the token so the
        # confirmation carries the decision the owner ticks, not a date inference.
        closing_balance_ack = preview.closing_balance_acknowledgement
    if preview.blocked:
        # Not confirmable as it stands: it stays in Needs Review with its reason,
        # and no confirmation token is offered for a preview the service would refuse.
        context["confirmable"] = False
        context["token"] = None
    else:
        context["confirmable"] = True
        context["token"] = _issue_token(
            preview, movement=movement, actor=request.user.get_username(),
            reviewed=reviewed, review_required=preview.review_required,
            acknowledgement=acknowledgement,
            closing_balance_review=preview.closing_balance_review is not None,
            closing_balance_ack=closing_balance_ack)
    # The same bound, valid form is shown again beside the preview it produced, so
    # the owner confirms the exact numbers they entered, not a re-typed version.
    return {"preview": context, "form": form}


# --- confirm submit (the only write, entirely through the service) -----------------


def _confirm(request, movement):
    """Validate the signed token, then the re-submitted reviewed fields, then ask
    the accepted service exactly once. Returns the response the owner lands on."""
    payload, refusal = _read_token(request.POST.get("token"))
    if refusal:
        messages.error(request, refusal)
        return redirect("statement_classify_historical", movement_pk=movement.pk)
    refusal = _token_is_for(request, movement, payload)
    if refusal:
        messages.error(request, refusal)
        return redirect("historical_backfill_history",
                       account_pk=movement.account_id)
    if not _reviewed_facts_match(request.POST, payload):
        messages.error(
            request,
            "The details submitted no longer match the details this page signed "
            "into the confirmation token. Nothing was confirmed — preview again.")
        return redirect("statement_classify_historical", movement_pk=movement.pk)
    reason = (request.POST.get("reason") or "").strip()
    if not reason:
        messages.error(
            request, "Confirming needs a reason in your own words: why this register "
                     "row is this purchase. Nothing was confirmed, and the preview "
                     "you reviewed is shown again below unchanged.")
        return _kept_preview_or_notice(request, movement, payload)
    if payload["review_required"] and not request.POST.get("acknowledge"):
        messages.error(
            request, "This preview listed competing recorded events or a supported "
                     "transfer pairing. Tick the acknowledgement that you weighed "
                     "them before recording a new historical expense: nothing was "
                     "confirmed, and no candidate was dismissed.")
        return _kept_preview_or_notice(request, movement, payload)

    if payload["closing_balance_review"] and not request.POST.get(
            "acknowledge_closing_balance"):
        messages.error(
            request, "This purchase is dated exactly on the day this account's verified "
                     "statement closing balance closes. Tick the acknowledgement that you "
                     "checked the statement and this activity is already inside that "
                     "verified closing balance before recording it as history: nothing was "
                     "confirmed, and inclusion was not inferred from the date.")
        return _kept_preview_or_notice(request, movement, payload)

    acknowledgement = payload["ack"] if payload["review_required"] else None
    closing_balance_ack = (payload["closing_balance_ack"]
                           if payload["closing_balance_review"] else None)
    try:
        outcome = historical_service.confirm_historical_expense(
            payload["movement_id"],
            request_id=payload["request_uuid"], actor=payload["actor"],
            reason=reason, reviewer=payload["reviewer"],
            expected_signature=payload["signature"],
            reviewed_candidates_ack=acknowledgement,
            closing_balance_ack=closing_balance_ack,
            **_facts_from_token(payload))
    except historical_service.HistoricalExpenseError as exc:
        # Expected domain refusals (a stale preview, a moved anchor, a locked range,
        # a competing claim): the service refuses inside its own transaction and
        # rolls back completely. The current page is shown again, not the preview
        # the books no longer match.
        messages.error(request, f"{exc} Nothing was confirmed.")
        return redirect("statement_classify_historical", movement_pk=movement.pk)

    if outcome.replayed:
        messages.success(
            request,
            f"This exact historical expense confirmation is already recorded: "
            f"request {outcome.request_id} replayed the recorded claim for "
            f"{outcome.event_key} revision {outcome.revision}. Nothing was posted "
            "or bridged a second time.")
    else:
        bridge_note = ""
        if outcome.bridge_entry_id is not None:
            bridge_note = (
                f" Its opening bridge (journal entry {outcome.bridge_entry_id}) "
                f"posted at the verified anchor {outcome.anchor_date} revision "
                f"{outcome.anchor_revision}, so that checkpoint's verified closing "
                "balance is exactly what it was before.")
        if outcome.reviewed_in_closing_balance:
            bridge_note += (
                f" Your reviewed decision — recorded on the batch item and on the event's "
                f"evidence — is that this activity is already inside the statement closing "
                f"balance verified at {outcome.anchor_date}, so event and bridge both stand "
                "on that closing date and that verified balance is unchanged.")
        messages.success(
            request,
            f"Historical expense confirmed: ${_dollars(outcome.business_cents)} "
            f"business and ${_dollars(outcome.personal_cents)} personal posted once "
            f"at {outcome.economic_date} as event {outcome.event_key} revision "
            f"{outcome.revision}, in reviewed batch {outcome.batch_key}."
            + bridge_note)
    return redirect("historical_backfill_history", account_pk=movement.account_id)


def _kept_preview_or_notice(request, movement, payload):
    """Re-run the read-only prepare for exactly what the token signed. When the
    facts have not changed the same preview and token are shown again so the owner
    can add the missing reason or acknowledgement; when they have, the stale preview
    is dropped and the fresh page is shown instead."""
    reviewed = _facts_from_token(payload)
    reviewed["reviewer"] = payload["reviewer"]
    try:
        preview = historical_service.prepare_historical_expense_review(
            payload["movement_id"], **reviewed)
    except historical_service.HistoricalExpenseError:
        preview = None
    if preview is None or preview.signature != payload["signature"]:
        messages.error(request, "The facts changed since that preview was signed: "
                                "nothing was confirmed, and the current page is "
                                "shown instead.")
        return _render_page(request, movement, {})
    context = _preview_context(preview, reviewed)
    context["confirmable"] = not preview.blocked
    # The token is re-signed unchanged: same request UUID, same signature, so
    # adding the missing reason or acknowledgement confirms the very preview
    # already reviewed.
    context["token"] = signing.dumps(payload, salt=PREVIEW_SIGNER_SALT)
    form = HistoricalExpenseReviewForm(_form_data_from_token(payload), movement=movement)
    form.is_valid()  # re-render the reviewed values; the service already accepted them
    return _render_page(request, movement, {"preview": context, "form": form})


def _form_data_from_token(payload):
    """The token's reviewed facts, expressed back as this page's own form fields."""
    return {
        "classification": payload["classification"],
        "business_amount": _dollars(payload["business_cents"]),
        "personal_amount": _dollars(payload["personal_cents"]),
        "expense_ledger": payload["expense_ledger_id"] or "",
        "capture_date": payload["capture_date"],
        "vendor": payload["vendor"],
        "description": payload["description"],
        "business_purpose": payload["business_purpose"],
    }


# --- the one route -----------------------------------------------------------------


def _render_page(request, movement, extra):
    resolution = StatementMovementResolution.objects.filter(
        movement=movement).first()
    form = extra.get("form")
    if form is None:
        form = HistoricalExpenseReviewForm(movement=movement)
    return render(request, "core/statement_historical_expense.html", {
        "movement": movement,
        "facts": _movement_facts(movement),
        "claim": _claim_facts(resolution),
        "preview": extra.get("preview"),
        "form": form,
    })


@login_required
def review_historical_movement(request, movement_pk):
    """One movement's guided historical expense confirmation.

    GET and the preview submit read only; only the confirm submit writes, and only
    through the accepted service, from the facts the signed token carries.
    """
    movement = get_object_or_404(
        StatementMovement.objects.select_related(
            "account", "original_row__statement_import"),
        pk=movement_pk)

    if request.method == "POST":
        action = request.POST.get("action") or ""
        if action == ACTION_PREVIEW:
            extra = _preview(request, movement)
        elif action == ACTION_CONFIRM:
            return _confirm(request, movement)
        else:
            messages.error(request, "That action is not one this page offers. "
                                    "Nothing was confirmed.")
            extra = {}
        if "preview" not in extra and "form" not in extra:
            extra = {}
        return _render_page(request, movement, extra)
    return _render_page(request, movement, {})
