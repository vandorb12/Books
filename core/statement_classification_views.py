"""M6-004 (UI half): the owner's guided forward expense classification page.

Controlling documents: ``M6_004_TICKET.md`` (resolve an unmatched register movement
as one new expense, or leave it in Needs Review), ``M0_ACCOUNTING_CONTRACT.md``
(two scopes, one source event; the owner-funding rules), ``M0_POSTING_RULES.md``
(rule 3: a transfer between tracked accounts is never income or expense; rule 4:
business purpose is independent of payment source) and the accepted service
``core.statement_classification``.

This page is a plain front end for that accepted service. It makes no matching,
classification or posting decision of its own:

* GET reads only. It shows the movement's own identity (account and balance
  direction, statement date, exact signed cents, description, source-row lineage)
  and its current claim when it already has one, and offers the classification
  form. Nothing is previewed or written on a plain visit.
* A preview submit runs only the read-only ``prepare_classification_preview`` for
  the exact split the owner entered. It shows the competing existing-event
  candidates and supported transfer pairings the service found, the exact journal
  lines the accepted mapping would post, and every blocking reason
  (a deposit or card payment, a missing ``FA-{pk}`` funding link, a pre-anchor
  date, a formally locked range, a mapping refusal) with its own wording. A
  preview that is blocked as it stands issues no confirmation token: it stays in
  Needs Review and points at the guided historical batch route for history that
  lands inside an already-verified window.
* A confirm submit is the only write, and it goes through the accepted service
  once, from the facts the signed token carries — never from re-read browser
  fields. The token binds the action, the movement, the actor, a fresh request
  UUID, the preview digest, every reviewed value (classification, the exact
  business/personal cents, the expense category, the date, vendor, description,
  business purpose) and, when competing candidates were listed, the
  reviewed-candidates acknowledgement that preview issued. A forged, expired,
  foreign-movement, wrong-action, wrong-actor or malformed token is refused before
  any write is asked for; a blank reason is refused and the reviewed preview is
  kept; an acknowledged-preview whose candidates or facts moved is refused as
  stale by the service. Confirming the exact same token twice replays the recorded
  claim, never a second posting.

The competing-candidate acknowledgement is the service's own fingerprint, not a
checkbox value: it is signed into the token at preview time. Where the preview
listed a competing recorded event or a supported pairing, the owner must tick the
explicit acknowledgement before the confirmation is sent, so posting a new event
alongside a recorded one is a recorded decision rather than an assumption. A
candidate is never dismissed by this page.

Money uses the standard dollar form fields and integer cents throughout (the
capture/review guardrail from ``core.forms``): dollars in, exact integer cents to
the service, never binary float. The split the owner enters must equal the exact
cents the register row itself records.

Two facts the page never supplies for the owner:

* The purchase date is never prefilled. The statement date is shown as the movement's
  own fact, and the form names it beside the field, but a preview without an
  owner-typed purchase date is refused rather than quietly dated from the statement.
* Wholly personal spending is not asked for a business purpose. The accepted M5 capture
  (``expenses.capture_expense``, reused unchanged) requires a nonblank purpose on every
  capture, so a wholly personal classification that supplies none records the fixed
  accurate label ``statement_classification.PERSONAL_PURPOSE_TEXT`` and the preview names
  it; the form never asks the owner to invent a business purpose for personal spending,
  and an owner-supplied purpose is never replaced. A business or mixed purchase still
  needs the owner's own purpose, on this page and in the service.
"""
from __future__ import annotations

import re
import uuid
from decimal import Decimal, InvalidOperation

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.shortcuts import get_object_or_404, render

from core import statement_classification as classification_service
from core.models import (
    ACCOUNT_TYPE_CREDIT_CARD,
    EXPENSE_CLASS_BUSINESS,
    EXPENSE_CLASS_MIXED,
    EXPENSE_CLASS_PERSONAL,
    EXPENSE_CLASSIFICATION_CHOICES,
    LEDGER_CATEGORY_EXPENSE,
    MOVEMENT_SOURCE_CHOICES,
    MOVEMENT_RESOLUTION_KIND_CHOICES,
    LedgerAccount,
    StatementMovement,
    StatementMovementResolution,
)

#: This page's own signer salt: distinct from the register review page's salt and
#: from the match page's salt, so a confirmation token issued on another page is
#: never accepted here and vice versa.
PREVIEW_SIGNER_SALT = "core.statement_classification_views.m6-004"
PREVIEW_MAX_AGE_SECONDS = int(getattr(
    settings, "STATEMENT_CLASSIFICATION_PREVIEW_MAX_AGE_SECONDS", 900))
DIGEST_PATTERN = re.compile(r"\A[0-9a-f]{64}\Z")

ACTION_PREVIEW = "preview"
ACTION_CONFIRM = "confirm"

CLASSIFICATION_LABELS = dict(EXPENSE_CLASSIFICATION_CHOICES)
SOURCE_KIND_LABELS = dict(MOVEMENT_SOURCE_CHOICES)
RESOLUTION_KIND_LABELS = dict(MOVEMENT_RESOLUTION_KIND_CHOICES)

#: The expense ledger categories a business part of a purchase may be posted to:
#: active, posting-allowed expense accounts from the accepted chart. This is the
#: only category list the page offers; the service re-checks the chosen one.
def expense_ledger_choices():
    return (LedgerAccount.objects
            .filter(category=LEDGER_CATEGORY_EXPENSE, is_active=True,
                    posting_allowed=True)
            .order_by("code"))


def _dollars(cents):
    """Exact two-decimal dollars for one signed integer-cent amount."""
    cents = int(cents)
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}{cents // 100}.{cents % 100:02d}"


def _balance_noun(account):
    return ("amount owed" if account.account_type == ACCOUNT_TYPE_CREDIT_CARD
            else "funds held")


def _is_spending(movement):
    """Whether this row is spending in its own account's balance convention.

    Only used to decide whether the classification form is offered at all; the
    service's own ``_spending_reason`` is the authority on a preview or confirm.
    """
    account = movement.account
    if account.account_type == ACCOUNT_TYPE_CREDIT_CARD:
        return movement.amount_cents > 0
    from core import statement_transfers
    if account.account_type in statement_transfers.CASH_TYPES:
        return movement.amount_cents < 0
    return False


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
    """One recorded claim, shown exactly as recorded."""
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


# --- the classification form (standard money fields, dollars in / cents out) -----


class ClassificationForm(forms.Form):
    """The owner's reviewed classification of one register row.

    Dollars in through standard ``DecimalField`` money inputs, exact integer cents
    out. The split must equal the exact cents the register row itself records; the
    service re-checks every rule this form checks, so the form only turns the
    owner's numbers into a clear request before the read-only preview runs. The
    purchase date is the owner's to type — nothing is prefilled from the statement
    date — and a business purpose is required exactly when there is a business part
    to post: never for wholly personal spending.
    """

    classification = forms.ChoiceField(
        label="Classification of this purchase",
        choices=EXPENSE_CLASSIFICATION_CHOICES,
        widget=forms.RadioSelect,
        help_text="Business, wholly personal, or a mixed purchase with an exact split. "
                  "Wholly personal spending is not asked for a business purpose.",
    )
    business_amount = forms.DecimalField(
        label="Business part (USD)", required=False, min_value=Decimal("0"),
        max_digits=12, decimal_places=2,
        widget=forms.NumberInput(attrs={"step": "0.01", "placeholder": "60.00"}),
    )
    personal_amount = forms.DecimalField(
        label="Personal part (USD)", required=False, min_value=Decimal("0"),
        max_digits=12, decimal_places=2,
        widget=forms.NumberInput(attrs={"step": "0.01", "placeholder": "40.00"}),
    )
    expense_ledger = forms.ModelChoiceField(
        label="Expense category (business part)", required=False,
        queryset=LedgerAccount.objects.none(),
        empty_label="No business expense category (wholly personal)",
    )
    capture_date = forms.DateField(
        label="Purchase date (you name it)",
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        help_text="Type the date this purchase actually happened. Nothing is prefilled: "
                  "the statement date shown above is the date the institution reported, "
                  "and it is never assumed to be the purchase date.",
    )
    vendor = forms.CharField(
        required=False, max_length=300,
        widget=forms.TextInput(attrs={"placeholder": "e.g. Office supplier"}))
    description = forms.CharField(
        required=False, max_length=500,
        widget=forms.TextInput(attrs={"placeholder": "What the row describes"}),
        help_text="What the register row describes. A wholly personal purchase may use "
                  "this field for its own note: it is recorded exactly as written.",
    )
    business_purpose = forms.CharField(
        label="Business purpose (business or mixed purchase)", max_length=500,
        required=False,
        widget=forms.Textarea(
            attrs={"rows": 2,
                   "placeholder": "Business or mixed part: what this purchase was for"}),
        help_text="What the business part of this purchase was for. Required for a "
                  "business or a mixed purchase. Leave it blank for a wholly personal "
                  "purchase: no business purpose is invented, and the accepted capture "
                  f"records {classification_service.PERSONAL_PURPOSE_TEXT} as its "
                  "purpose, which the preview then shows.",
    )

    def __init__(self, *args, movement=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.movement = movement
        self.fields["expense_ledger"].queryset = expense_ledger_choices()
        if movement is not None:
            # The statement date is a fact about the register row, shown where the owner
            # reads it — never a value in the date field. The purchase date is the
            # owner's to type, and a preview without one is refused.
            self.fields["capture_date"].help_text = (
                "Type the date this purchase actually happened. Nothing is prefilled: the "
                f"statement date {movement.statement_date} is the date the institution "
                "reported, and it is never assumed to be the purchase date.")
            if "initial" not in kwargs:
                initial = self.initial if isinstance(self.initial, dict) else {}
                if movement.description:
                    initial.setdefault("description", movement.description)
                self.initial = initial
        self._gross_cents = abs(movement.amount_cents) if movement is not None else None

    def _to_cents(self, value, field):
        if value is None:
            return 0
        try:
            cents = int((value * 100).to_integral_value())
        except (InvalidOperation, ValueError):
            self.add_error(field, "Enter a valid dollar amount.")
            return None
        if cents < 0:
            self.add_error(field, "A part cannot be negative.")
            return None
        return cents

    def clean(self):
        cleaned = super().clean()
        if self.errors:
            return cleaned
        classification = cleaned.get("classification")
        business_cents = self._to_cents(cleaned.get("business_amount"), "business_amount")
        personal_cents = self._to_cents(cleaned.get("personal_amount"), "personal_amount")
        if business_cents is None or personal_cents is None:
            return cleaned

        if classification == EXPENSE_CLASS_BUSINESS and personal_cents:
            self.add_error("personal_amount", "A business-classified purchase cannot "
                           "carry a personal part: choose mixed with an exact split.")
        if classification == EXPENSE_CLASS_PERSONAL and business_cents:
            self.add_error("business_amount", "A personal-classified purchase cannot "
                           "carry a business part: choose mixed with an exact split.")
        if classification == EXPENSE_CLASS_MIXED and not (business_cents and personal_cents):
            self.add_error("business_amount", "A mixed purchase needs a positive business "
                           "part and a positive personal part.")

        total = business_cents + personal_cents
        if total <= 0:
            self.add_error("business_amount", "Enter the split: a purchase needs a "
                           "positive amount.")
        elif self._gross_cents is not None and total != self._gross_cents:
            self.add_error(
                "business_amount",
                f"The business and personal parts must add up to the exact "
                f"{self._gross_cents} cents this register row records.")

        if business_cents and cleaned.get("expense_ledger") is None:
            self.add_error("expense_ledger", "A business part needs an expense category "
                           "before it can be posted.")
        if business_cents == 0 and cleaned.get("expense_ledger") is not None:
            self.add_error("expense_ledger", "A wholly personal purchase has no business "
                           "expense category to record.")

        vendor = (cleaned.get("vendor") or "").strip()
        description = (cleaned.get("description") or "").strip()
        if not vendor and not description:
            self.add_error("description", "Enter a vendor or a description: use the "
                           "register row's own text when the institution named one.")

        # The purpose follows the classification, not the other way round. A wholly
        # personal purchase is not asked to name a business purpose — the accepted service
        # records its fixed accurate purpose text and the preview shows it — while a
        # business or mixed purchase needs the owner's own words before it can be posted.
        purpose = (cleaned.get("business_purpose") or "").strip()
        if classification != EXPENSE_CLASS_PERSONAL and not purpose:
            self.add_error("business_purpose", "State what this purchase was for the "
                           "business: a business or mixed purchase needs its own purpose. "
                           "A wholly personal purchase may leave it blank.")
        cleaned["business_purpose"] = purpose

        cleaned["business_cents"] = business_cents
        cleaned["personal_cents"] = personal_cents
        cleaned["expense_ledger_id"] = (cleaned["expense_ledger"].pk
                                        if cleaned.get("expense_ledger") else None)
        cleaned["vendor"] = vendor
        cleaned["description"] = description
        return cleaned

    def service_kwargs(self):
        cleaned = self.cleaned_data
        return {
            "classification": cleaned["classification"],
            "business_cents": cleaned["business_cents"],
            "personal_cents": cleaned["personal_cents"],
            "expense_ledger_id": cleaned["expense_ledger_id"],
            "capture_date": cleaned["capture_date"],
            "vendor": cleaned["vendor"],
            "description": cleaned["description"],
            "business_purpose": cleaned["business_purpose"],
        }


# --- the signed confirmation token -------------------------------------------------
#
# The token signs exactly what the owner reviewed: the action it authorizes, the
# movement, the actor, a fresh request UUID, the preview digest, every reviewed
# value, and — when competing candidates were listed — the reviewed-candidates
# acknowledgement this preview issued. A token signed with another page's salt, an
# expired token, a token for another movement or for the other action is refused
# before any write.


def _issue_token(preview, *, movement, actor, reviewed, review_required, acknowledgement):
    payload = {
        "v": 1,
        "action": ACTION_CONFIRM,
        "movement_id": movement.pk,
        "actor": actor,
        "request_uuid": str(uuid.uuid4()),
        "digest": preview.digest,
        "classification": reviewed["classification"],
        "business_cents": reviewed["business_cents"],
        "personal_cents": reviewed["personal_cents"],
        "expense_ledger_id": reviewed["expense_ledger_id"],
        "capture_date": reviewed["capture_date"].isoformat(),
        "vendor": reviewed["vendor"],
        "description": reviewed["description"],
        "business_purpose": reviewed["business_purpose"],
        "review_required": bool(review_required),
        "ack": acknowledgement,
    }
    return signing.dumps(payload, salt=PREVIEW_SIGNER_SALT)


def _read_token(submitted):
    """Return ``(payload, refusal_message)`` for a submitted token."""
    if not submitted:
        return None, ("No reviewed preview was attached to this confirmation: press "
                      "Preview (reads only) and confirm the exact facts it shows.")
    try:
        payload = signing.loads(submitted, salt=PREVIEW_SIGNER_SALT,
                                max_age=PREVIEW_MAX_AGE_SECONDS)
    except signing.SignatureExpired:
        return None, ("That reviewed preview has expired. Nothing was confirmed: review "
                      "the current facts and confirm a fresh preview.")
    except (signing.BadSignature, ValueError, TypeError):
        return None, ("That confirmation token was not signed by this classification "
                      "page for this movement review. Nothing was confirmed.")
    if not isinstance(payload, dict):
        return None, _malformed_token_refusal()
    ack = payload.get("ack")
    if (payload.get("v") != 1
            or payload.get("action") != ACTION_CONFIRM
            or not isinstance(payload.get("movement_id"), int)
            or not isinstance(payload.get("digest"), str)
            or not DIGEST_PATTERN.match(payload["digest"])
            or not isinstance(payload.get("request_uuid"), str)
            or not isinstance(payload.get("actor"), str)
            or payload.get("classification") not in CLASSIFICATION_LABELS
            or isinstance(payload.get("business_cents"), bool)
            or not isinstance(payload.get("business_cents"), int)
            or isinstance(payload.get("personal_cents"), bool)
            or not isinstance(payload.get("personal_cents"), int)
            or not (payload.get("expense_ledger_id") is None
                    or (isinstance(payload.get("expense_ledger_id"), int)
                        and not isinstance(payload.get("expense_ledger_id"), bool)))
            or not isinstance(payload.get("capture_date"), str)
            or not isinstance(payload.get("vendor"), str)
            or not isinstance(payload.get("description"), str)
            or not isinstance(payload.get("business_purpose"), str)
            or not isinstance(payload.get("review_required"), bool)
            or not (ack is None
                    or (isinstance(ack, str) and DIGEST_PATTERN.match(ack)))):
        return None, _malformed_token_refusal()
    return payload, None


def _malformed_token_refusal():
    return ("That confirmation token is incomplete or was not issued by this "
            "classification page's preview. Nothing was confirmed.")


def _token_is_for(request, movement, payload):
    """Refuse a token that was not issued for this movement and this action."""
    submitted_action = request.POST.get("action") or ""
    if payload["action"] != submitted_action:
        return ("That confirmation token was issued for a different action than the one "
                "submitted. Nothing was confirmed.")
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


# --- preview submit (read-only) ----------------------------------------------------


def _preview(request, movement):
    """Run the accepted read-only prepare for the exact split the owner entered."""
    form = ClassificationForm(request.POST, movement=movement)
    if not form.is_valid():
        return {"form": form}
    reviewed = form.service_kwargs()
    # A wholly personal purchase carries no purpose in the form, and the accepted service
    # records its fixed accurate purpose text. The preview digest signed into the token
    # below already covers that recorded text, and the confirmation re-applies the same
    # rule to the same submission, so the token stays the owner's own facts — blank or
    # not — while the preview and the audit show what is actually recorded.
    try:
        preview = classification_service.prepare_classification_preview(
            movement.pk, **reviewed)
    except classification_service.StatementClassificationError as exc:
        messages.error(request, f"{exc} No classification preview was shown, and nothing "
                                "was confirmed.")
        return {"form": form}
    context = preview.as_dict()
    # Turn the exact cents into dollars for display; the service keeps integer cents.
    context["business_dollars"] = _dollars(preview.business_cents)
    context["personal_dollars"] = _dollars(preview.personal_cents)
    context["classification_label"] = CLASSIFICATION_LABELS.get(
        preview.classification, preview.classification)
    context["blocked"] = list(preview.blocked)
    context["review_required"] = list(preview.review_required)

    acknowledgement = None
    if preview.review_required:
        acknowledgement = classification_service.candidates_acknowledgement(preview)
    if preview.blocked:
        # Not confirmable as it stands: it stays in Needs Review with its reason, and
        # no confirmation token is offered for a preview the service would refuse.
        context["confirmable"] = False
        context["token"] = None
    else:
        context["confirmable"] = True
        context["token"] = _issue_token(
            preview, movement=movement, actor=request.user.get_username(),
            reviewed=reviewed, review_required=preview.review_required,
            acknowledgement=acknowledgement)
    # The same bound, valid form is shown again beside the preview it produced, so the
    # owner confirms the exact numbers they entered, not a re-typed version.
    return {"preview": context, "form": form}


# --- confirm submit (the only write, entirely through the service) -----------------


def _confirm(request, movement):
    payload, refusal = _read_token(request.POST.get("token"))
    if refusal:
        messages.error(request, refusal)
        return {}
    refusal = _token_is_for(request, movement, payload)
    if refusal:
        messages.error(request, refusal)
        return {}
    reason = (request.POST.get("reason") or "").strip()
    if not reason:
        messages.error(
            request, "Confirming needs a reason in your own words: why this movement is "
                     "this purchase. Nothing was confirmed, and the preview you reviewed "
                     "is shown again below unchanged.")
        return _kept_preview_or_notice(request, movement, payload)
    if payload["review_required"] and not request.POST.get("acknowledge"):
        messages.error(
            request, "This preview listed competing recorded events or a supported "
                     "transfer pairing. Tick the acknowledgement that you weighed them "
                     "before recording a new event: nothing was confirmed, and no "
                     "candidate was dismissed.")
        return _kept_preview_or_notice(request, movement, payload)

    acknowledgement = payload["ack"] if payload["review_required"] else None
    try:
        result = classification_service.confirm_classification(
            payload["movement_id"],
            request_id=payload["request_uuid"], actor=payload["actor"], reason=reason,
            expected_digest=payload["digest"], reviewed_candidates_ack=acknowledgement,
            **_facts_from_token(payload))
    except classification_service.StatementClassificationError as exc:
        messages.error(request, f"{exc} Nothing was confirmed.")
        return {}
    receipt = result.as_dict()
    receipt["classification_label"] = CLASSIFICATION_LABELS.get(
        result.classification, result.classification)
    receipt["business_dollars"] = _dollars(result.business_cents)
    receipt["personal_dollars"] = _dollars(result.personal_cents)
    receipt["title"] = (
        "Classification already recorded — this request replayed the recorded claim "
        "instead of posting a second event."
        if result.replayed else "Expense classification confirmed.")
    return {"receipt": receipt}


def _kept_preview_or_notice(request, movement, payload):
    """Re-run the read-only prepare for exactly what the token signed. When the facts
    have not changed the same preview and token are shown again so the owner can add
    the missing reason or acknowledgement; when they have, the stale preview is dropped
    and the fresh page is shown instead."""
    try:
        preview = classification_service.prepare_classification_preview(
            payload["movement_id"], **_facts_from_token(payload))
    except classification_service.StatementClassificationError:
        preview = None
    if preview is None or preview.digest != payload["digest"]:
        messages.error(request, "The facts changed since that preview was signed: nothing "
                                "was confirmed, and the current page is shown instead.")
        return {}
    context = preview.as_dict()
    context["business_dollars"] = _dollars(preview.business_cents)
    context["personal_dollars"] = _dollars(preview.personal_cents)
    context["classification_label"] = CLASSIFICATION_LABELS.get(
        preview.classification, preview.classification)
    context["blocked"] = list(preview.blocked)
    context["review_required"] = list(preview.review_required)
    context["confirmable"] = not preview.blocked
    # The token is re-signed unchanged: same request UUID, same digest, so adding the
    # missing reason or acknowledgement confirms the very preview already reviewed.
    context["token"] = signing.dumps(payload, salt=PREVIEW_SIGNER_SALT)
    form = ClassificationForm(_form_data_from_token(payload), movement=movement)
    form.is_valid()  # re-render the reviewed values; the service already accepted them
    return {"preview": context, "form": form}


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


@login_required
def classify_movement(request, movement_pk):
    """One movement's guided forward expense classification.

    GET and the preview submit read only; only the confirm submit writes, and only
    through the accepted service, from the facts the signed token carries.
    """
    movement = get_object_or_404(
        StatementMovement.objects.select_related(
            "account", "original_row__statement_import"),
        pk=movement_pk)

    extra = {}
    if request.method == "POST":
        action = request.POST.get("action") or ""
        if action == ACTION_PREVIEW:
            extra = _preview(request, movement)
        elif action == ACTION_CONFIRM:
            extra = _confirm(request, movement)
        else:
            messages.error(request, "That action is not one this page offers. Nothing "
                                    "was confirmed.")
        if "preview" not in extra and "receipt" not in extra:
            form = extra.get("form")
            extra = {"form": form} if form is not None else {}

    resolution = StatementMovementResolution.objects.filter(movement=movement).first()
    facts = _movement_facts(movement)
    form = extra.get("form")
    if form is None:
        form = ClassificationForm(movement=movement)
    context = {
        "movement": movement,
        "facts": facts,
        "claim": _claim_facts(resolution) if resolution else None,
        "preview": extra.get("preview"),
        "receipt": extra.get("receipt"),
        "form": form,
    }
    return render(request, "core/statement_classification.html", context)
