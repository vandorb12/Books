"""M6-005 UI slice A — the owner's statement reconciliation screens.

Controlling contracts: M6_005_TICKET.md checkpoint 3 (the guided owner review
screens), M0_CUTOVER_CONTRACT.md §§ Registers and Coverage, M0_REPORTS.md
§ Common controls, M0_TECHNICAL_PLAN.md (protected document storage),
M0_RETENTION.md, DEC-CLOSE-001. This slice wires the screens to the already
accepted services and adds no new one:

* GET lists one account's protected statement evidence metadata and its
  reviewed periods with stable links, reports the verified checkpoint anchor,
  and shows the first/later/historical input form. Each displayed period also
  carries a read-only effective status derived from the current verified
  checkpoint and the accepted review lineage through the new
  ``statement_reconciliation_status`` module: a stored Reconciled period whose
  root checkpoint changed or whose reviewed chain no longer re-resolves is
  shown as stale with a plain-language reason (including a stale ancestor or a
  changed/unavailable root), while a stored Needs Recheck stays Needs Recheck
  and a stored lock stays locked — the page never unlocks, amends or rechecks
  anything, and historical reconstructions stay separately labelled.
* The upload POST preserves one statement PDF for this account through the
  accepted ``capture_statement_evidence``. It confirms no reconciliation.
* The preview POST is read-only: it calls ``preview_statement_reconciliation``
  with the selected protected PDF identity and the owner's explicitly reviewed
  full-statement coverage, then shows the exact arithmetic (opening balance +
  every signed canonical movement = computed closing), the variance against the
  typed statement balance, coverage gaps and overlaps, unresolved rows and the
  source-row lineage.
* The evidence GET serves the preserved original as an authenticated attachment
  through ``open_original``, keyed by the account-scoped stable evidence id.
  Nothing is read from MEDIA_ROOT or any public path.

Confirmation is bound to the signed preview: the preview signs the exact
reviewed facts the confirmation binds (actor, account, request UUID, preview
digest, bounds, typed balances, evidence identity, reviewed coverage with its
evidence label, historical opening cents and recheck target), and the confirm
POST replays only those signed facts, plus the owner's typed reason, through
the accepted ``confirm_statement_reconciliation``. A token that fails signing,
has expired, names another account or another actor, or arrives without a
reason is refused with a message and nothing is reconciled. No total is
invented: every number confirmed is a number the read-only preview signed.
The formal lock/unlock policy stays OPEN (M4-PERIOD-001), so this page offers
no lock, unlock or adjustment action.

When a recheck preview carries replaced-opening facts, the page shows both
identities beside each other before the Confirm button — the opening checkpoint
the stored review was taken against and the one standing now (revision, closing
date, amount, source), plus the current bridge identity when the recheck
reconfirms through one — or, for a replaced-lineage recheck, the predecessor
review the stored review recorded and the one this preview now resolves. Each
is rendered from a copy, so the signed preview snapshot/digest is unchanged, and
the copy never promises recovery for a later or unresolved opening change this
preview does not itself resolve. A remainder recheck — the M6-005 guided path for
a Needs Recheck period a later verified checkpoint cut through — names the
stored bounds, the head range the current verified checkpoint now covers, the
reviewed remainder and the checkpoint identity, and says plainly that
confirming amends the checkpoint to the remainder while the earlier review
stays in the history. A clearly separate, non-blocking follow-up
section links the existing invoice (unpaid balances), unbilled-work, expense-
capture and purchase screens for optional missing receipt evidence; it reports
no counts and asserts no status about them and decides no statement arithmetic.

The account coverage page (M6-005 checkpoint 3, the owner-facing half of the
coverage read-model handoff) is a separate GET-only page in this module:
``account_coverage`` requires the owner to type an inclusive start and end
date, calls only ``core.statement_coverage.account_statement_coverage`` for
the account named in the address, and renders exactly what that read model
reports — verified ranges by class, every bounded gap with its kind and
reason, stale and unknown day summaries, overlap warnings, per-period stored
and effective facts, and the read model's own claims. Missing, malformed or
reversed dates return the form with errors and no coverage; no range is ever
invented or prefilled; another account's facts are a 404; a POST is refused
before anything is read; nothing is written, and no stored source file is
re-read, re-opened or re-hashed by this view.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import InvalidOperation

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.http import FileResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET

from . import ledger_cutover
from .models import (
    ACCOUNT_TYPE_CREDIT_CARD,
    RECONCILIATION_LOCKED,
    RECONCILIATION_STATUS_CHOICES,
    FinancialAccount,
    StatementReconciliation,
    StatementReconciliationEvidence,
)
from .statement_reconciliation import (
    RESOLUTION_RESOLVED,
    StatementReconciliationPreviewError,
    preview_statement_reconciliation,
)
from .statement_reconciliation_confirmation import (
    StatementReconciliationConfirmationError,
    confirm_statement_reconciliation,
)
from .statement_reconciliation_evidence import (
    MAX_EVIDENCE_BYTES,
    StatementEvidenceError,
    capture_statement_evidence,
    evidence_identity,
    open_original,
)
from .statement_coverage import (
    COVERAGE_CHECKPOINT,
    COVERAGE_FORWARD,
    COVERAGE_RECONSTRUCTED,
    GAP_AFTER_CHECKPOINT,
    GAP_AFTER_COVERAGE,
    GAP_BEFORE_CHECKPOINT,
    GAP_BEFORE_FIRST_COVERAGE,
    GAP_BETWEEN_COVERAGE,
    GAP_NO_COVERAGE,
    GAP_STALE_REVIEW,
    GAP_UNKNOWN_LINEAGE,
    StatementCoverageError,
    account_statement_coverage,
)
from .report_links import safe_return_url
from .statement_reconciliation_status import effective_status_for_period

PREVIEW_SIGNER_SALT = "core.statement_reconciliation_views.m6-005"
PREVIEW_MAX_AGE_SECONDS = int(getattr(
    settings, "STATEMENT_RECONCILIATION_PREVIEW_MAX_AGE_SECONDS", 900))

ACTION_UPLOAD = "upload"
ACTION_PREVIEW = "preview"
#: The confirm action name: a confirm submit is handled by ``_handle_confirm``,
#: which trusts only the signed preview token and the typed reason.
ACTION_CONFIRM = "confirm"

EVIDENCE_ROWS_SHOWN = 20
PERIODS_SHOWN = 20
MOVEMENT_ROWS_SHOWN = 100

STATUS_LABELS = dict(RECONCILIATION_STATUS_CHOICES)


# --- display helpers -----------------------------------------------------------


def _dollars(cents):
    """Exact two-decimal dollars for one signed integer-cent amount."""
    cents = int(cents)
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}{cents // 100}.{cents % 100:02d}"


def _signed(cents):
    """One cent amount with its sign written out, for an equation row."""
    return f"+{_dollars(cents)}" if cents >= 0 else _dollars(cents)


def _balance_noun(account):
    return ("amount owed" if account.account_type == ACCOUNT_TYPE_CREDIT_CARD
            else "funds held")


# --- the evidence upload form (the only write this slice makes) ----------------


class StatementEvidenceUploadForm(forms.Form):
    """One protected statement PDF for the account named in the address.

    The account is never chosen here: the accepted capture service is called
    with the account this page is scoped to. The hidden request id makes a
    resubmitted capture replay the recorded evidence row instead of preserving
    the same file twice. Size is bounded here and bounded again inside the
    service, and the service is what refuses a non-PDF or an unsafe name.
    """

    file = forms.FileField(
        label="Statement PDF",
        help_text=f"The statement file as the institution issued it, at most "
                  f"{MAX_EVIDENCE_BYTES} bytes. Only a PDF is preserved, and "
                  "a saved file is never overwritten or edited in place.")
    request_id = forms.UUIDField(widget=forms.HiddenInput)

    def clean_file(self):
        upload = self.cleaned_data["file"]
        if upload.size > MAX_EVIDENCE_BYTES:
            raise forms.ValidationError(
                f"file too large: {upload.size} bytes (limit "
                f"{MAX_EVIDENCE_BYTES})")
        return upload


# --- the statement input form (read-only preview only) -------------------------


class StatementReconcileForm(forms.Form):
    """The bounds and balances the owner reads off one statement.

    Nothing is prefilled from a register, a report or a previous period: the
    bounds, the signed statement closing balance and, for a reconstructed
    earlier period, the reconstructed opening balance are typed facts. The sign
    belongs to the statement and to the account's own balance direction, so a
    negative closing balance — an overdrawn cash account or a card credit — is a
    valid statement fact and is never refused. Every rule checked here is
    checked again by the accepted preview service.
    """

    period_start = forms.DateField(
        label="Statement period starts",
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        help_text="The first date this statement covers. A forward period starts "
                  "the day after the verified checkpoint's closing date, or the "
                  "day after one already reviewed period that bridges the gap.")
    period_end = forms.DateField(
        label="Statement period ends",
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        help_text="The last date this statement covers, inclusive. A historical "
                  "reconstruction must end exactly on the verified closing date.")
    statement_balance = forms.DecimalField(
        label="Statement closing balance (signed, USD)",
        max_digits=14, decimal_places=2,
        widget=forms.NumberInput(attrs={"step": "0.01", "placeholder": "1150.00"}),
        help_text="The closing balance exactly as the statement prints it, sign "
                  "included. It is compared with the arithmetic and is never "
                  "adjusted to fit it.")
    historical_opening_balance = forms.DecimalField(
        label="Reconstructed opening balance (optional, USD)", required=False,
        max_digits=14, decimal_places=2,
        widget=forms.NumberInput(attrs={"step": "0.01"}),
        help_text="Only for an earlier period reconstructed backwards from the "
                  "verified checkpoint: the opening balance you reviewed for it. "
                  "Leave it blank for a forward period.")
    recheck_of = forms.IntegerField(
        label="Recheck this checkpoint id (optional)", required=False,
        min_value=1,
        help_text="Only to reconfirm one exact existing checkpoint that a "
                  "correction moved to Needs Recheck, or whose reviewed prior "
                  "period has since been replaced, or whose opening checkpoint "
                  "was replaced at the same closing date, or — when a later "
                  "verified checkpoint now covers the first days of a Needs "
                  "Recheck period — to reconfirm that period's remaining dates "
                  "from the verified closing onward. Leave it blank for new work.")
    evidence = forms.ModelChoiceField(
        label="Protected statement PDF", required=False,
        queryset=StatementReconciliationEvidence.objects.none(),
        empty_label="No protected PDF selected (the preview reports this)",
        help_text="The saved statement file whose closing balance you typed above.")
    full_statement_coverage = forms.BooleanField(
        required=False,
        label="This PDF covers every date in the period above",
        help_text="Tick only when you have reviewed this statement file as "
                  "covering the whole period. Coverage is what you declare here: "
                  "dates alone never count as coverage, and a period can balance "
                  "and still lack coverage.")

    def __init__(self, *args, account=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.account = account
        if account is not None:
            self.fields["evidence"].queryset = (
                StatementReconciliationEvidence.objects
                .filter(account_id=account.pk)
                .order_by("-created_at", "id"))

    def _to_cents(self, value, field):
        if value is None:
            return None
        try:
            return int((value * 100).to_integral_value())
        except (InvalidOperation, ValueError):
            self.add_error(
                field, "Enter a valid dollar amount with at most two decimal "
                       "places: nothing is rounded.")
            return None

    def clean(self):
        cleaned = super().clean()
        if self.errors:
            return cleaned
        start = cleaned.get("period_start")
        end = cleaned.get("period_end")
        if start is not None and end is not None and end < start:
            self.add_error("period_end", "The period cannot end before it starts.")
            return cleaned
        statement_cents = self._to_cents(
            cleaned.get("statement_balance"), "statement_balance")
        historical_cents = self._to_cents(
            cleaned.get("historical_opening_balance"),
            "historical_opening_balance")
        if statement_cents is None:
            return cleaned
        if (cleaned.get("full_statement_coverage")
                and cleaned.get("evidence") is None):
            self.add_error(
                "full_statement_coverage",
                "Name the protected PDF this coverage refers to: coverage is "
                "always a named source, never a date range on its own.")
            return cleaned
        cleaned["statement_balance_cents"] = statement_cents
        cleaned["historical_opening_cents"] = historical_cents
        return cleaned


# --- the account page ----------------------------------------------------------


@login_required
def reconcile_account(request, account_pk):
    """One account's statement reconciliation page.

    GET reads only: the verified checkpoint anchor, the protected statement
    evidence this account preserves, its reviewed periods with stable links, and
    the input form. The upload POST preserves one statement PDF for this account
    and reconciles nothing. The preview POST reads only. The confirm POST
    reconciles one reviewed period through the accepted confirmation service,
    bound to the signed preview token.
    """
    account = get_object_or_404(FinancialAccount, pk=account_pk)
    if request.method != "POST":
        return _render_page(request, account)
    action = request.POST.get("action")
    if action == ACTION_UPLOAD:
        return _handle_upload(request, account)
    if action == ACTION_PREVIEW:
        return _handle_preview(request, account)
    if action == ACTION_CONFIRM:
        return _handle_confirm(request, account)
    messages.error(request, "Choose Save statement PDF or Preview this period.")
    return _render_page(request, account)


def _render_page(request, account, *, upload_form=None, reconcile_form=None,
                 extra=None):
    """Render the account page. Reads only; every value shown is stored fact
    or a read-only derivation of stored facts (the effective status column)."""
    evidence_rows, evidence_truncated = _evidence_rows(account)
    root_state = ledger_cutover.current_checkpoint_state(account)
    period_rows, periods_truncated = _period_rows(account, root_state)
    initial = _initial_from_query(request)
    return_url = safe_return_url(request)
    linked = return_url and request.method == "GET"
    context = {
        "account": account,
        "balance_noun": _balance_noun(account),
        "checkpoint": _checkpoint_facts(root_state),
        "evidence_rows": evidence_rows,
        "evidence_truncated": evidence_truncated,
        "period_rows": period_rows,
        "periods_truncated": periods_truncated,
        "upload_form": upload_form or StatementEvidenceUploadForm(
            initial={"request_id": uuid.uuid4()}),
        "reconcile_form": reconcile_form or StatementReconcileForm(
            account=account, initial=initial),
        "action_preview": ACTION_PREVIEW,
        "action_upload": ACTION_UPLOAD,
        "return_url": return_url,
        "linked_period_start": (
            initial["period_start"].isoformat()
            if linked and "period_start" in initial else ""),
        "linked_period_end": (
            initial["period_end"].isoformat()
            if linked and "period_end" in initial else ""),
    }
    if extra:
        context.update(extra)
    return render(request, "core/statement_reconciliation.html", context)


def _evidence_rows(account):
    """This account's stored evidence metadata, newest first, bounded."""
    rows = list(
        StatementReconciliationEvidence.objects
        .filter(account_id=account.pk)
        .order_by("-created_at", "id")[:EVIDENCE_ROWS_SHOWN + 1])
    shown = [{
        "evidence_id": str(entry.evidence_id),
        "filename": entry.original_filename,
        "byte_length": entry.byte_length,
        "file_sha256": entry.file_sha256,
        "actor": entry.actor,
        "created_at": entry.created_at,
    } for entry in rows[:EVIDENCE_ROWS_SHOWN]]
    return shown, len(rows) > EVIDENCE_ROWS_SHOWN


def _period_rows(account, root_state):
    """This account's reviewed periods, each with its stable id, links and a
    read-only effective status.

    The stored status, reviews and locks are shown exactly as recorded. The
    effective status beside each row is derived fresh on this visit from the
    account's current verified checkpoint (``root_state``, read once per page
    and shared with the anchor row) and the accepted review lineage, through
    the read-only ``statement_reconciliation_status`` derivation: a stored
    Reconciled period whose root changed or whose reviewed chain no longer
    re-resolves is shown as stale with its reason, while Needs Recheck and
    locked periods keep their stored actionable status. Nothing here writes,
    unlocks or rechecks anything.
    """
    periods = list(
        StatementReconciliation.objects
        .filter(account_id=account.pk)
        .prefetch_related("reconciliation_reviews")
        .order_by("period_start", "id")[:PERIODS_SHOWN + 1])
    rows = []
    for period in periods[:PERIODS_SHOWN]:
        reviews = sorted(period.reconciliation_reviews.all(),
                         key=lambda review: review.revision)
        latest = reviews[-1] if reviews else None
        effective = effective_status_for_period(
            period, root_state=root_state, latest_review=latest)
        rows.append({
            "reconciliation_id": period.pk,
            "period_start": period.period_start,
            "period_end": period.period_end,
            "status": period.status,
            "status_label": STATUS_LABELS.get(period.status, period.status),
            "review_count": len(reviews),
            "latest_revision": latest.revision if latest else None,
            "latest_reviewer": latest.reviewer if latest else "",
            "latest_reviewed_at": latest.reviewed_at if latest else None,
            "locked": period.status == RECONCILIATION_LOCKED,
            "effective_status": effective["effective_status"],
            "effective_label": effective["effective_label"],
            "stale_reason": effective["stale_reason"],
            "lineage_kind": effective["lineage_kind"],
        })
    return rows, len(periods) > PERIODS_SHOWN


def _checkpoint_facts(state):
    """The verified anchor the owner reads before typing any balance."""
    if state is None:
        return None
    if (not state["is_checkpoint"] or state["closing_date"] is None
            or state["closing_balance_cents"] is None):
        return {"verified": False, "revision": state["revision"]}
    closing_date = state["closing_date"]
    return {
        "verified": True,
        "revision": state["revision"],
        "closing_date": closing_date,
        "closing_balance": _dollars(state["closing_balance_cents"]),
        "next_start": closing_date + timedelta(days=1),
        "reviewer": state.get("reviewer") or "",
        "source_ref": state.get("source_ref") or "",
    }


def _initial_from_query(request):
    """Prefill from one stable period link. A malformed value is ignored, never
    guessed at: the owner still types what the statement says."""
    initial = {}
    for key in ("period_start", "period_end"):
        raw = (request.GET.get(key) or "").strip()
        if raw:
            try:
                initial[key] = date.fromisoformat(raw)
            except ValueError:
                pass
    raw = (request.GET.get("recheck_of") or "").strip()
    if raw.isdigit() and int(raw) > 0:
        initial["recheck_of"] = int(raw)
    return initial


def _handle_upload(request, account):
    """Preserve one statement PDF for this account. Nothing is reconciled.

    The account comes from the address, never from the submission. The hidden
    request id is kept on a refusal so the same capture can be retried and
    replay the recorded evidence instead of storing the file twice.
    """
    form = StatementEvidenceUploadForm(request.POST, request.FILES)
    if not form.is_valid():
        return _render_page(request, account, upload_form=form)
    upload = form.cleaned_data["file"]
    try:
        evidence = capture_statement_evidence(
            account.pk, upload.read(), upload.name, request.user.get_username(),
            request_id=form.cleaned_data["request_id"])
    except StatementEvidenceError as exc:
        messages.error(request, f"{exc} Nothing was saved, and no prior evidence "
                                "was changed.")
        return _render_page(request, account, upload_form=form)
    messages.success(
        request,
        f"Saved '{evidence.original_filename}' ({evidence.byte_length} bytes) "
        f"as protected evidence {evidence.evidence_id} for {account.name}. "
        "Nothing was reconciled, registered or posted.")
    return redirect("account_reconcile", account_pk=account.pk)


def _handle_preview(request, account):
    """Run the accepted read-only preview and show exactly what it read.

    The statement evidence identity and the reviewed coverage both come from the
    selected protected PDF: ticking the coverage box declares that this one
    statement file covers every date between the typed bounds, so the range is
    the typed period itself with a named source. Without the tick no range is
    supplied, and the preview reports the coverage gap it actually sees.
    """
    form = StatementReconcileForm(request.POST, account=account)
    if not form.is_valid():
        return _render_page(request, account, reconcile_form=form)
    cleaned = form.cleaned_data
    evidence = cleaned.get("evidence")
    statement_evidence = (evidence_identity(evidence)
                          if evidence is not None else None)
    coverage_ranges = []
    if cleaned.get("full_statement_coverage") and evidence is not None:
        coverage_ranges = [{
            "start": cleaned["period_start"],
            "end": cleaned["period_end"],
            "evidence": evidence_identity(evidence),
        }]
    try:
        preview = preview_statement_reconciliation(
            account.pk,
            period_start=cleaned["period_start"],
            period_end=cleaned["period_end"],
            statement_balance_cents=cleaned["statement_balance_cents"],
            statement_evidence=statement_evidence,
            coverage_ranges=coverage_ranges,
            recheck_of=cleaned.get("recheck_of"),
            historical_opening_cents=cleaned.get("historical_opening_cents"),
        )
    except StatementReconciliationPreviewError as exc:
        # A refusal is a read outcome: nothing was written and the typed facts
        # stay on the page so the owner can correct them.
        form.add_error(None, str(exc))
        return _render_page(request, account, reconcile_form=form)
    token = _issue_token(
        preview, account=account, actor=request.user.get_username(),
        historical_opening_cents=cleaned.get("historical_opening_cents"),
        recheck_of=cleaned.get("recheck_of"))
    return _render_page(
        request, account, reconcile_form=form,
        extra=_preview_context(preview, token))


def _issue_token(preview, *, account, actor, historical_opening_cents,
                 recheck_of):
    """Sign the exact reviewed facts a later confirmation will be bound to.

    The token names the actor, the account, one fresh request UUID, the digest of
    the preview the owner is reading, and the typed facts behind it: the bounds,
    the signed statement balance, the protected evidence identity, the reviewed
    coverage ranges with their evidence labels, the historical opening cents and
    the recheck target. It authorizes exactly the confirmation below, and it
    carries no storage key, no file path and no ledger fact.
    """
    reviewed_coverage = []
    for entry in preview.as_dict()["coverage_ranges"]:
        identity = entry.get("evidence") or {}
        reviewed_coverage.append({
            "start": entry["start"],
            "end": entry["end"],
            "kind": identity.get("kind"),
            "ref": identity.get("ref"),
            "label": identity.get("label"),
        })
    payload = {
        "v": 1,
        "action": ACTION_CONFIRM,
        "account_id": account.pk,
        "actor": actor,
        "request_uuid": str(uuid.uuid4()),
        "period_start": preview.period_start.isoformat(),
        "period_end": preview.period_end.isoformat(),
        "statement_balance_cents": preview.statement_balance_cents,
        "evidence_ref": (preview.statement_evidence or {}).get("ref"),
        "coverage_ranges": reviewed_coverage,
        "historical_opening_cents": historical_opening_cents,
        "recheck_of": recheck_of,
        "preview_digest": preview.snapshot_digest,
    }
    return signing.dumps(payload, salt=PREVIEW_SIGNER_SALT)


def _handle_confirm(request, account):
    """Confirm one reviewed period, bound to the signed preview token.

    Only the facts the preview signed are replayed, with the owner's typed
    reason, through the accepted ``confirm_statement_reconciliation``; the
    signed dates, cents, evidence ref, coverage identities, request UUID and
    preview digest come from the token, never from the submission. A token
    that fails signing, has expired, is not a dict, names another account or
    another actor, or arrives without a reason is refused with a message:
    nothing is reconciled and no review row is written. The POST itself is
    CSRF-gated by Django.
    """
    actor = request.user.get_username()
    reason = (request.POST.get("reason") or "").strip()
    try:
        payload = signing.loads(
            request.POST.get("token") or "",
            salt=PREVIEW_SIGNER_SALT, max_age=PREVIEW_MAX_AGE_SECONDS)
    except signing.BadSignature:
        payload = None
    if (not isinstance(payload, dict) or payload.get("v") != 1
            or payload.get("action") != ACTION_CONFIRM
            or payload.get("account_id") != account.pk
            or payload.get("actor") != actor):
        messages.error(
            request, "That confirmation is invalid or has expired: it is not "
                     "this account's own preview signed for you within "
                     f"{max(1, PREVIEW_MAX_AGE_SECONDS // 60)} minutes. "
                     "Nothing was reconciled. Preview the period again.")
        return redirect("account_reconcile", account_pk=account.pk)
    if not reason:
        messages.error(
            request, "Confirmation needs a reason in your own words: every "
                     "reviewed period records why you reviewed it. Nothing "
                     "was reconciled.")
        return redirect("account_reconcile", account_pk=account.pk)
    try:
        period_start = date.fromisoformat(payload["period_start"])
        period_end = date.fromisoformat(payload["period_end"])
        coverage_ranges = [{
            "start": date.fromisoformat(entry["start"]),
            "end": date.fromisoformat(entry["end"]),
            "evidence": {
                "kind": entry["kind"],
                "ref": entry["ref"],
                "label": entry["label"],
            },
        } for entry in payload["coverage_ranges"]]
        review = confirm_statement_reconciliation(
            account.pk,
            period_start=period_start,
            period_end=period_end,
            statement_balance_cents=int(payload["statement_balance_cents"]),
            evidence_ref=payload["evidence_ref"],
            coverage_ranges=coverage_ranges,
            reviewer=actor,
            reason=reason,
            expected_digest=payload["preview_digest"],
            historical_opening_cents=payload["historical_opening_cents"],
            recheck_of=payload["recheck_of"],
            request_id=uuid.UUID(payload["request_uuid"]))
    except (StatementReconciliationConfirmationError, KeyError, TypeError,
            ValueError) as exc:
        # A refusal or a malformed token is a no-write outcome: the signed
        # preview facts are never patched up to pass the service.
        messages.error(
            request, f"Confirmation refused: {exc} Nothing was reconciled. "
                     "Preview the period again and confirm from the new "
                     "preview.")
        return redirect("account_reconcile", account_pk=account.pk)
    messages.success(
        request,
        f"Reviewed {period_start} to {period_end} for {account.name}: review "
        f"revision {review.revision} recorded by {actor}. The exact previewed "
        "facts were confirmed once; nothing else on this page changed.")
    return redirect("account_reconcile", account_pk=account.pk)


def _opening_checkpoint_display(checkpoint):
    """A display copy of one opening-checkpoint identity for the recheck panel.

    The preview's own checkpoint dicts feed the signed preview digest, so the
    dollar string is added to a copy and the original is never touched: the
    recheck facts the confirmation re-hashes stay exactly as the preview signed
    them."""
    row = dict(checkpoint)
    cents = row.get("closing_balance_cents")
    row["closing_display"] = (
        _dollars(cents) if isinstance(cents, int) and not isinstance(cents, bool)
        else None)
    return row


def _predecessor_review_display(prior_review):
    """A display copy of one predecessor-review identity for the recheck panel,
    with the same copy-before-formatting guard as ``_opening_checkpoint_display``."""
    row = dict(prior_review)
    cents = row.get("closing_balance_cents")
    row["closing_display"] = (
        _dollars(cents) if isinstance(cents, int) and not isinstance(cents, bool)
        else None)
    return row


def _preview_context(preview, token):
    """The preview as the owner reads it: the arithmetic, the coverage and the
    open row decisions as three separate facts, each with its stored lineage."""
    data = preview.as_dict()
    movements = data["movements"][:MOVEMENT_ROWS_SHOWN]
    for row in movements:
        row["amount_display"] = _signed(row["amount_cents"])
        row["source_lineage"] = "; ".join(
            f"row {row_id} of import {import_id} ({kind})"
            for row_id, import_id, kind in row["source_rows"]) or "no source row"
        row["resolution_display"] = (
            f"{row['resolution_kind']} via {row['resolution_event_key']} "
            f"revision {row['resolution_revision']}"
            if row["resolution_status"] == RESOLUTION_RESOLVED else "Needs Review")
    for row in data["unsupported_movements"]:
        row["amount_display"] = _signed(row["amount_cents"])
        row["why_not_counted"] = (
            f"This movement is recorded in {row['currency']}, not in "
            f"{data['currency']}: it is shown in full and never counted into the "
            "arithmetic.")
    for row in data["unregistered_rows"]:
        row["amount_display"] = (
            "" if row["amount_cents"] is None else _signed(row["amount_cents"]))
    for entry in data["coverage_ranges"]:
        entry["evidence_label"] = (entry.get("evidence") or {}).get("label") or ""
    # The four nested fact dicts are the preview's own objects: they are copied
    # before display text is added, so rendering never alters the read model.
    checkpoint = data.get("checkpoint")
    if checkpoint is not None:
        checkpoint = dict(checkpoint)
        checkpoint["closing_display"] = _dollars(checkpoint["closing_balance_cents"])
        data["checkpoint"] = checkpoint
    historical = data.get("historical")
    if historical is not None:
        historical = dict(historical)
        historical["opening_display"] = _dollars(
            historical["opening_balance_cents"])
        data["historical"] = historical
    prior_review = data.get("prior_review")
    if prior_review is not None:
        prior_review = dict(prior_review)
        prior_review["closing_display"] = _dollars(
            prior_review["closing_balance_cents"])
        data["prior_review"] = prior_review
    recheck = data.get("recheck")
    if recheck is not None:
        recheck = dict(recheck)
        recheck["impact_count"] = len(recheck["period_impacts"])
        # A replaced-root recheck names both the opening the stored review was
        # taken against and the one standing now; a replaced-lineage recheck names
        # both the predecessor review the stored review recorded and the one this
        # preview now resolves. Each nested identity is copied for display so the
        # signed preview snapshot/digest stays exactly as the preview service
        # hashed it, and the current bridge identity is shown when the recheck
        # reconfirms through one.
        if isinstance(recheck.get("recorded_checkpoint"), dict):
            recheck["recorded_checkpoint"] = _opening_checkpoint_display(
                recheck["recorded_checkpoint"])
        if isinstance(recheck.get("current_checkpoint"), dict):
            recheck["current_checkpoint"] = _opening_checkpoint_display(
                recheck["current_checkpoint"])
        if isinstance(recheck.get("prior_review"), dict):
            recheck["prior_review"] = _predecessor_review_display(
                recheck["prior_review"])
        if isinstance(recheck.get("current_prior_review"), dict):
            recheck["current_prior_review"] = _predecessor_review_display(
                recheck["current_prior_review"])
        data["recheck"] = recheck

    equation = {
        "opening": (None if preview.opening_balance_cents is None
                    else _dollars(preview.opening_balance_cents)),
        "movements": _signed(preview.movement_total_cents),
        "computed": (None if preview.computed_closing_balance_cents is None
                     else _dollars(preview.computed_closing_balance_cents)),
        "statement": _dollars(preview.statement_balance_cents),
        "variance": (None if preview.variance_cents is None
                     else _signed(preview.variance_cents)),
    }
    return {
        "preview": data,
        "equation": equation,
        "movements": movements,
        "movements_truncated": len(data["movements"]) > MOVEMENT_ROWS_SHOWN,
        "unsupported_movements": data["unsupported_movements"],
        "unregistered_rows": data["unregistered_rows"],
        "coverage_ranges": data["coverage_ranges"],
        "token": token,
        "token_expires_minutes": max(1, PREVIEW_MAX_AGE_SECONDS // 60),
    }


# --- the protected original, authenticated attachment only ---------------------


@login_required
def statement_evidence_original(request, account_pk, evidence_id):
    """The exact preserved statement file for this account's evidence id.

    The evidence is found through the account in the address, so one account can
    never read another account's statement, and the bytes come from protected
    document storage through the accepted reader: never a MEDIA_ROOT, public or
    guessable path. Nothing is written or reconciled here.
    """
    evidence = get_object_or_404(
        StatementReconciliationEvidence,
        account_id=account_pk, evidence_id=evidence_id)
    try:
        handle = open_original(evidence)
    except StatementEvidenceError as exc:
        messages.error(request, str(exc))
        return redirect("account_reconcile", account_pk=account_pk)
    return FileResponse(handle, as_attachment=True,
                       filename=evidence.original_filename,
                       content_type="application/pdf")


# --- the account review history (read-only, every accepted revision) -----------


def _recorded_cents(value):
    """The stored integer cents of a saved review, or ``None`` when that snapshot
    records none. Guards a display against a snapshot shape it never wrote."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _safe_dollars(cents):
    cents = _recorded_cents(cents)
    return None if cents is None else _dollars(cents)


@login_required
@require_GET
def reconciliation_history(request, account_pk, reconciliation_id):
    """Every accepted revision of one account's reconciliation checkpoint.

    GET-only and read-only. It lists each immutable ``StatementReconciliationReview``
    of the named checkpoint exactly as it was saved — reviewer and review time, the
    confirmation reason that review stored for itself, revision, the recorded statement
    bounds and arithmetic, the coverage and evidence
    identities, the upstream checkpoint and prior-review facts, and any correction-
    impact facts the recheck bound in — beside the protected statement file that
    review read. A review accepted before the reason was stored with the review shows
    plainly that its reason was not recorded: the page never substitutes the
    checkpoint's current note, a retained prior-review note or a hash for missing
    words. The account is read through the checkpoint, so a checkpoint of
    another account, or one that does not exist, is a 404; an anonymous visit
    redirects to login; a POST is refused before it can reach any write. Nothing here
    re-runs the preview, re-reads the current register or ledger, or amends, rechecks
    or unlocks anything: the values shown are the facts each review stored when it was
    accepted, and the derived closing and variance come only from those stored
    numbers. A protected statement file is reached only through the account-scoped
    evidence download; its private storage key is never shown.
    """
    reconciliation = get_object_or_404(
        StatementReconciliation.objects.select_related("account"),
        pk=reconciliation_id, account_id=account_pk)
    reviews = list(reconciliation.reconciliation_reviews.order_by("revision"))
    return render(request, "core/statement_reconciliation_history.html", {
        "account": reconciliation.account,
        "balance_noun": _balance_noun(reconciliation.account),
        "reconciliation": reconciliation,
        "checkpoint_status_label": STATUS_LABELS.get(
            reconciliation.status, reconciliation.status),
        "checkpoint_locked": reconciliation.status == RECONCILIATION_LOCKED,
        "revision_rows": [_review_history_row(review) for review in reviews],
    })


def _review_history_row(review):
    """One accepted revision, rendered only from the facts that review saved.

    Every value is read out of ``review.snapshot`` and ``review.evidence_lineage``
    and the review's own stored fields. The confirmation words shown are the ones
    this review stored for itself: a review accepted before ``review_reason``
    existed reports that its reason was not recorded, and the checkpoint's current
    note is never used in its place. The page never re-previews the period, never
    re-reads the current register or ledger, and never recomputes a stored review
    against today's state: the opening balance, each movement amount and the typed
    statement balance are the numbers this review recorded when it was accepted, and
    the computed closing and variance below are derived only from those stored
    numbers, never from live data. The protected statement file is named only by its
    stable evidence id and safe display filename, linked to the account-scoped
    download; the private storage key is never read or shown.
    """
    snapshot = review.snapshot if isinstance(review.snapshot, dict) else {}
    # The confirmation words are this review's own stored text. NULL is reported
    # as not recorded; the checkpoint's mutable note is never read in its place.
    saved_reason = (review.review_reason
                    if isinstance(review.review_reason, str) else None)
    period = snapshot.get("period") if isinstance(snapshot.get("period"), dict) else {}
    statement = (snapshot.get("statement")
                 if isinstance(snapshot.get("statement"), dict) else {})
    checkpoint = (snapshot.get("checkpoint")
                  if isinstance(snapshot.get("checkpoint"), dict) else None)
    prior_review = (snapshot.get("prior_review")
                    if isinstance(snapshot.get("prior_review"), dict) else None)
    recheck = (snapshot.get("recheck")
               if isinstance(snapshot.get("recheck"), dict) else None)
    historical = (snapshot.get("historical")
                  if isinstance(snapshot.get("historical"), dict) else None)
    statement_cents = _recorded_cents(statement.get("balance_cents"))

    # Where this review opened from, as the review itself recorded it.
    opening_cents = None
    opening_source = ""
    if historical is not None:
        opening_cents = _recorded_cents(historical.get("opening_balance_cents"))
        if opening_cents is not None:
            opening_source = (
                "reconstructed opening restated from checkpoint revision "
                f"{historical.get('root_revision')} closing "
                f"{historical.get('root_closing_date')}")
    if opening_cents is None and prior_review is not None:
        opening_cents = _recorded_cents(prior_review.get("closing_balance_cents"))
        if opening_cents is not None:
            opening_source = (
                f"reviewed period {prior_review.get('reconciliation_id')} (review "
                f"{prior_review.get('review_id')} revision "
                f"{prior_review.get('review_revision')}) closing "
                f"{prior_review.get('period_end')}")
    if opening_cents is None and checkpoint is not None:
        opening_cents = _recorded_cents(checkpoint.get("closing_balance_cents"))
        if opening_cents is not None:
            opening_source = (
                f"checkpoint revision {checkpoint.get('revision')} closing "
                f"{checkpoint.get('closing_date')}")

    movement_rows = []
    movement_total = 0
    saved_movements = snapshot.get("movements")
    movements_recorded = isinstance(saved_movements, list)
    for movement in saved_movements if movements_recorded else []:
        if not isinstance(movement, dict):
            movements_recorded = False
            continue
        amount = _recorded_cents(movement.get("amount_cents"))
        counted = movement.get("counted")
        if amount is None or not isinstance(counted, bool):
            movements_recorded = False
        elif counted:
            movement_total += amount
        source_rows = movement.get("source_rows") or []
        lineage = "; ".join(
            f"row {row[0]} of import {row[1]} ({row[2]})"
            for row in source_rows
            if isinstance(row, (list, tuple)) and len(row) >= 3) or "no source row"
        movement_rows.append({
            "statement_date": movement.get("statement_date"),
            "amount_display": None if amount is None else _signed(amount),
            "description": movement.get("description") or "",
            "resolution_status": movement.get("resolution_status") or "",
            "counted": movement.get("counted"),
            "movement_id": movement.get("movement_id"),
            "source_lineage": lineage,
        })

    computed_cents = (opening_cents + movement_total
                      if opening_cents is not None and movements_recorded else None)
    variance_cents = (computed_cents - statement_cents
                      if computed_cents is not None and statement_cents is not None
                      else None)

    coverage_rows = []
    for rng in snapshot.get("coverage_ranges") or []:
        if not isinstance(rng, dict):
            continue
        identity = rng.get("evidence") if isinstance(rng.get("evidence"), dict) else {}
        coverage_rows.append({
            "index": rng.get("index"),
            "start": rng.get("start"),
            "end": rng.get("end"),
            "kind": identity.get("kind"),
            "ref": identity.get("ref"),
            "label": identity.get("label") or "",
            "counts_as_coverage": rng.get("counts_as_coverage"),
            "reason": rng.get("reason") or "",
        })

    lineage_rows = []
    lineage_source = (review.evidence_lineage
                      if isinstance(review.evidence_lineage, list) else [])
    for entry in lineage_source:
        if not isinstance(entry, dict):
            continue
        span = entry.get("range") if isinstance(entry.get("range"), dict) else {}
        lineage_rows.append({
            "range_start": span.get("start"),
            "range_end": span.get("end"),
            "kind": entry.get("kind") or "",
            "identity": (entry.get("evidence_id")
                         or entry.get("statement_import_request_id") or ""),
            "filename": entry.get("original_filename") or "",
            "file_sha256": entry.get("file_sha256") or "",
            "byte_length": entry.get("byte_length"),
            "row_count": entry.get("row_count"),
        })

    reviewed_period_rows = [dict(row) for row in (snapshot.get("reviewed_periods") or [])
                            if isinstance(row, dict)]

    unsupported_rows = []
    for movement in snapshot.get("unsupported_movements") or []:
        if not isinstance(movement, dict):
            continue
        amount = _recorded_cents(movement.get("amount_cents"))
        unsupported_rows.append({
            "statement_date": movement.get("statement_date"),
            "amount_display": None if amount is None else _signed(amount),
            "currency": movement.get("currency") or "",
            "description": movement.get("description") or "",
        })

    unregistered_rows = []
    for row in snapshot.get("unregistered_rows") or []:
        if not isinstance(row, dict):
            continue
        amount = _recorded_cents(row.get("amount_cents"))
        unregistered_rows.append({
            "statement_date": row.get("statement_date"),
            "amount_display": None if amount is None else _signed(amount),
            "description": row.get("description") or "",
        })

    checkpoint_row = None
    if checkpoint is not None:
        checkpoint_row = {
            "revision": checkpoint.get("revision"),
            "closing_date": checkpoint.get("closing_date"),
            "closing_display": _safe_dollars(checkpoint.get("closing_balance_cents")),
            "reviewer": checkpoint.get("reviewer") or "",
            "source_ref": checkpoint.get("source_ref") or "",
        }

    prior_row = None
    if prior_review is not None:
        prior_row = {
            "reconciliation_id": prior_review.get("reconciliation_id"),
            "review_id": prior_review.get("review_id"),
            "review_revision": prior_review.get("review_revision"),
            "period_start": prior_review.get("period_start"),
            "period_end": prior_review.get("period_end"),
            "closing_display": _safe_dollars(prior_review.get("closing_balance_cents")),
        }

    recheck_row = None
    if recheck is not None:
        impacts = [dict(impact) for impact in (recheck.get("period_impacts") or [])
                   if isinstance(impact, dict)]
        recheck_row = {
            "reconciliation_id": recheck.get("reconciliation_id"),
            "period_start": recheck.get("period_start"),
            "period_end": recheck.get("period_end"),
            "prior_status": recheck.get("prior_status"),
            "prior_status_label": STATUS_LABELS.get(
                recheck.get("prior_status"), recheck.get("prior_status")),
            "prior_review_revision": recheck.get("prior_review_revision"),
            "period_impacts": impacts,
            "impact_count": len(impacts),
            "replaced_lineage": isinstance(recheck.get("prior_review"), dict),
            "replaced_root": isinstance(recheck.get("recorded_checkpoint"), dict),
            "remainder": isinstance(recheck.get("superseded_head"), dict),
            "superseded_head": (dict(recheck["superseded_head"])
                                if isinstance(recheck.get("superseded_head"), dict)
                                else None),
        }

    historical_row = None
    if historical is not None:
        historical_row = {
            "opening_display": _safe_dollars(historical.get("opening_balance_cents")),
            "root_closing_date": historical.get("root_closing_date"),
            "root_revision": historical.get("root_revision"),
        }

    evidence = review.evidence
    return {
        "review_id": str(review.review_id),
        "request_id": str(review.request_id),
        "revision": review.revision,
        "reviewer": review.reviewer,
        "reviewed_at": review.reviewed_at,
        "review_reason": saved_reason,
        "review_reason_recorded": bool(saved_reason and saved_reason.strip()),
        "created_at": review.created_at,
        "preview_digest": review.preview_digest,
        "period_start": period.get("start"),
        "period_end": period.get("end"),
        "statement_display": _safe_dollars(statement.get("balance_cents")),
        "opening_display": _safe_dollars(opening_cents),
        "opening_source": opening_source,
        "movement_total_display": (
            _signed(movement_total) if movements_recorded else None),
        "computed_display": _safe_dollars(computed_cents),
        "variance_display": (None if variance_cents is None else _signed(variance_cents)),
        "movements": movement_rows,
        "movements_recorded": movements_recorded,
        "movement_count": len(movement_rows),
        "coverage_ranges": coverage_rows,
        "evidence_lineage": lineage_rows,
        "reviewed_periods": reviewed_period_rows,
        "unsupported_movements": unsupported_rows,
        "unregistered_rows": unregistered_rows,
        "checkpoint": checkpoint_row,
        "prior_review": prior_row,
        "recheck": recheck_row,
        "historical": historical_row,
        "evidence_id": str(evidence.evidence_id),
        "evidence_filename": evidence.original_filename,
        "evidence_sha256": evidence.file_sha256,
        "evidence_bytes": evidence.byte_length,
    }


# --- the account coverage page (GET-only, reads only) --------------------------

#: How many read-model rows of each kind one page visit renders. A bounded
#: render never hides a fact outright: the day summary and the read model's
#: own counts always report the true totals beside the shown rows.
COVERAGE_ROWS_SHOWN = 100

COVERAGE_CLASS_LABELS = {
    COVERAGE_FORWARD: "verified forward",
    COVERAGE_RECONSTRUCTED: "reconstructed history",
    COVERAGE_CHECKPOINT: "checkpoint anchor",
}

GAP_KIND_LABELS = {
    GAP_STALE_REVIEW: "reviewed but stale",
    GAP_UNKNOWN_LINEAGE: "unknown saved lineage",
    GAP_BEFORE_CHECKPOINT: "on or before the verified checkpoint's closing date",
    GAP_AFTER_CHECKPOINT: "just after the checkpoint, before the first coverage",
    GAP_BEFORE_FIRST_COVERAGE: "before the first reviewed coverage",
    GAP_BETWEEN_COVERAGE: "between reviewed coverage ranges",
    GAP_AFTER_COVERAGE: "after the last reviewed coverage",
    GAP_NO_COVERAGE: "no reviewed coverage anywhere in the range",
}

LINEAGE_KIND_LABELS = {
    "forward": "forward from the verified checkpoint",
    "bridged": "bridged back to the verified checkpoint",
    "historical": "historical reconstruction",
    "stored": "stored lineage that no longer re-resolves",
}


class StatementCoverageRangeForm(forms.Form):
    """The inclusive date range the owner asked coverage about.

    Both dates are required and nothing is prefilled from a checkpoint, a
    period or a report: the owner types the span they want judged. A missing
    or malformed date is an ordinary field error; a reversed pair is refused
    with a plain message. The view never fills in, widens or guesses a range
    on the owner's behalf.
    """

    range_start = forms.DateField(
        label="Coverage from (inclusive)",
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        help_text="The first date to judge. Type it yourself: no range is "
                  "prefilled from a checkpoint or an earlier review.")
    range_end = forms.DateField(
        label="Coverage through (inclusive)",
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        help_text="The last date to judge, inclusive. The end cannot fall "
                  "before the start.")

    def clean(self):
        cleaned = super().clean()
        start = cleaned.get("range_start")
        end = cleaned.get("range_end")
        if start is not None and end is not None and end < start:
            self.add_error(
                "range_end", "The coverage range cannot end before it starts: "
                             "the range is inclusive and ordered.")
        return cleaned


@login_required
@require_GET
def account_coverage(request, account_pk):
    """One account's statement date coverage over a typed inclusive range.

    GET-only and read-only. Without typed dates the page shows the empty form
    and judges nothing — it never invents a range. With a valid pair it calls
    the accepted ``core.statement_coverage.account_statement_coverage`` for
    the account named in the address and renders exactly what that read model
    reports: the requested dates, the verified checkpoint anchor (an anchor,
    never coverage of dates), verified ranges by class, every gap bounded by
    the requested range with its kind and reason, stale and unknown day
    summaries, saved lineage entry by entry, overlap warnings, and the read
    model's own claims with earliest/latest dates shown only as bounds. A
    missing, malformed or reversed pair returns the form with errors and no
    coverage. A coverage read refusal is reported as a refusal, never patched
    into a range. The account is read through the address, so another
    account's facts — or a missing account — are a 404; an anonymous visit
    redirects to login; a POST is refused before anything is read. Nothing
    here confirms, rechecks, unlocks, imports, posts or amends anything, and
    no stored source file is re-read, re-opened or re-hashed by this view.
    """
    account = get_object_or_404(FinancialAccount, pk=account_pk)
    asked = any(key in request.GET for key in ("range_start", "range_end"))
    form = StatementCoverageRangeForm(request.GET if asked else None)
    return_url = safe_return_url(request)
    linked_dates = bool(
        asked and (request.GET.get("range_start") or "").strip()
        and (request.GET.get("range_end") or "").strip())
    context = {"account": account, "balance_noun": _balance_noun(account),
               "form": form, "return_url": return_url,
               "linked_dates": linked_dates}
    if not asked:
        return render(request, "core/statement_coverage.html", context)
    if not form.is_valid():
        # A refusal to name a usable range is a form outcome: no coverage is
        # computed and no range is invented to answer with.
        return render(request, "core/statement_coverage.html", context)
    try:
        coverage = account_statement_coverage(
            account.pk,
            range_start=form.cleaned_data["range_start"],
            range_end=form.cleaned_data["range_end"])
    except StatementCoverageError as exc:
        # The read model's own refusal is reported as it stands: the page
        # never repairs the request or guesses what was meant.
        form.add_error(None, f"Coverage could not be read: {exc} No range was "
                             "invented and nothing was changed.")
        return render(request, "core/statement_coverage.html", context)
    context.update(_coverage_context(coverage))
    return render(request, "core/statement_coverage.html", context)


def _coverage_context(coverage):
    """The read model's dict as display rows, with labels attached to copies.

    Every value shown is the read model's own fact; only label text is added,
    and every nested dict is copied first so rendering never alters the read
    model. Long lists are bounded, but each bounded table is shown beside the
    read model's own totals so a shown subset never reads as the whole truth.
    """
    checkpoint = coverage["verified_checkpoint"]
    if checkpoint is not None:
        checkpoint = dict(checkpoint)
        checkpoint["closing_display"] = _dollars(
            checkpoint["closing_balance_cents"])

    verified_ranges = []
    for row in coverage["verified_ranges"]:
        row = dict(row)
        row["class_labels"] = [COVERAGE_CLASS_LABELS.get(value, value)
                               for value in row["coverage_classes"]]
        verified_ranges.append(row)

    gaps = []
    for gap in coverage["gaps"]:
        gap = dict(gap)
        gap["kind_label"] = GAP_KIND_LABELS.get(gap["kind"], gap["kind"])
        gaps.append(gap)

    period_rows = []
    for row in coverage["reviewed_periods"][:COVERAGE_ROWS_SHOWN]:
        row = dict(row)
        row["coverage_class_label"] = COVERAGE_CLASS_LABELS.get(
            row["coverage_class"], "")
        row["lineage_kind_label"] = LINEAGE_KIND_LABELS.get(
            row["lineage_kind"], row["lineage_kind"])
        period_rows.append(row)

    entry_rows = []
    for entry in coverage["coverage_entries"][:COVERAGE_ROWS_SHOWN]:
        span = entry["range"]
        entry_rows.append({
            "reconciliation_id": entry["reconciliation_id"],
            "review_revision": entry["review_revision"],
            "range_text": (f'{span["start"]} → {span["end"]}'
                           if span is not None else "no usable date range"),
            "verified": entry["verified"],
            "class_label": COVERAGE_CLASS_LABELS.get(
                entry["coverage_class"], ""),
            "reason": entry["reason"],
        })

    return {
        "coverage": coverage,
        "checkpoint": checkpoint,
        "verified_ranges": verified_ranges,
        "verified_ranges_truncated": False,
        "gaps": gaps,
        "gaps_truncated": False,
        "period_rows": period_rows,
        "periods_truncated": (
            len(coverage["reviewed_periods"]) > COVERAGE_ROWS_SHOWN),
        "entry_rows": entry_rows,
        "entries_truncated": (
            len(coverage["coverage_entries"]) > COVERAGE_ROWS_SHOWN),
    }
