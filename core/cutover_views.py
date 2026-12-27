"""M4-005 guided opening-checkpoint views (auth-gated, preview then confirm).

Controlling documents: M4_005_TICKET.md (a guided reviewed opening position built
on explicit source evidence; personal anchors create no business asset/liability;
no guessed launch balances), M0_CUTOVER_CONTRACT.md (Registers/checkpoints: the
latest completed statement closing date and balance per tracked account, with
reviewer and source recorded), M0_POSTING_RULES.md (an economic event posts
once), M0_TECHNICAL_PLAN.md (exact integer cents, never binary floating point).

This module adds no posting logic of its own. It is the guided front end for the
two reviewed cutover commands that already exist in ``core.ledger_cutover``:
``record_opening_position`` (the first checkpoint for an account) and ``reanchor``
(replacing a verified checkpoint through an explicit reversal/replacement). There
is no manual journal editor here (OPEN M4-UI-001): the form never accepts an
event key, a revision, raw journal lines or an arbitrary balance, and no
automatic allocation policy is applied (OPEN M4-PAY-001).

Stage boundary:

* GET renders the guided form and the current checkpoints. It writes nothing.
* The preview POST validates the typed facts and shows the exact effect. That
  effect is read from the same read-only domain plan the command enforces
  (``core.ledger_cutover.opening_plan``), so what the page promises is what the
  command is willing to post: the opening reversal and replacement (or the no-post
  decision), every bridge removal or relocation and every superseded carry-end
  correction, each with its date, amounts and evidence link. Together with it the
  page carries a server-signed preview identity bound to the signed-in actor, the
  typed facts, the account's ownership/type/currency and ledger identity, the
  checkpoint that exists now and that plan's fingerprint. It writes nothing.
* Only the confirm POST calls a domain command, and it first re-validates the
  facts, re-reads the current checkpoint and rebuilds the plan. If anything moved
  since the preview, the signed identity no longer matches and the command is
  refused with no partial state. The rebuilt plan fingerprint is also passed into
  the command (``expected_plan_fingerprint``), so the freshness rule is enforced
  at the serialized domain boundary — inside the command's own write transaction —
  and not only here. An identical replay of the previewed checkpoint is
  idempotent: the already-recorded facts are reported instead of posting a second
  time.
* The confirm POST also passes the revision it previewed against into the domain
  command (``expected_revision``), so a checkpoint that moved between this view's
  read and the command's own serialized read inside its write transaction is
  refused by ``core.ledger_cutover.reanchor`` itself, not only by the view.

The actor is always the signed-in owner (``request.user.username``), never a form
field, and it is part of the preview identity. Nothing the browser posts is
authority: the preview identity is signed by the server, and the account, event
key, revision, journal lines and the effect itself are re-derived here and in the
domain command from the account's real state.
"""

from datetime import date
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from . import ledger_cutover as cv
from . import ledger_corrections as corrections
from .cutover_forms import CheckpointReviewForm
from .models import (
    ACCOUNT_TYPE_CREDIT_CARD,
    FinancialAccount,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
)
from .posting import PostingError

# The reviewed statement evidence kind used by the existing cutover fixtures and
# tests (``{"kind": "statement", "ref": "stmt-aug-2026"}``). The checkpoint
# identity itself is preserved by core.ledger_cutover as an
# ``opening_checkpoint`` reference carrying the account id, closing balance,
# closing date and reviewer: M6 reuses that, so nothing here invents a second
# anchor model or a different reference shape.
STATEMENT_REF_KIND = "statement"
CHECKPOINT_REF_KIND = "opening_checkpoint"

# The stable opening event lineage documented by core.ledger_cutover
# (``opening::<account pk>`` posting revisions, newest first). Read here only to
# decide which guided command fits and what the preview promises; the posting
# decision itself stays inside core.ledger_cutover, which re-reads this state
# inside its own transaction and refuses a command that no longer fits.
OPENING_EVENT_PREFIX = "opening::"


def _opening_state(account):
    """Read-only state of one account's current opening checkpoint, or ``None``.

    Delegated to the canonical domain read ``cv.current_checkpoint_state``
    (M4-005 extended review U4): the newest confirmed revision of the stable
    opening event, resolved through the canonical posting fact snapshot plus the
    preserved ``opening_checkpoint`` evidence reference, with the opening entry's
    own lines as the fallback for a checkpoint recorded before such a reference
    existed. A legacy opening therefore shows up here as the current checkpoint it
    is, so this page offers the explicit reanchor for it instead of a second
    first-revision entry. A removal reversal preserves no checkpoint and is
    reported as such. Extended to personal accounts, whose checkpoints belong to
    their own register and are never business coverage. Nothing is posted,
    corrected or reanchored here, and the values returned are never used to write:
    the domain command re-derives its own facts.
    """
    return cv.current_checkpoint_state(account)


def _checkpoint_rows():
    """Every tracked account that currently carries a verified checkpoint."""
    rows = []
    for account in FinancialAccount.objects.order_by("name"):
        state = _opening_state(account)
        if state is not None and state["is_checkpoint"]:
            rows.append({"account": account, "state": state})
    return rows


def _facts(form):
    """The validated statement facts, in the exact shape the domain needs."""
    return {
        "account": form.cleaned_data["account"],
        "closing_date": form.cleaned_data["closing_date"],
        # The form field is named ``closing_balance`` and its clean method returns
        # exact integer cents, which is what the domain commands take.
        "closing_balance_cents": form.cleaned_data["closing_balance"],
        "source_ref": form.cleaned_data["source_ref"],
        "reason": (form.cleaned_data.get("reason") or "").strip(),
    }


def _decide(account, state, facts):
    """(mode, already_recorded, reason_required) from the account's real state.

    The mode is decided by the server from the account's actual checkpoint state,
    never from a client-supplied flag: an account with no verified checkpoint takes
    the first-checkpoint command; a business account that already has one takes
    the explicit reviewed reanchor. A personal account that already has a
    checkpoint has no reanchor command to offer (``core.ledger_cutover.reanchor``
    is refused for personal accounts), so the guided flow reports that instead of
    inventing a replacement path.
    """
    has_checkpoint = state is not None and state["is_checkpoint"]
    already = bool(
        has_checkpoint
        and state["source_ref"] == facts["source_ref"]
        and state["closing_balance_cents"] == facts["closing_balance_cents"]
        and state["closing_date"] == facts["closing_date"]
    )
    if has_checkpoint and account.ownership != OWNERSHIP_BUSINESS:
        return "personal-checkpoint", already, False
    mode = "reanchor" if has_checkpoint else "opening"
    return mode, already, (mode == "reanchor" and not already)


PREVIEW_SIGNER_SALT = "core.cutover_views.opening_checkpoint_preview"


def _plan_for(*, account, facts, actor):
    """``(plan, refusal)`` for a reanchor preview.

    The plan is the read-only domain plan (``cv.opening_plan``) whose exact effect
    this page shows and whose fingerprint the confirmation is bound to. When the
    domain has nothing to plan — no verified business checkpoint, an account with
    no linked ledger balance — it returns its own refusal text instead, and this
    page reports that refusal rather than promising an effect. Planning writes
    nothing: no chart row, no posting, no link.
    """
    try:
        plan = cv.opening_plan(
            account=account,
            new_anchor_date=facts["closing_date"],
            new_closing_balance_cents=facts["closing_balance_cents"],
            reviewer=actor,
            reason=facts["reason"],
            source_ref={"kind": STATEMENT_REF_KIND, "ref": facts["source_ref"]},
        )
    except cv.CutoverError as exc:
        return None, str(exc)
    return plan, None


def _preview_payload(*, mode, account, state, facts, actor, plan):
    """The complete set of facts one exact preview is bound to.

    Everything that determines what a confirmation would post: the typed statement
    facts, the command they resolve to, the signed-in actor, the account's
    ownership, type and currency, the ledger (reference) account it is linked to,
    the current checkpoint's revision, entry, balance, date and evidence, and the
    fingerprint of the read-only domain plan that describes the exact effect. The
    browser supplies none of it: it is re-derived from the account's real state at
    preview and again at confirmation. There is no client-supplied event key,
    revision, entry type or journal line anywhere in this flow.
    """
    ledger_account = LedgerAccount.objects.filter(source_account=account).first()
    return {
        "version": 2,
        "mode": mode,
        "actor": actor,
        "account_id": account.pk,
        "account_ownership": account.ownership,
        "account_type": account.account_type,
        "account_currency": account.currency,
        "ledger_account": (
            None
            if ledger_account is None
            else {
                "id": ledger_account.pk,
                "code": ledger_account.code,
                "role": ledger_account.role,
            }
        ),
        "closing_date": facts["closing_date"].isoformat(),
        "closing_balance_cents": facts["closing_balance_cents"],
        "source_ref": facts["source_ref"],
        "reason": facts["reason"],
        "current_revision": state["revision"] if state is not None else None,
        "current_entry_id": state["entry_id"] if state is not None else None,
        "current_closing_date": (
            state["closing_date"].isoformat()
            if state is not None and state["closing_date"] is not None
            else None
        ),
        "current_balance_cents": state["closing_balance_cents"] if state is not None else None,
        "current_source_ref": state["source_ref"] if state is not None else None,
        "plan_fingerprint": plan["fingerprint"] if plan is not None else None,
    }


def _preview_signature(payload):
    """Server-signed token over one preview payload (``django.core.signing``).

    This replaces the plain digest the earlier preview rendered (review finding
    U1): a client cannot forge or edit the payload it names, and a token produced
    for one actor, account, checkpoint or plan does not validate against any
    other. The confirm path parses it and compares it against the payload it
    re-derives itself, so a preview can never be replayed against a checkpoint,
    bridge or carry that has moved on.
    """
    return signing.dumps(payload, salt=PREVIEW_SIGNER_SALT)


def _submitted_preview(submitted):
    """The payload one submitted token really carries, or ``None`` when it was
    forged, edited, truncated, or produced for different facts."""
    if not submitted:
        return None
    try:
        payload = signing.loads(submitted, salt=PREVIEW_SIGNER_SALT)
    except signing.BadSignature:
        return None
    return payload if isinstance(payload, dict) else None


def _previewed_source_identity(payload):
    """The account-identity part of a signed preview payload (C0).

    Ownership, type, currency and the ledger link (id/code/role) are the source
    facts that decide which command a confirmation resolves to and which ledger
    account it touches. The confirmation hands exactly the identity the signed
    preview carried — never a re-read of the account at confirmation time — to
    the domain command, which re-reads the account row fresh inside its own
    write transaction and refuses if it no longer matches. The payload here is
    already the parsed signature (the confirm view compared it against the
    re-derived payload before calling ``_execute``), so its shape is the
    server's own, not the browser's."""
    return {
        "account_id": payload["account_id"],
        "account_ownership": payload["account_ownership"],
        "account_type": payload["account_type"],
        "account_currency": payload["account_currency"],
        "ledger_account": payload["ledger_account"],
    }


def _canonical_balance(cents):
    """Exact dollars-and-cents text for one integer-cent amount (no float)."""
    return f"{Decimal(cents) / Decimal(100):.2f}"


def _effect_lines(lines):
    """Plan line facts as preview rows, named by the ledger account they touch."""
    rows = []
    for line in lines:
        ledger_account = LedgerAccount.objects.filter(pk=line["account_id"]).first()
        rows.append(
            {
                "label": (
                    f"{ledger_account.code} {ledger_account.label}"
                    if ledger_account is not None
                    else f"ledger account {line['account_id']}"
                ),
                "direction": line["direction"],
                "amount_cents": line["amount_cents"],
            }
        )
    return rows


def _plan_effects(payload):
    """The exact effect of the confirmation, as the preview shows it (review U2).

    Every entry the command will post or remove, in the order the owner needs to
    read it: the reversal of the checkpoint being replaced, what stands in its
    place (a new balance-only entry, or an explicit no-post decision with no
    journal line), then every opening bridge this reanchor removes or relocates,
    then every superseded balance-only carry it moves. Dates, amounts and evidence
    links come from the domain plan the command itself enforces, so a verified
    positive balance becoming a verified zero balance shows the real reversal lines
    it produces — never "no journal entry".
    """
    opening = payload["opening"]
    checkpoint = payload["checkpoint"]
    old_ref = (checkpoint.get("source_ref") or {}).get("ref")
    effects = []
    if opening["reversal_lines"]:
        effects.append(
            {
                "headline": "The checkpoint you are replacing is explicitly reversed:",
                "date": opening["reversal_date"],
                "entry_id": checkpoint["entry_id"],
                "evidence": old_ref,
                "lines": _effect_lines(opening["reversal_lines"]),
                "why": "this removes the balance that checkpoint asserted; the superseded "
                       "entry and its evidence stay in the journal as history",
            }
        )
    if opening["branch"] == "reverse-and-replace":
        effects.append(
            {
                "headline": "One balance-only opening entry stands as the new verified "
                            "checkpoint:",
                "date": opening["replacement_date"],
                "entry_id": None,
                "evidence": payload["source_ref"]["ref"],
                "lines": _effect_lines(opening["replacement_lines"]),
                "why": "the balance you verified on this statement, offset against Opening "
                       "Equity. It is not income.",
            }
        )
    elif opening["branch"] == "reverse-to-no-post":
        effects.append(
            {
                "headline": "The new verified zero balance is then recorded as an explicit "
                            "reviewed decision, with no journal line:",
                "date": payload["anchor_date"],
                "entry_id": None,
                "evidence": payload["source_ref"]["ref"],
                "lines": [],
                "why": "nothing is invented: the date, the zero balance and the evidence are "
                       "preserved, and the checkpoint still counts as coverage from that date",
            }
        )
    elif opening["branch"] == "post-opening":
        effects.append(
            {
                "headline": "The checkpoint this account holds now has no journal line to "
                            "reverse, so the new balance-only opening entry posts at the new "
                            "checkpoint date:",
                "date": opening["replacement_date"],
                "entry_id": None,
                "evidence": payload["source_ref"]["ref"],
                "lines": _effect_lines(opening["replacement_lines"]),
                "why": "the balance you verified on this statement, offset against Opening "
                       "Equity. It is not income.",
            }
        )
    else:  # no-post: zero verified again, nothing to reverse and nothing to invent
        effects.append(
            {
                "headline": "Nothing is posted: this account's checkpoint has no journal line "
                            "and the balance you verified is zero, so the new checkpoint is a "
                            "further reviewed no-post decision:",
                "date": payload["anchor_date"],
                "entry_id": None,
                "evidence": payload["source_ref"]["ref"],
                "lines": [],
                "why": "the date, the zero balance and the evidence are preserved, and the "
                       "checkpoint still counts as coverage from that date",
            }
        )
    for bridge in payload["bridges"]:
        link_ref = (bridge.get("link") or {}).get("ref")
        if bridge["action"] == "remove":
            effects.append(
                {
                    "headline": "The opening bridge that offsets this backfilled event is "
                                "reversed, so the historical event stands on its own:",
                    "date": bridge["economic_date"],
                    "entry_id": bridge["entry_id"],
                    "evidence": link_ref,
                    "lines": _effect_lines(bridge["removal_lines"]),
                    "why": "the event now falls inside the newly covered window, so its "
                           "balance-only offset is no longer needed",
                }
            )
        else:
            effects.append(
                {
                    "headline": "The opening bridge dated after the new checkpoint is reversed "
                                "at the date it stands on:",
                    "date": bridge["economic_date"],
                    "entry_id": bridge["entry_id"],
                    "evidence": link_ref,
                    "lines": _effect_lines(bridge["removal_lines"]),
                    "why": "the balance you verified already includes this earlier movement",
                }
            )
            effects.append(
                {
                    "headline": "and the same balance-only offset is posted again at the new "
                                "checkpoint date, through the same bridge chain:",
                    "date": bridge["replacement_date"],
                    "entry_id": None,
                    "evidence": link_ref,
                    "lines": _effect_lines(bridge["replacement_lines"]),
                    "why": "the verified balance stays exactly as verified, and the historical "
                           "event's income still appears once",
                }
            )
    for carry in payload["carry_ends"]:
        effects.append(
            {
                "headline": "A superseded balance-only carry is ended earlier than it "
                            "currently stands: it is reversed at its own date:",
                "date": carry["reversal_date"],
                "entry_id": carry["entry_id"],
                "evidence": None,
                "lines": _effect_lines(carry["removal_lines"]),
                "why": "left where it is, that carry would still contribute at and after the "
                       "new checkpoint and count the verified balance twice",
            }
        )
        effects.append(
            {
                "headline": "and the same carry lines are re-posted so the carry ends at the "
                            "new checkpoint date instead:",
                "date": carry["replacement_date"],
                "entry_id": None,
                "evidence": None,
                "lines": _effect_lines(carry["replacement_lines"]),
                "why": "the superseded balance stays live right up to the date that replaces it, "
                       "and never past the new checkpoint",
            }
        )
    return effects


def _build_preview(
    *, account, state, facts, mode, already, actor, signature, plan=None, plan_error=None
):
    """The exact effect the confirmation would produce, in plain language.

    Derived from the account's actual ownership, type and balance, plus the
    ledger accounts the posting would touch when one exists. For a reanchor the
    effect list is the domain plan itself (``cv.opening_plan``), so every reversal,
    replacement, bridge removal or relocation and carry-end correction the command
    will post is shown with its date, amounts and evidence link. No amount is
    invented: the balance is the one the owner read off the statement, and a
    verified zero balance promises no journal line at all.
    """
    cents = facts["closing_balance_cents"]
    is_business = account.ownership == OWNERSHIP_BUSINESS
    is_card = account.account_type == ACCOUNT_TYPE_CREDIT_CARD
    posts_journal = is_business and cents > 0 and not already
    lines = []
    if posts_journal:
        position = LedgerAccount.objects.filter(source_account=account).first()
        equity = LedgerAccount.objects.filter(code=cv.OPENING_EQUITY_CODE).first()
        # The line is named by the exact ledger position the entry touches, spelled
        # as a balance so the owner cannot read it as income, and with its chart
        # code so the preview names the same account the journal entry will show.
        position_label = (
            f"{position.code} {position.label} balance" if position is not None
            else f"{account.name} balance"
        )
        equity_label = (
            f"{equity.code} {equity.label}" if equity is not None else "Opening Equity"
        )
        if is_card:
            lines = [
                {
                    "label": position_label,
                    "direction": "credit",
                    "amount_cents": cents,
                    "why": "the balance you owe on this card at the closing date",
                },
                {
                    "label": equity_label,
                    "direction": "debit",
                    "amount_cents": cents,
                    "why": "your opening position in the business",
                },
            ]
        else:
            lines = [
                {
                    "label": position_label,
                    "direction": "debit",
                    "amount_cents": cents,
                    "why": "what this account held at the closing date",
                },
                {
                    "label": equity_label,
                    "direction": "credit",
                    "amount_cents": cents,
                    "why": "your opening position in the business",
                },
            ]

    notes = []
    if already:
        notes.append(
            "These are exactly the facts already recorded as this account's verified "
            "checkpoint. Confirming records nothing new and changes nothing."
        )
    elif posts_journal:
        notes.append(
            "This is a balance-only opening position: it records what the account held on "
            "that date, offset against Opening Equity. It is not income, and it is never "
            "counted in income or expense totals."
        )
        notes.append(
            "It is not a payment, an invoice or a transaction — no receipt, sale or fee is "
            "created by this checkpoint."
        )
    elif is_business:
        notes.append(
            "A verified zero balance is recorded as an explicit reviewed decision with no "
            "journal entry: nothing is invented, and the checkpoint still counts as coverage "
            "from that date."
        )
    else:
        notes.append(
            "This is a personal account, so it keeps its own register: no business asset or "
            "liability is created, and this checkpoint is never shown as business coverage "
            "or included in business reports."
        )
        if mode == "personal-checkpoint" and not already:
            notes.append(
                f"This personal account already has a verified checkpoint "
                f"({_checkpoint_amount(state)}, {state['closing_date']}, evidence "
                f"{state['source_ref']}). The reviewed reanchor command exists only for business "
                "ledger accounts, so this page offers no replacement and the existing checkpoint "
                "stays unchanged."
            )
    if mode == "reanchor" and not already:
        notes.append(
            f"The current checkpoint (revision {state['revision']}, "
            f"{_checkpoint_amount(state)}, {state['closing_date']}, evidence "
            f"{state['source_ref']}) is explicitly reversed and replaced at the next revision "
            "of the same stable opening event. The superseded checkpoint stays in the journal "
            "as history with its own source reference."
        )
        notes.append(
            "Any reviewed backfill bridge whose backfilled event now falls inside the new "
            "covered window is explicitly reversed, so that event stands on its own. Nothing "
            "is recalculated silently and no historical income is reposted."
        )
    effects = []
    if mode == "reanchor" and not already and plan is not None:
        effects = _plan_effects(plan["payload"])
    no_confirm = mode == "personal-checkpoint" and not already
    if plan_error is not None:
        no_confirm = True
        notes.append(
            f"The reviewed command refuses this preview: {plan_error} No confirmation is "
            "offered here, and nothing has been recorded."
        )
    if no_confirm:
        notes.append(
            "No confirmation is offered on this page: there is no reviewed command that "
            "would record these facts for this account as it stands now."
        )
    return {
        "mode": mode,
        "account": account,
        "is_business": is_business,
        "is_card": is_card,
        "closing_date": facts["closing_date"],
        "closing_balance_cents": cents,
        "balance_text": _canonical_balance(cents),
        "source_ref": facts["source_ref"],
        "reason": facts["reason"],
        "posts_journal": posts_journal,
        "lines": lines,
        "effects": effects,
        "no_confirm": no_confirm,
        "notes": notes,
        "current": state,
        "already": already,
        "actor": actor,
        "signature": signature,
    }


def _checkpoint_amount(state):
    if state is None or state["closing_balance_cents"] is None:
        return "balance not preserved in the checkpoint reference"
    return f"${_canonical_balance(state['closing_balance_cents'])}"


def _render_form(request, form):
    """Re-render the guided form with the owner's typed input retained."""
    return render(
        request,
        "core/cutover_opening.html",
        {
            "form": form,
            "checkpoints": _checkpoint_rows(),
        },
    )


@login_required
def opening_checkpoint(request):
    """Guided reviewed opening checkpoint: the form (GET) and its preview (POST).

    Neither stage posts, corrects, reanchors or links anything.
    """
    if request.method == "POST":
        form = CheckpointReviewForm(request.POST)
        if not form.is_valid():
            return _render_form(request, form)
        facts = _facts(form)
        account = facts["account"]
        state = _opening_state(account)
        mode, already, reason_required = _decide(account, state, facts)
        if reason_required and not facts["reason"]:
            form.add_error(
                "reason",
                "A reason is required: this account already has a verified checkpoint, and "
                "replacing it must record why. The existing checkpoint is unchanged.",
            )
            return _render_form(request, form)
        plan, plan_error = (None, None)
        if mode == "reanchor" and not already:
            plan, plan_error = _plan_for(
                account=account, facts=facts, actor=request.user.username
            )
        payload = _preview_payload(
            mode=mode, account=account, state=state, facts=facts,
            actor=request.user.username, plan=plan,
        )
        signature = _preview_signature(payload)
        preview = _build_preview(
            account=account, state=state, facts=facts, mode=mode, already=already,
            actor=request.user.username, signature=signature, plan=plan,
            plan_error=plan_error,
        )
        return render(
            request,
            "core/cutover_opening_preview.html",
            {
                "preview": preview,
                "form": form,
                "checkpoints": _checkpoint_rows(),
            },
        )
    return _render_form(request, CheckpointReviewForm())


def _execute(
    *, mode, account, facts, actor, expected_revision=None,
    expected_plan_fingerprint=None, expected_source_identity=None,
):
    """Call the reviewed domain command for this account. No other write path.

    A reanchor carries both facts the preview was produced against: the checkpoint
    revision (``expected_revision``) and the identity of the exact effect that was
    previewed (``expected_plan_fingerprint``). Both are checked by
    ``core.ledger_cutover.reanchor`` inside its own serialized write transaction,
    against the checkpoint, bridges and superseded carries that actually stand at
    the moment it posts, so a stale preview is refused at the domain boundary and
    not only here — and the refusal rolls back the whole command, leaving no
    partial reversal, replacement, bridge or carry-end correction. A first opening
    is guarded at the same boundary by the posting layer: the stable opening event
    identity either already holds exactly these reviewed facts (an idempotent no-op)
    or holds different ones, which the posting layer refuses as changed facts under
    one event identity.

    Both commands additionally carry ``expected_source_identity`` — the account
    ownership, type, currency and ledger-link identity the signed preview was
    produced against (C0). Each command re-reads the account row fresh inside its
    own transaction, before any chart row or posting exists, and refuses with
    ``CutoverConflict`` when the account changed after the preview, so a mutation
    that lands between this view's payload comparison and the command's write is
    refused at the domain boundary with zero residue rather than posted against
    the changed account.
    """
    source_ref = {"kind": STATEMENT_REF_KIND, "ref": facts["source_ref"]}
    if mode == "reanchor":
        return cv.reanchor(
            account=account,
            new_anchor_date=facts["closing_date"],
            new_closing_balance_cents=facts["closing_balance_cents"],
            reviewer=actor,
            reason=facts["reason"],
            source_ref=source_ref,
            expected_revision=expected_revision,
            expected_plan_fingerprint=expected_plan_fingerprint,
            expected_source_identity=expected_source_identity,
        )
    return cv.record_opening_position(
        account=account,
        closing_balance_cents=facts["closing_balance_cents"],
        economic_date=facts["closing_date"],
        source_ref=source_ref,
        reviewer=actor,
        expected_source_identity=expected_source_identity,
    )


@login_required
@require_POST
def opening_checkpoint_confirm(request):
    """Confirm one previewed checkpoint. The only path that reaches the ledger."""
    form = CheckpointReviewForm(request.POST)
    if not form.is_valid():
        form.add_error(
            None,
            "The confirmation was refused before anything was recorded. Fix the details and "
            "preview again.",
        )
        return _render_form(request, form)
    facts = _facts(form)
    account = facts["account"]
    actor = request.user.username

    # Freshly re-read the account's state: the confirmation is bound to what the
    # preview actually saw, not to what the browser is holding.
    state = _opening_state(account)
    mode, already, reason_required = _decide(account, state, facts)
    plan, plan_error = (None, None)
    if mode == "reanchor" and not already:
        plan, plan_error = _plan_for(account=account, facts=facts, actor=actor)
    payload = _preview_payload(
        mode=mode, account=account, state=state, facts=facts, actor=actor, plan=plan
    )
    submitted = (request.POST.get("preview_signature") or "").strip()
    signed = _submitted_preview(submitted)

    # The reason rule is reported first: when the account already has a verified
    # checkpoint, the actionable fact the owner is missing is *why* it is being
    # replaced, so a missing reason is refused before any other refusal.
    if reason_required and not facts["reason"]:
        form.add_error(
            "reason",
            "A reason is required to replace this account's verified checkpoint. Nothing was "
            "recorded.",
        )
        return _render_form(request, form)
    # The personal-register rule is reported before the preview identity: when the
    # account already holds a different personal checkpoint, no reviewed command can
    # record these facts for it at all, which is the fact the owner needs to act on.
    # Either way nothing is written.
    if mode == "personal-checkpoint" and not already:
        messages.error(
            request,
            "This personal account already has a different verified checkpoint "
            f"({_checkpoint_amount(state)}, {state['closing_date']}, evidence "
            f"{state['source_ref']}). The reviewed reanchor command applies to business ledger "
            "accounts only, so no replacement is offered here and the existing checkpoint is "
            "unchanged. Correcting a personal register is a later-milestone decision.",
        )
        return _render_form(request, form)
    # The preview identity is a server signature, and it is compared against the
    # payload re-derived here from the account's real state — never against
    # anything the browser claims. A token that was forged, edited, produced for
    # another account, actor or checkpoint, or produced for a checkpoint, bridge or
    # carry that has since moved, fails here.
    if signed != payload and not already:
        messages.error(
            request,
            "This preview is no longer current: the checkpoint or the details changed since "
            "it was shown. Nothing was recorded — review the current preview and confirm "
            "again.",
        )
        return _render_form(request, form)
    if plan_error is not None:
        messages.error(request, f"Nothing was recorded: {plan_error}")
        return _render_form(request, form)
    if already:
        # Identical replay of an already-committed reviewed checkpoint: the event
        # posted once, so nothing is posted again (M0_POSTING_RULES.md).
        messages.success(
            request,
            f"{account.name} already has exactly this verified checkpoint "
            f"({facts['closing_date']}, ${_canonical_balance(facts['closing_balance_cents'])}, "
            f"evidence {facts['source_ref']}). Nothing new was recorded.",
        )
        return redirect("opening_checkpoint")

    try:
        result = _execute(
            mode=mode, account=account, facts=facts, actor=actor,
            expected_revision=state["revision"] if state is not None else None,
            expected_plan_fingerprint=plan["fingerprint"] if plan is not None else None,
            expected_source_identity=_previewed_source_identity(signed),
        )
    except (cv.CutoverError, corrections.LedgerCorrectionError, PostingError) as exc:
        # Expected domain refusals: a formally locked statement period, a checkpoint
        # that no longer fits, or changed facts under one event identity. A reanchor
        # runs its reversal and replacement in one transaction, so a refusal leaves
        # nothing partial; show guided feedback with the typed facts retained rather
        # than a raw error page.
        messages.error(request, f"Nothing was recorded: {exc}")
        return _render_form(request, form)

    if not result.created:
        messages.success(
            request,
            f"{account.name} already had this exact reviewed checkpoint at revision "
            f"{result.revision}. Nothing was posted a second time.",
        )
        return redirect("opening_checkpoint")

    if result.entry_id is None:
        messages.success(
            request,
            f"Recorded the reviewed {facts['closing_date']} checkpoint for {account.name}: "
            f"${_canonical_balance(facts['closing_balance_cents'])}, evidence "
            f"{facts['source_ref']}, as an explicit no-post decision. It creates no business "
            "balance and no journal line.",
        )
        return redirect("opening_checkpoint")
    messages.success(
        request,
        f"Recorded the reviewed {facts['closing_date']} opening checkpoint for {account.name}: "
        f"${_canonical_balance(facts['closing_balance_cents'])} as a balance-only entry "
        f"(journal entry {result.entry_id}, revision {result.revision}). It is not income.",
    )
    return redirect("journal_entry", pk=result.entry_id)
