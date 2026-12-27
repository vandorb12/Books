"""M5-002: the guided expense review page (auth-gated: preview, then explicit confirm).

Controlling documents: ``M5_002_TICKET.md`` (on the authenticated expense detail,
guide the owner through classification, a usable funding account, exact
business/personal cents and an active business expense ledger category when
applicable; unknown facts stay in Needs Review; show the exact posting preview
including an explicit no-business-posting result), ``M0_ACCOUNTING_CONTRACT.md``
("Two scopes, one source event" and its posting examples: personal use of
business funds is an Owner Draw, a business purchase paid from a personal account
settles against Owner Contribution, personal funds spent on personal use post
nothing), ``M0_POSTING_RULES.md`` (human confirmation, one posting per economic
event, source preservation) and ``M0_TECHNICAL_PLAN.md`` (exact integer cents).

This module adds no posting logic of its own. It is the guided front end for the
accepted M5-002 service in ``core.expense_review``: ``prepare_expense_review``
for the read-only exact preview and ``confirm_expense_review`` as the single write
path, at the same preview/confirm boundary the accepted M4-003 C1b receipt review
and M4-005 cutover pages use:

* GET reads only. It shows the capture, its honest review state, an accepted
  immutable review with its journal entry (or its audited no-post decision), the
  plain reason a capture cannot be reviewed here yet, and the empty form. It
  never writes a posting or a review.
* The preview submit (``action=preview``) validates the typed facts, calls the
  read-only domain plan and shows its exact journal lines, the business and
  personal totals, the statement reconciliations the review touches and an
  explicit no-post outcome. It writes nothing.
* Only the confirm submit (``action=confirm``) reaches the domain command, with
  the same reviewed facts, the signed-in actor and the digest of the preview the
  owner was shown. The command re-reads every fact fresh inside its own write
  transaction, refuses a stale or changed preview, and posts exactly the
  previewed lines once. A refusal leaves nothing recorded and keeps the typed
  values on the page so a fresh preview is one submit away.

The digest is the domain's own salted HMAC over the exact previewed source,
evidence, account and reconciliation facts, so it cannot be forged from the
browser and it is not a separate authority: confirmation re-derives it from
freshly loaded rows and refuses unless it matches. No browser-supplied value
selects an event key, revision, journal line or capture: those come from the
capture itself. The capture's own facts (date, vendor, description, amount,
currency, purpose) are never form fields. Money is typed as dollars with at most
two decimals and converted to exact integer cents before it reaches the service.
"""

from decimal import Decimal

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from . import expense_review as er
from .models import (
    EXPENSE_CLASSIFICATION_CHOICES,
    EXPENSE_CLASS_BUSINESS,
    EXPENSE_CLASS_MIXED,
    EXPENSE_CLASS_PERSONAL,
    LEDGER_CATEGORY_EXPENSE,
    LEDGER_ROLE_EXPENSE,
    ExpenseCapture,
    ExpenseReview,
    FinancialAccount,
    LedgerAccount,
    PostingRecord,
)

PREVIEW_ACTION = "preview"
CONFIRM_ACTION = "confirm"

#: A capture linked to a client purchase is gated by the domain's own
#: compatibility read (``expense_review.purchase_review_blocker``): the same
#: specific reason the capture detail page shows and the same refusal the review
#: service would raise, so the page can never disagree with the service. There
#: is no blanket legacy refusal any more: a compatible link is reviewable.
POSTED_GATE = (
    "This capture already has postings without a matching expense review. Correct "
    "the existing postings through the auditable correction path before starting a "
    "new review."
)

IMMUTABLE_MESSAGE = (
    "This capture already has an accepted expense review, and an accepted review is "
    "immutable: it is never re-reviewed, re-posted or edited. A later mistake is "
    "fixed through the reviewed correction path. Nothing was recorded."
)


def _exact_cents(value):
    """Exact integer cents from dollars typed with at most two decimals.

    ``forms.DecimalField`` already refuses more than two decimal places, so this
    is an exact scale change on a ``Decimal`` — never a binary float round-trip
    (M0_TECHNICAL_PLAN.md, persisted money)."""
    return int((value * 100).to_integral_value())


def _dollars(cents):
    """Exact two-decimal dollars for one integer-cent amount."""
    cents = int(cents)
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}{cents // 100}.{cents % 100:02d}"


class ExpenseReviewForm(forms.Form):
    """The reviewed facts the owner supplies for one capture.

    The split fields are dollars with exactly two decimals and are converted to
    integer cents here, so the service only ever receives exact cents. A wholly
    business or wholly personal review always uses the whole capture amount: its
    split is derived from the captured amount, and a typed value that contradicts
    that is refused instead of silently ignored. Mixed use requires both explicit
    amounts and they must add up to the capture exactly — the domain re-checks the
    same total, so a one-cent mismatch cannot reach a preview or a posting.
    """

    classification = forms.ChoiceField(
        label="What was this purchase for?",
        choices=[("", "Choose: business, personal, or both")]
        + list(EXPENSE_CLASSIFICATION_CHOICES),
        required=True,
        help_text="An unknown purpose stays in Needs Review; nothing here is guessed.",
    )
    funding_account = forms.ModelChoiceField(
        label="Which account actually paid?",
        queryset=FinancialAccount.objects.none(),
        required=True,
        empty_label="Choose the account that paid",
        help_text="The real account the money left, never a guess. A business account "
        "settles in its own ledger account; a personal account settles against Owner "
        "Contribution, never as a business cash asset.",
    )
    expense_ledger = forms.ModelChoiceField(
        label="Business expense category",
        queryset=LedgerAccount.objects.none(),
        required=False,
        empty_label="None - this purchase has no business part",
        help_text="Required whenever any part is business. Leave it on 'None' only for "
        "a wholly personal purchase.",
    )
    business_amount = forms.DecimalField(
        label="Business part (dollars)",
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.00"),
        required=False,
        help_text="Leave blank for a wholly business purchase: it always uses the whole "
        "capture amount. Fill both amounts only for mixed use.",
    )
    personal_amount = forms.DecimalField(
        label="Personal part (dollars)",
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.00"),
        required=False,
        help_text="Leave blank for a wholly personal purchase. Personal use of business "
        "funds is recorded as an Owner Draw.",
    )

    def __init__(self, capture, *args, **kwargs):
        self.capture = capture
        super().__init__(*args, **kwargs)
        # Only accounts that could actually fund this capture are offered: active,
        # in the capture's currency. The domain re-validates the chosen row.
        self.fields["funding_account"].queryset = FinancialAccount.objects.filter(
            is_active=True, currency=capture.currency
        ).order_by("ownership", "name")
        # Only a posting-usable expense category, in the capture's currency.
        self.fields["expense_ledger"].queryset = LedgerAccount.objects.filter(
            category=LEDGER_CATEGORY_EXPENSE,
            role=LEDGER_ROLE_EXPENSE,
            is_active=True,
            posting_allowed=True,
            currency=capture.currency,
        )

    def clean(self):
        cleaned = super().clean()
        classification = cleaned.get("classification")
        if not classification or cleaned.get("funding_account") is None:
            return cleaned

        total = self.capture.amount_cents
        typed_business = cleaned.get("business_amount")
        typed_personal = cleaned.get("personal_amount")

        if classification == EXPENSE_CLASS_MIXED:
            missing = [
                (field, message)
                for field, message in (
                    ("business_amount", "Mixed use needs the business amount as well."),
                    ("personal_amount", "Mixed use needs the personal amount as well."),
                )
                if cleaned.get(field) is None
            ]
            for field, message in missing:
                self.add_error(field, message)
            if missing:
                return cleaned

            business_cents = _exact_cents(typed_business)
            personal_cents = _exact_cents(typed_personal)
            if business_cents <= 0 or personal_cents <= 0:
                self.add_error(
                    None,
                    "Mixed use needs a business part and a personal part, each above "
                    "$0.00. Choose Business or Personal for a single-sided purchase.",
                )
                return cleaned
            if business_cents + personal_cents != total:
                self.add_error(
                    None,
                    f"The two parts must add up to the capture exactly: "
                    f"${_dollars(business_cents)} + ${_dollars(personal_cents)} is not "
                    f"${_dollars(total)} {self.capture.currency}.",
                )
                return cleaned
        else:
            # Business or Personal: the split is derived from the capture amount,
            # never from a typed value, so a single-sided purchase cannot be
            # silently half-entered. A typed amount that contradicts that is
            # refused instead of being quietly ignored. A classification outside
            # the accepted three derives nothing at all.
            is_business = classification == EXPENSE_CLASS_BUSINESS
            is_personal = classification == EXPENSE_CLASS_PERSONAL
            if not (is_business or is_personal):
                return cleaned
            business_cents = total if is_business else 0
            personal_cents = total - business_cents
            whole = (
                "A wholly business purchase"
                if is_business
                else "A wholly personal purchase"
            )
            if typed_business is not None and _exact_cents(typed_business) != business_cents:
                self.add_error(
                    "business_amount",
                    f"{whole} always uses the whole capture amount: "
                    f"${_dollars(total)} {self.capture.currency}. Leave this blank or "
                    f"type exactly that amount.",
                )
                return cleaned
            if typed_personal is not None and _exact_cents(typed_personal) != personal_cents:
                self.add_error(
                    "personal_amount",
                    f"{whole} always uses the whole capture amount: "
                    f"${_dollars(total)} {self.capture.currency}. Leave this blank or "
                    f"type exactly that amount.",
                )
                return cleaned

        if business_cents > 0 and cleaned.get("expense_ledger") is None:
            self.add_error(
                "expense_ledger",
                "Choose the business expense category that carries the business part. "
                "A review without one is only valid when the business part is zero.",
            )
            return cleaned

        cleaned["business_cents"] = business_cents
        cleaned["personal_cents"] = personal_cents
        return cleaned

    def service_kwargs(self):
        """The one set of reviewed facts every prepare and confirm call uses.

        Preview and confirm pass the identical keyword arguments, so what the
        owner previewed is what the confirmation re-derives and posts."""
        ledger_account = self.cleaned_data.get("expense_ledger")
        return {
            "classification": self.cleaned_data["classification"],
            "funding_account_id": self.cleaned_data["funding_account"].pk,
            "expense_ledger_id": None if ledger_account is None else ledger_account.pk,
            "business_cents": self.cleaned_data["business_cents"],
            "personal_cents": self.cleaned_data["personal_cents"],
        }


def _accepted_review(capture):
    """The capture's accepted review row, or ``None`` when it is unreviewed."""
    try:
        return capture.expense_review
    except ExpenseReview.DoesNotExist:
        return None


def _review_entry_url(review):
    """The journal entry an accepted review stands on, or ``None`` for the audited
    no-post decision."""
    if review is None or review.no_business_posting:
        return None
    entry_id = review.posting_record.entry_id
    if entry_id is None:
        return None
    return reverse("journal_entry", args=[entry_id])


def _gate(capture, review):
    """Plain-language reason this capture cannot be reviewed here, or ``None``.

    Reported honestly before the owner types anything, so a blocked capture never
    offers a form whose preview would only be refused. A capture linked to a
    client purchase is gated by the domain's own compatibility read: only an
    ambiguous link (a different date or amount, no recorded purpose, existing
    billing history, or journal evidence already naming the capture or purchase)
    blocks it, and a compatible link offers the review as wholly business."""
    if review is not None:
        return None
    if capture.linked_purchase_id is not None:
        blocker = er.purchase_review_blocker(capture)
        if blocker is not None:
            return blocker
    if PostingRecord.objects.filter(event_key=capture.derived_event_key).exists():
        return POSTED_GATE
    return None


def _initial_funding_account(capture):
    """Safe initial display only: the capture's own known funding account, when it
    is still active and in the capture's currency.

    Classification and the split are never prefilled: an unknown fact stays
    explicitly unresolved rather than quietly defaulted."""
    account = capture.funding_account
    if account is not None and account.is_active and account.currency == capture.currency:
        return {"funding_account": account.pk}
    return {}


def _preview_rows(plan):
    """The plan's exact journal lines, named the way the journal will name them."""
    labels = {account.pk: f"{account.code} · {account.label}" for account in plan.accounts}
    return [
        {
            "label": labels.get(line.account_id, f"ledger account {line.account_id}"),
            "direction": line.direction,
            "amount_cents": line.amount_cents,
            "currency": line.currency,
            "memo": line.memo,
        }
        for line in plan.lines
    ]


def _reconciliation_rows(plan):
    """The overlapping reconciliation checkpoints the preview reported, in the
    owner's own terms."""
    return [
        {
            "account": row.account.name,
            "period_start": row.period_start,
            "period_end": row.period_end,
            "status": row.get_status_display(),
        }
        for row in plan.reconciliations
    ]


def _preview_context(plan):
    """Everything the preview cards display, taken from the plan's own recorded
    facts rather than from what the browser posted back."""
    return {
        "preview_lines": _preview_rows(plan),
        "preview_digest": plan.digest,
        "preview_classification": plan.classification,
        "preview_business_cents": plan.business_cents,
        "preview_personal_cents": plan.personal_cents,
        "preview_no_post": not plan.lines,
        "preview_funding": plan.funding_account,
        "preview_ledger": plan.expense_ledger,
        "preview_evidence": plan.evidence,
        "reconciliation_rows": _reconciliation_rows(plan),
    }


def _render(request, capture, review, gate, form, extra=None):
    context = {
        "capture": capture,
        "review": review,
        "review_entry_url": _review_entry_url(review),
        "gate": gate,
        "offer_review": review is None and gate is None,
        "missing_items": capture.missing_review_items,
        "form": form,
    }
    if extra:
        context.update(extra)
    return render(request, "core/expense_review.html", context)


@login_required
def expense_review(request, pk):
    """One capture's guided review: typed facts -> exact read-only preview ->
    explicit confirm. GET reads only and never writes a posting or a review."""
    capture = get_object_or_404(
        ExpenseCapture.objects.select_related(
            "category", "payment_source", "funding_account", "linked_purchase"
        ),
        pk=pk,
    )
    review = _accepted_review(capture)
    gate = _gate(capture, review)

    if request.method == "POST":
        return _handle_review_post(request, capture, review, gate)

    return _render(
        request,
        capture,
        review,
        gate,
        ExpenseReviewForm(capture, initial=_initial_funding_account(capture)),
    )


def _handle_review_post(request, capture, review, gate):
    """Preview or confirm one capture. Only the confirm branch can reach the ledger."""
    if review is not None:
        messages.error(request, IMMUTABLE_MESSAGE)
        return redirect("expense_review", pk=capture.pk)
    if gate is not None:
        messages.error(request, gate + " Nothing was recorded.")
        return redirect("expense_review", pk=capture.pk)

    action = (request.POST.get("action") or PREVIEW_ACTION).strip().lower()
    form = ExpenseReviewForm(capture, request.POST)

    if action == CONFIRM_ACTION:
        digest = (request.POST.get("preview_digest") or "").strip()
        if not form.is_valid():
            messages.error(
                request,
                "The confirmation was refused before anything was recorded. Fix the "
                "details, preview the exact effect again, and confirm that preview.",
            )
            return _render(request, capture, None, None, form)
        if not digest:
            messages.error(
                request,
                "No preview was attached to this confirmation, so nothing was "
                "recorded. Preview the exact effect first, then confirm it.",
            )
            return _render(request, capture, None, None, form)
        try:
            stored = er.confirm_expense_review(
                capture.pk,
                actor=request.user.get_username(),
                expected_digest=digest,
                **form.service_kwargs(),
            )
        except er.ExpenseReviewError as exc:
            # The command refused inside its own write transaction: no posting and
            # no review row exist. The typed values stay on the page, so a fresh
            # preview is one submit away (M5_002_TICKET: a stale preview requires
            # a new preview before posting).
            messages.error(
                request,
                f"{exc} Nothing was recorded — your entries are still here, so "
                "preview again and confirm the new preview.",
            )
            return _render(request, capture, None, None, form)

        entry_id = stored.posting_record.entry_id
        amounts = (
            f"${_dollars(stored.business_cents)} business and "
            f"${_dollars(stored.personal_cents)} personal, paid from "
            f"{stored.funding_account.name}"
        )
        if stored.no_business_posting:
            messages.success(
                request,
                f"Review recorded once: {amounts}. Personal use of personal funds "
                "posts no business journal lines, so this stands as the explicit "
                "no-post decision — never a blank or guessed journal.",
            )
        else:
            messages.success(
                request,
                f"Review recorded once: {amounts}. Journal entry {entry_id}, event "
                f"{stored.event_key} revision {stored.revision}.",
            )
        return redirect("expense_review", pk=capture.pk)

    # Preview (the default, and any unrecognised action): read-only, writes nothing.
    if not form.is_valid():
        return _render(request, capture, None, None, form)
    try:
        plan = er.prepare_expense_review(capture.pk, **form.service_kwargs())
    except er.ExpenseReviewError as exc:
        # A domain refusal (unusable funding account, locked period, a purpose the
        # capture does not record): keep the typed values and explain, on a page
        # that recorded nothing.
        form.add_error(None, f"{exc} Nothing was recorded.")
        return _render(request, capture, None, None, form)
    return _render(request, capture, None, None, form, extra=_preview_context(plan))
