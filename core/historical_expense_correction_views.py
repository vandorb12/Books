"""M6-004 correction slice: the guided correction page for one reviewed
historical expense (auth-gated: GET and preview read only, then explicit confirm).

Controlling documents: ``M6_004_TICKET.md`` and its closing note (reuse the guided
backfill write boundary; never browser-supplied journal lines), ``M6_PROGRESS.md``
(the correction gap this seam closes: ``HistoricalBatchCorrection`` is payment-keyed,
so the durable expense item needed its own guided path), ``M0_POSTING_RULES.md``
rules 2/5/7, ``M0_ACCOUNTING_CONTRACT.md`` and ``M0_CUTOVER_CONTRACT.md`` (the
corrected event and its opening bridge stay balanced against the verified anchor).

This module adds no posting logic of its own: it is the guided front end for the
accepted seam in ``core.historical_expense_corrections`` —
``prepare_historical_expense_correction`` for the read-only preview and
``confirm_historical_expense_correction`` as the single write path — at the same
preview/confirm boundary the guided receipt-backfill correction page uses.

* GET reads only: the durable item, what its batch originally reviewed, the
  classification, exact split and expense category that currently stand, the
  recorded correction ancestry, and the form prefilled with exactly what stands.
  It never writes anything.
* The preview POST validates the typed facts, calls the read-only domain plan and
  shows the exact linked reversal and replacement journal lines, the recomputed
  bridge, the verified anchor, the affected periods and the recorded refunds that
  guard the split. It writes nothing, and it issues the stable ``request_id`` the
  confirmation replays on — generated here, server-side.
* Only the confirm POST reaches the domain command. It carries a signed, timed
  preview token — bound to the signed-in actor, this item and the exact reviewed
  values, under this page's own salt — and re-parses the same typed amounts, so
  what is corrected is what was shown. The submitted values are first checked,
  field for field, against the signed preview before any digest is consulted: a
  valid token replayed with a changed split, category or reason is refused as no
  longer matching the preview, never accepted as a replay merely because its digest
  matches a recorded correction. Only when the submitted values are exactly the
  signed ones is a preview whose digest already stands as a recorded correction
  recognized read-only, so an exact retry is never reported as a fresh refusal or a
  second correction.

What the page offers is exactly what the seam may change: the corrected
classification, the exact business/personal split and the expense category. The
funding account, the economic date and the gross are the item's recorded facts and
are shown as held facts, never offered for editing; a funding or date change is
refused by the service, not routed somewhere else. No browser-supplied value names
an event key, a revision, a journal line or an anchor: the item is keyed by its
durable id under the account that recorded it, and the service derives the rest.
Money is typed as dollars with at most two decimals and converted to exact integer
cents.
"""

from decimal import Decimal
from uuid import uuid4

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from . import historical_batch as hb
from . import historical_expense_corrections as hxcorr
from .expense_review_views import _dollars, _exact_cents
from .models import (
    EXPENSE_CLASSIFICATION_CHOICES,
    FinancialAccount,
    HistoricalExpenseBatchItem,
    HistoricalExpenseCorrection,
    LEDGER_CATEGORY_EXPENSE,
    LEDGER_ROLE_EXPENSE,
    LedgerAccount,
)

#: This page's own signer salt: distinct from the receipt-correction page's salt
#: and from every other preview salt, so a confirmation token issued on another
#: page is never accepted here and vice versa.
PREVIEW_SIGNER_SALT = "core.historical_expense_correction_views.m6-004"
PREVIEW_MAX_AGE_SECONDS = int(getattr(
    settings, "HISTORICAL_EXPENSE_CORRECTION_PREVIEW_MAX_AGE_SECONDS", 900))

CLASSIFICATION_LABELS = dict(EXPENSE_CLASSIFICATION_CHOICES)

NOT_AN_ITEM = (
    "That historical expense is not a durable item of a confirmed backfill batch "
    "on this account, so this guided correction does not apply to it. Nothing was "
    "recorded."
)


class HistoricalExpenseCorrectionForm(forms.Form):
    """The corrected facts the owner proposes for one reviewed historical expense.

    The total, the funding account and the date are never typed: a historical
    expense correction changes the classification, the exact split and the expense
    category, and the two parts must add up to the item's recorded gross exactly.
    A wholly business correction has no personal part and a wholly personal one no
    business part; a mixed correction needs both above zero. The domain re-checks
    every one of these rules against the durable item.
    """

    classification = forms.ChoiceField(
        label="What was this purchase, correctly?",
        choices=[("", "Choose the correct use")] + list(EXPENSE_CLASSIFICATION_CHOICES),
    )
    expense_ledger = forms.ModelChoiceField(
        label="Expense category",
        queryset=LedgerAccount.objects.none(),
        required=False,
        empty_label="No category — no business part",
        help_text="Required when the corrected business part is more than zero.",
    )
    business_amount = forms.DecimalField(
        label="Corrected business part (dollars)",
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.00"),
        required=True,
    )
    personal_amount = forms.DecimalField(
        label="Corrected personal part (dollars)",
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.00"),
        required=True,
    )
    reason = forms.CharField(
        label="What was wrong, and what is correct?",
        widget=forms.Textarea(attrs={"rows": 3}),
        max_length=500,
        help_text="For example: the statement shows 60 business and 40 personal, "
        "but the batch reviewed it as wholly business.",
    )

    def __init__(self, item, *args, **kwargs):
        self.item = item
        super().__init__(*args, **kwargs)
        # Same offering rule the accepted review and forward-correction pages use:
        # active, posting-allowed expense categories in the item's own currency.
        self.fields["expense_ledger"].queryset = LedgerAccount.objects.filter(
            category=LEDGER_CATEGORY_EXPENSE,
            role=LEDGER_ROLE_EXPENSE,
            is_active=True,
            posting_allowed=True,
            currency=item.currency,
        ).order_by("code")

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("classification") is None or cleaned.get("business_amount") is None:
            return cleaned

        business_cents = _exact_cents(cleaned["business_amount"])
        personal_cents = _exact_cents(cleaned["personal_amount"])
        total_cents = self.item.amount_cents

        if business_cents + personal_cents != total_cents:
            self.add_error(
                None,
                f"A correction never changes the total: this historical expense is "
                f"recorded as ${_dollars(total_cents)} {self.item.currency}, and "
                f"${_dollars(business_cents)} + ${_dollars(personal_cents)} is not "
                "that amount.",
            )
            return cleaned

        classification = cleaned["classification"]
        if classification == "business" and personal_cents != 0:
            self.add_error("personal_amount", "A wholly business correction has no personal part.")
            return cleaned
        if classification == "personal" and business_cents != 0:
            self.add_error("business_amount", "A wholly personal correction has no business part.")
            return cleaned
        if classification == "mixed" and (business_cents == 0 or personal_cents == 0):
            self.add_error(
                None,
                "A mixed correction needs both parts above zero. Choose business or "
                "personal instead when one part is zero.",
            )
            return cleaned

        if business_cents > 0 and cleaned.get("expense_ledger") is None:
            self.add_error(
                "expense_ledger",
                "A corrected business part needs an expense category: choose which "
                "expense account it belongs in.",
            )
            return cleaned

        cleaned["business_cents"] = business_cents
        cleaned["personal_cents"] = personal_cents
        return cleaned

    def service_kwargs(self):
        """The one set of corrected facts the preview call uses."""
        ledger = self.cleaned_data.get("expense_ledger")
        return {
            "classification": self.cleaned_data["classification"],
            "business_cents": self.cleaned_data["business_cents"],
            "personal_cents": self.cleaned_data["personal_cents"],
            "expense_ledger_id": ledger.pk if ledger is not None else None,
            "reason": self.cleaned_data["reason"],
        }


def _expense_item(account, item_pk):
    """The durable historical-expense item this guided page may correct.

    ``404`` when no confirmed batch on this account recorded it: the correction is
    only ever offered over a durable batch item, never over an expense the browser
    names."""
    return get_object_or_404(
        HistoricalExpenseBatchItem.objects.select_related(
            "batch", "batch__account", "movement", "expense_review",
            "expense_review__capture", "expense_review__expense_ledger"),
        pk=item_pk, batch__account=account,
    )


def _expense_history_row(account, item_pk):
    """The read-model row for this item, or ``None``. The original-vs-current
    facts and the correction ancestry shown on the page come from this read, never
    from what the browser posted."""
    for row in hb.historical_batch_backfill_history(account):
        if row.get("kind") == "expense" and row["item_id"] == item_pk:
            return row
    return None


def _bridge_cells(bridge):
    if bridge is None:
        return None
    return {
        "economic_date": bridge["economic_date"],
        "lines": [
            {"label": f"{line['code']} · ledger account",
             "direction": line["direction"],
             "amount_cents": line["amount_cents"]}
            for line in bridge["lines"]
        ],
    }


def _preview_context(plan, request_id, *, account, item, payload_token):
    """Everything the preview card displays and the confirmation replays, taken
    from the plan's own recorded facts rather than from what the browser posted."""
    labels = {account.pk: f"{account.code} · {account.label}" for account in plan.accounts}
    return {
        "preview_classification": CLASSIFICATION_LABELS[plan.classification],
        "preview_expense_ledger": plan.expense_ledger,
        "preview_business_cents": plan.business_cents,
        "preview_personal_cents": plan.personal_cents,
        "preview_amount_cents": plan.amount_cents,
        "preview_economic_date": plan.economic_date,
        "preview_event_key": plan.item.event_key,
        "preview_target": plan.target_posting,
        "preview_refunded_cents": plan.refunded_cents,
        "preview_remaining_cents": plan.remaining_cents,
        "preview_reversal_lines": [
            {"label": labels.get(line["account_id"], f"ledger account {line['account_id']}"),
             "direction": line["direction"],
             "amount_cents": line["amount_cents"]}
            for line in plan.reversal_lines
        ],
        "preview_replacement_lines": [
            {"label": labels.get(line.account_id, f"ledger account {line.account_id}"),
             "direction": line.direction,
             "amount_cents": line.amount_cents}
            for line in plan.replacement_lines
        ],
        "preview_bridge_before": _bridge_cells(plan.bridge_before),
        "preview_bridge_after": _bridge_cells(plan.bridge_after),
        "preview_checkpoint": {
            "closing_date": plan.checkpoint["closing_date"],
            "closing_balance_cents": plan.checkpoint["closing_balance_cents"],
            "revision": plan.checkpoint["revision"],
        },
        "preview_batch_anchor": plan.batch_anchor,
        "preview_period": {"from": plan.period_from, "to": plan.period_to,
                           "needs_recheck": plan.needs_recheck},
        "preview_reconciliations": [
            {"account": row.account.name, "period_start": row.period_start,
             "period_end": row.period_end, "status": row.get_status_display()}
            for row in plan.reconciliations
        ],
        "preview_request_id": str(request_id),
        "preview_token": payload_token,
        # The exact amounts the confirmation re-posts, in the plain dollars form
        # the same form accepts back verbatim.
        "confirm_fields": {
            "classification": plan.classification,
            "expense_ledger": plan.expense_ledger.pk if plan.expense_ledger is not None else "",
            "business_amount": _dollars(plan.business_cents),
            "personal_amount": _dollars(plan.personal_cents),
            "reason": plan.reason,
        },
    }


def _signed_payload_matches_form(payload, form):
    """Whether a bound form parsed exactly the values the signed preview promised.

    The comparison is between the fields the preview signed and the field-cleaned
    values this submission parsed — never against the expense's current,
    post-correction classification or split. So it recognizes an exact retry of a
    recorded correction (the posted facts equal the signed facts, though the item's
    state has since changed) while a changed split, category or reason never matches,
    whether or not a correction with this digest already stands. A submission whose
    fields failed to parse is not a match; money is compared in exact integer cents.
    """
    cleaned = form.cleaned_data
    business_amount = cleaned.get("business_amount")
    personal_amount = cleaned.get("personal_amount")
    if business_amount is None or personal_amount is None:
        return False
    if "expense_ledger" not in cleaned:
        # A rejected or absent category selection is not the previewed one.
        return False
    ledger = cleaned["expense_ledger"]
    return (
        payload.get("classification") == cleaned.get("classification")
        and payload.get("business_cents") == _exact_cents(business_amount)
        and payload.get("personal_cents") == _exact_cents(personal_amount)
        and payload.get("expense_ledger_id")
        == (ledger.pk if ledger is not None else None)
        and payload.get("reason") == cleaned.get("reason")
    )


def _render(request, account, item, form, history=None, preview=None, refusals=None):
    return render(
        request,
        "core/historical_expense_correction.html",
        {
            "account": account,
            "item": item,
            "history": history,
            "form": form,
            "preview": preview,
            # Call the method: an unbound or clean form has no refusals, and an
            # uncalled method object would read as one on a page that refused nothing.
            "refusals": refusals if refusals is not None else form.non_field_errors(),
        },
    )


@login_required
def historical_expense_correction(request, account_pk, item_pk):
    """Correct one reviewed historical expense: the form states only the corrected
    classification, split and category; the GET prefills them with exactly what
    currently stands. Neither the GET nor the preview POST writes anything."""
    account = get_object_or_404(FinancialAccount, pk=account_pk)
    item = _expense_item(account, item_pk)

    if request.method == "POST":
        form = HistoricalExpenseCorrectionForm(item, request.POST)
        if not form.is_valid():
            return _render(request, account, item, form,
                           history=_expense_history_row(account, item.pk))
        request_id = uuid4()
        try:
            plan = hxcorr.prepare_historical_expense_correction(
                item.pk, request_id=request_id, **form.service_kwargs())
        except hxcorr.HistoricalExpenseCorrectionError as exc:
            # The read-only plan refused before anything could be confirmed: no
            # correction row, posting or bridge exists because none was written.
            form.add_error(None, f"{exc} Nothing was recorded.")
            return _render(request, account, item, form,
                           history=_expense_history_row(account, item.pk))
        payload = {
            "version": 1,
            "account_id": account.pk,
            "item_id": item.pk,
            "actor": request.user.username,
            "request_id": str(request_id),
            "classification": plan.classification,
            "business_cents": plan.business_cents,
            "personal_cents": plan.personal_cents,
            "expense_ledger_id": (plan.expense_ledger.pk
                                  if plan.expense_ledger is not None else None),
            "reason": plan.reason,
            "digest": plan.digest,
        }
        return _render(
            request, account, item, form,
            history=_expense_history_row(account, item.pk),
            preview=_preview_context(
                plan, request_id, account=account, item=item,
                payload_token=signing.dumps(payload, salt=PREVIEW_SIGNER_SALT),
            ),
        )

    row = _expense_history_row(account, item.pk)
    initial = {
        "classification": row["classification"],
        "expense_ledger": row["expense_ledger_id"],
        "business_amount": _dollars(row["business_cents"]),
        "personal_amount": _dollars(row["personal_cents"]),
    }
    return _render(request, account, item,
                   HistoricalExpenseCorrectionForm(item, initial=initial), history=row)


@login_required
@require_POST
def historical_expense_correction_confirm(request, account_pk, item_pk):
    """Confirm one previewed historical-expense correction. The only path that
    reaches the ledger, and it reaches it through exactly one service call."""
    account = get_object_or_404(FinancialAccount, pk=account_pk)
    item = _expense_item(account, item_pk)

    submitted = (request.POST.get("preview_token") or "").strip()
    try:
        payload = (signing.loads(submitted, salt=PREVIEW_SIGNER_SALT,
                                 max_age=PREVIEW_MAX_AGE_SECONDS)
                   if submitted else None)
    except signing.BadSignature:
        payload = None

    if not isinstance(payload, dict):
        messages.error(
            request,
            "No valid, unexpired preview was attached to this correction — a forged, "
            "expired or missing preview token is never accepted. Nothing was recorded: "
            "preview the exact effect and confirm that preview.",
        )
        return redirect("historical_expense_correction",
                        account_pk=account.pk, item_pk=item.pk)
    if (payload.get("actor") != request.user.username
            or payload.get("account_id") != account.pk
            or payload.get("item_id") != item.pk):
        messages.error(
            request,
            "That preview belongs to a different account, expense or signed-in owner. "
            "Nothing was recorded.",
        )
        return redirect("historical_backfill_history", account_pk=account.pk)

    # Validate the submitted values against the signed preview BEFORE deciding
    # whether this submission is a replay. A genuine, unexpired token replayed with
    # a changed split, category or reason is refused here: the submitted facts are
    # compared to the signed facts first, whatever the digest happens to match, so a
    # changed decision is never presented as the exact replay of a correction that
    # already stands.
    form = HistoricalExpenseCorrectionForm(item, request.POST)
    form_valid = form.is_valid()
    if not _signed_payload_matches_form(payload, form):
        messages.error(
            request,
            "The details submitted no longer match the details that were previewed. "
            "Nothing was recorded — preview again.",
        )
        return redirect("historical_expense_correction",
                        account_pk=account.pk, item_pk=item.pk)

    # The submitted facts are now known to be exactly the signed facts. A preview
    # whose digest already stands as a recorded correction is what it looks like: a
    # repeated submission of a confirmation that already corrected it. This read-only
    # fast path mirrors the domain's own replay recognition, so an exact retry is
    # never reported as a fresh refusal or a second correction — even though the
    # expense's current state now reflects that correction — because the comparison
    # above is against the signed preview, not against the changed current facts.
    already = HistoricalExpenseCorrection.objects.filter(
        item__batch__account=account, correction_signature=payload["digest"]
    ).first()
    if already is not None:
        messages.success(
            request,
            f"This exact correction (request {already.request_id}) was already "
            "confirmed once. Nothing was corrected or bridged a second time.",
        )
        return redirect("historical_backfill_history", account_pk=account.pk)

    # Not yet recorded: confirm the fresh correction. The signed facts are what the
    # seam posts; the form's full cross-field rules are re-checked as a guard before
    # the single write, and a submission that would not validate is refused with
    # nothing recorded.
    if not form_valid:
        form.add_error(
            None,
            "The confirmation was refused before anything was recorded. Fix the "
            "details and preview again.",
        )
        return _render(request, account, item, form,
                       history=_expense_history_row(account, item.pk))

    try:
        recorded = hxcorr.confirm_historical_expense_correction(
            item.pk,
            request_id=payload["request_id"],
            classification=payload["classification"],
            business_cents=payload["business_cents"],
            personal_cents=payload["personal_cents"],
            expense_ledger_id=payload["expense_ledger_id"],
            reviewer=request.user.username,
            reason=payload["reason"],
            expected_digest=payload["digest"],
        )
    except hxcorr.HistoricalExpenseCorrectionError as exc:
        # Expected domain refusals (a stale preview, a moved anchor or revision, a
        # locked period, a recorded refund or billing guard): the command refuses
        # inside its own write transaction and rolls back completely.
        messages.error(
            request,
            f"{exc} Nothing was recorded — your page still shows the expense as it "
            "now stands, so preview again and confirm the current preview.",
        )
        return redirect("historical_expense_correction",
                        account_pk=account.pk, item_pk=item.pk)

    messages.success(
        request,
        f"Historical expense corrected once: {recorded.event_key} revision "
        f"{recorded.previous_revision} was corrected to revision {recorded.revision} "
        f"(journal entry {recorded.entry_id}), with its opening bridge corrected "
        f"alongside it (entry {recorded.bridge_entry_id}) so the verified anchor "
        f"still balances. ${_dollars(recorded.business_cents)} business and "
        f"${_dollars(recorded.personal_cents)} personal now stand; the original "
        "batch item, its accepted review and its original posting are unchanged.",
    )
    return redirect("historical_backfill_history", account_pk=account.pk)