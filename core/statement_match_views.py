"""M6-003 (UI half): the owner's movement detail, match and pairing page.

Controlling documents: ``M6_003_TICKET.md`` (matching a register movement to an
existing recorded event, pairing two movements as one transfer),
``M0_POSTING_RULES.md`` (rule 3: a transfer between tracked accounts is neither
income nor operating expense; rule 4: business purpose is independent of payment
source) and the accepted services ``core.statement_match``,
``core.statement_match_candidates`` and ``core.statement_transfers``.

One owner-authenticated route, ``statement_match``, reached from a link on every
account-register movement row. The page is a plain front end for the accepted
services and adds no matching, pairing or posting decision of its own:

* GET reads only. It shows the movement's own identity (account and balance
  direction, statement date, exact signed cents, description, source-row
  lineage), its current claim when it already has one, every existing-event
  candidate the candidate service returns — with each candidate's reasons,
  conflicts, blockers and already-used state — and the register movements this
  one could pair with, listed only where the pairing is one the transfer
  service can support: exact equal gross, distinct accounts, opposing projected
  settlement sides, a supported owner-flow mapping. Nothing selects an
  ambiguous candidate for the owner. The supported pairings are paged in a
  fixed order (statement date, then movement id) with Previous and Next links,
  so every supported candidate is reachable and can be previewed, not only the
  ones that happen to fall on the first page.
* A preview submit (``preview_existing`` / ``preview_transfer``) calls only the
  read-only ``prepare`` services, shows the exact reviewed facts, and issues
  one signed confirmation token bound to that preview's digest. The token uses
  this page's own salt, distinct from the register review page's.
* Only a confirm submit (``confirm_existing`` / ``confirm_transfer``) can write,
  and only through the accepted services, from the facts the token signed: the
  movement, the chosen candidate (kind and source id) or the chosen pairing
  (second movement and the owner-named settlement date), the request UUID, the
  preview digest and the actor. A forged, expired, foreign-movement,
  wrong-action or wrong-actor token is refused before any write is asked for;
  a blank reason never reaches the service; a stale or mismatched digest is
  refused by the service and reported without any default action. The exact
  same token confirmed twice replays the recorded outcome, never a second
  posting.

The pairing candidate list is pre-filtered for display with the transfer
service's own judgement helpers (``_cash_side``, ``_mapping_for``), so the page
only ever lists a pairing the service itself could support; refusals the
service would raise are hidden from the candidate list rather than guessed at.
Paging follows that same filtering: the query first keeps only the signs and
account types the service's cash-side rule can project as the opposite side. A
candidate set small enough to judge in one pass is judged that way, and the page
count shown is exact; a larger one is read only as far as the requested page
needs, so opening a pairing page never turns every equal-amount movement in the
register into a scan. The preview and confirm both go through the service's
public entry points, which re-check everything.

The page the owner chose travels with the pairing forms as a plain display
field (``pair_page``), never as part of a signed token: a preview, a refusal or
a kept preview re-renders the same page, so a candidate chosen on a later page
is not pushed out of sight by the next submit.

No journal, posting, receipt, expense, refund or period row is written by this
page directly: the match command only attaches statement-row evidence, and the
transfer command posts its one accepted settlement.
"""
from __future__ import annotations

import re
import uuid

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db.models import Q
from django.shortcuts import get_object_or_404, render

from core import statement_match as match_service
from core import statement_match_candidates as candidate_service
from core import statement_transfers as transfer_service
from core.models import (
    ACCOUNT_TYPE_CREDIT_CARD,
    MOVEMENT_RESOLUTION_EXISTING,
    MOVEMENT_RESOLUTION_KIND_CHOICES,
    MOVEMENT_SOURCE_CHOICES,
    RESOLUTION_SIDE_IN,
    RESOLUTION_SIDE_OUT,
    StatementMovement,
    StatementMovementResolution,
)

#: This page's own signer salt: distinct from the register review page's salt,
#: so a register confirmation token is never accepted here and vice versa.
PREVIEW_SIGNER_SALT = "core.statement_match_views.m6-003"
PREVIEW_MAX_AGE_SECONDS = int(getattr(
    settings, "STATEMENT_MATCH_PREVIEW_MAX_AGE_SECONDS", 900))
DIGEST_PATTERN = re.compile(r"\A[0-9a-f]{64}\Z")

ACTION_PREVIEW_EXISTING = "preview_existing"
ACTION_CONFIRM_EXISTING = "confirm_existing"
ACTION_PREVIEW_TRANSFER = "preview_transfer"
ACTION_CONFIRM_TRANSFER = "confirm_transfer"
CONFIRM_ACTIONS = (ACTION_CONFIRM_EXISTING, ACTION_CONFIRM_TRANSFER)

#: The four candidate kinds the candidate service reports, in the owner's words.
CANDIDATE_KIND_LABELS = {
    "historical_receipt": "Historical backfill item",
    "client_payment": "Client payment",
    "expense_charge": "Recorded expense",
    "vendor_refund": "Vendor refund",
}
#: The accepted transfer mappings, in the owner's words (rule 3 / rule 4).
MAPPING_LABELS = {
    transfer_service.MAPPING_RESERVE:
        "Between two tracked business accounts — an asset move only, never "
        "income or expense (rule 3)",
    transfer_service.MAPPING_CARD_SETTLEMENT:
        "Card settlement — paying the business card liability; from a personal "
        "account it credits Owner Contribution (rule 4)",
    transfer_service.MAPPING_CONTRIBUTION:
        "Owner contribution — personal money into a business account, not revenue",
    transfer_service.MAPPING_DRAW:
        "Owner draw — business money into a personal account, not an expense",
    transfer_service.MAPPING_PERSONAL_NO_POST:
        "Personal to personal — an explicit no-business-posting decision, no "
        "journal line",
}
SOURCE_KIND_LABELS = dict(MOVEMENT_SOURCE_CHOICES)
#: A recorded claim is shown with its own kind in the owner's words: 'existing' is
#: the M6-003 match of a register row to an already-recorded event, 'classified' is
#: the M6-004 new expense event this register row is the source evidence for, and
#: 'transfer' is one side of a paired settlement.
RESOLUTION_KIND_LABELS = dict(MOVEMENT_RESOLUTION_KIND_CHOICES)
SIDE_WORDS = {RESOLUTION_SIDE_OUT: "leaves its account",
              RESOLUTION_SIDE_IN: "enters its account"}
#: Supported pairings are listed one page at a time. Every candidate the
#: transfer service could support is reachable through the page links, so a
#: larger register never hides a pairing the owner needs.
PAIRING_CANDIDATES_PER_PAGE = 20
#: Below this many equal-amount candidates, every one is judged in a single
#: pass and the page count shown is exact. Above it, opening a page reads only
#: as far as it needs to fill that page, so a very large register never turns
#: the match page into a full scan; the page then says a further page exists
#: rather than claiming a total it did not count.
PAIRING_CANDIDATES_SCAN_CAP = 200


def _dollars(cents):
    """Exact two-decimal dollars for one signed integer-cent amount."""
    cents = int(cents)
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}{cents // 100}.{cents % 100:02d}"


def _balance_noun(account):
    return ("amount owed" if account.account_type == ACCOUNT_TYPE_CREDIT_CARD
            else "funds held")


def _row_facts(row, kind_label):
    """One accepted statement-row occurrence, linked to its import and file."""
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
        "balance_noun": _balance_noun(account),
        "statement_date": movement.statement_date,
        "amount": _dollars(movement.amount_cents),
        "amount_cents": movement.amount_cents,
        "currency": movement.currency,
        "description": movement.description or "",
        "external_id": movement.external_id or "",
        "external_namespace": movement.external_namespace or "",
        "rows": rows,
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
        "movement_ids": [resolution.movement_id],
    }


def _candidate_display(candidate):
    """The chosen candidate's review facts, in exact dollars for the preview."""
    if candidate is None:
        return None
    return {
        "source_label": candidate.source_label,
        "currency": candidate.currency,
        "gross": _dollars(candidate.gross_cents),
        "signed": _dollars(candidate.signed_cents),
        "direction": candidate.direction,
        "economic_date": candidate.economic_date,
        "recorded_statement_date": candidate.recorded_statement_date,
        "corroborated_by": candidate.lineage.get("corroborated_by", []),
    }


# --- the signed confirmation token ---------------------------------------------
#
# The token signs exactly what the owner reviewed: the action it authorizes, the
# movement it is for, the chosen candidate or the chosen pairing (second
# movement and settlement date), the preview digest, a fresh request UUID that
# makes a retry one confirmation rather than two, and the actor who reviewed it.
# A token signed with the register page's salt, an expired token, a token for
# another movement or for the other kind of action is refused before any write.


def _issue_token(preview, *, action, movement, actor, extra):
    payload = {
        "v": 1,
        "action": action,
        "movement_id": movement.pk,
        "actor": actor,
        "request_uuid": str(uuid.uuid4()),
        "digest": preview.digest,
    }
    payload.update(extra)
    return signing.dumps(payload, salt=PREVIEW_SIGNER_SALT)


def _read_token(submitted):
    """Return ``(payload, refusal_message)`` for a submitted token."""
    if not submitted:
        return None, ("No reviewed preview was attached to this confirmation: "
                      "press Preview (reads only) and confirm the facts it shows.")
    try:
        payload = signing.loads(submitted, salt=PREVIEW_SIGNER_SALT,
                                max_age=PREVIEW_MAX_AGE_SECONDS)
    except signing.SignatureExpired:
        return None, ("That reviewed preview has expired. Nothing was confirmed: "
                      "review the current facts and confirm a fresh preview.")
    except (signing.BadSignature, ValueError, TypeError):
        return None, ("That confirmation token was not signed by this match page "
                      "for this movement review. Nothing was confirmed.")
    if (not isinstance(payload, dict) or payload.get("v") != 1
            or payload.get("action") not in CONFIRM_ACTIONS
            or not isinstance(payload.get("movement_id"), int)
            or not isinstance(payload.get("digest"), str)
            or not DIGEST_PATTERN.match(payload["digest"])
            or not isinstance(payload.get("request_uuid"), str)
            or not isinstance(payload.get("actor"), str)):
        return None, ("That confirmation token is incomplete or was not issued by "
                      "this match page's preview. Nothing was confirmed.")
    return payload, None


# --- what the page lists (read-only) --------------------------------------------


def _candidate_rows(movement, resolved):
    """Every existing-event candidate, with its reasons and already-used state.

    The candidate service's judgement is passed through untouched: compatible,
    ambiguous, conflicts, blockers and notes are shown as recorded, and a
    candidate whose event is already claimed by another movement is labelled
    used instead of offered. Nothing here selects a candidate for the owner.
    """
    try:
        candidates = candidate_service.find_existing_candidates(movement.pk)
    except candidate_service.ExistingCandidateError as exc:
        return [], str(exc)
    event_keys = [c.event_key for c in candidates if c.event_key]
    claimed_by = {}
    if event_keys:
        for claim in StatementMovementResolution.objects.filter(
                event_key__in=event_keys).order_by("id"):
            claimed_by.setdefault(claim.event_key, []).append(claim.movement_id)
    rows = []
    for candidate in candidates:
        used_by = [mid for mid in claimed_by.get(candidate.event_key, [])
                   if mid != movement.pk] if candidate.event_key else []
        rows.append({
            "kind": candidate.kind,
            "kind_label": CANDIDATE_KIND_LABELS.get(candidate.kind, candidate.kind),
            "source_id": candidate.source_id,
            "source_label": candidate.source_label,
            "account_id": candidate.account_id,
            "currency": candidate.currency,
            "gross": _dollars(candidate.gross_cents),
            "signed": _dollars(candidate.signed_cents),
            "direction": candidate.direction,
            "economic_date": candidate.economic_date,
            "recorded_statement_date": candidate.recorded_statement_date,
            "match_date": candidate.match_date,
            "event_key": candidate.event_key,
            "revision": candidate.revision,
            "revisions": list(candidate.revisions),
            "posting_status": candidate.posting_status,
            "compatible": candidate.compatible,
            "ambiguous": candidate.ambiguous,
            "conflicts": list(candidate.conflicts),
            "blockers": list(candidate.blockers),
            "notes": list(candidate.notes),
            "corroborated_by": candidate.lineage.get("corroborated_by", []),
            "used_by": used_by,
            "selectable": bool(candidate.compatible and not used_by and not resolved),
        })
    return rows, None


def _no_pairings(refusal):
    """A pairing section that offers nothing, with the paging keys present so
    the page renders the same shape whatever the reason."""
    return {"refusal": refusal, "rows": [], "page": 1,
            "page_size": PAIRING_CANDIDATES_PER_PAGE,
            "previous_page": 1, "next_page": 1,
            "has_previous": False, "has_next": False,
            "first_index": 0, "last_index": 0,
            "total": 0, "last_page": 1, "clamped": False}


def _requested_pairing_page(request):
    """The pairing page the owner is on.

    Either the ``?page=N`` link the page's own Previous/Next controls set, or
    the plain ``pair_page`` field every pairing preview and confirm form
    carries, so a preview, a refusal or a kept preview re-renders the page the
    owner chose instead of jumping back to the first candidates. The page is
    display state only: it is never part of a signed confirmation token, and a
    page with nothing on it is clamped to the pages that exist.
    """
    raw = (request.POST.get("pair_page") if request.method == "POST"
           else request.GET.get("page"))
    try:
        page = int(raw)
    except (TypeError, ValueError):
        return 1
    return page if page >= 1 else 1


def _pairing_context(movement, resolved, page):
    """Movements this one could pair with, listed only where the transfer
    service could support the pairing, and with the settlement date left for
    the owner to name — never defaulted from either statement date.

    The supported candidates are paged in one fixed order — statement date,
    then movement id — so each candidate sits on exactly one page and the page
    links stay stable across a preview or a refusal. Every candidate is
    reachable: ``PAIRING_CANDIDATES_PER_PAGE`` of them are listed at a time and
    Previous/Next links walk the rest.

    The candidate query first keeps only the account types and signs the
    transfer service's own cash-side rule can project as the opposing side (a
    card movement that raises what the card owes is spending, never a sending
    side); the owner-flow judgement is left to ``_mapping_for``, so a pairing
    the accepted contract does not support is still never offered. A candidate
    set within ``PAIRING_CANDIDATES_SCAN_CAP`` is judged in one pass and the
    page count shown is exact; beyond it the scan stops as soon as the requested
    page is filled plus one, so opening a page reads that page rather than every
    movement holding the same cents.
    """
    size = PAIRING_CANDIDATES_PER_PAGE
    if resolved:
        return _no_pairings("This movement already has a recorded claim, so it is "
                            "not offered for pairing: a movement has one current "
                            "claim. Review that claim instead.")
    gross = abs(movement.amount_cents)
    if gross == 0:
        return _no_pairings("This movement records a verified zero balance change: "
                            "it is a real no-change record, so it cannot be one "
                            "side of a settlement.")
    try:
        own_side = transfer_service._cash_side(movement)
    except transfer_service.StatementTransferError as exc:
        return _no_pairings(str(exc))
    claimed_ids = StatementMovementResolution.objects.values_list(
        "movement_id", flat=True)
    if own_side == RESOLUTION_SIDE_OUT:
        # The other side has to be one the service projects as entering its own
        # account: cash funds rising, or a card balance falling.
        opposing = (Q(account__account_type__in=transfer_service.CASH_TYPES,
                      amount_cents=gross)
                    | Q(account__account_type=ACCOUNT_TYPE_CREDIT_CARD,
                        amount_cents=-gross))
    else:
        # The other side has to be one the service projects as leaving its own
        # account: only cash funds falling qualifies.
        opposing = Q(account__account_type__in=transfer_service.CASH_TYPES,
                     amount_cents=-gross)
    others = (StatementMovement.objects
              .filter(currency=movement.currency).filter(opposing)
              .exclude(account_id=movement.account_id)
              .exclude(pk__in=claimed_ids)
              .exclude(pk=movement.pk)
              .select_related("account")
              .order_by("statement_date", "id"))
    # How to read the candidates. When the equal-amount candidates are few
    # enough to judge in one pass — the usual case — the page count is exact.
    # When they are not, the scan stops as soon as the requested page is filled
    # plus one, so opening a page reads a bounded slice of the register and the
    # links still walk the rest.
    count = others.count()
    scan_limit = (count + 1 if count <= PAIRING_CANDIDATES_SCAN_CAP
                  else page * size + 1)
    found = []
    stopped_early = False
    for other in others.iterator(chunk_size=size):
        try:
            side = transfer_service._cash_side(other)
            if side == own_side:
                continue
            out, inn = ((movement, other) if own_side == RESOLUTION_SIDE_OUT
                        else (other, movement))
            mapping, no_business_posting = transfer_service._mapping_for(
                out.account, inn.account)
        except transfer_service.StatementTransferError:
            # A pairing the accepted contract does not support is not offered;
            # the service's own refusal stays with the reviewed resolution path.
            continue
        found.append({
            "movement_id": other.pk,
            "account_name": other.account.name,
            "account_type": other.account.account_type,
            "balance_noun": _balance_noun(other.account),
            "statement_date": other.statement_date,
            "amount": _dollars(other.amount_cents),
            "side": side,
            "side_words": SIDE_WORDS[side],
            "out_account": out.account.name,
            "in_account": inn.account.name,
            "mapping": mapping,
            "mapping_label": MAPPING_LABELS.get(mapping, mapping),
            "no_business_posting": no_business_posting,
        })
        if len(found) >= scan_limit:
            stopped_early = True
            break
    total = None if stopped_early else len(found)
    requested_page = page
    if len(found) < (page - 1) * size + 1:
        # A stale link, or the facts moved since the link was shown: show the
        # last page that really has supported pairings instead of an empty one.
        page = max(1, (len(found) + size - 1) // size)
    window = found[(page - 1) * size: page * size]
    return {
        "refusal": None,
        "rows": window,
        "page": page,
        "page_size": size,
        "previous_page": page - 1,
        "next_page": page + 1,
        "has_previous": page > 1,
        "has_next": (len(found) > page * size) if total is not None else True,
        "first_index": (page - 1) * size + 1 if window else 0,
        "last_index": (page - 1) * size + len(window),
        # Exact only while every candidate was judged; in the bounded probe the
        # page knows a further page exists, not how far the list goes.
        "total": total,
        "last_page": ((total + size - 1) // size if total else 1)
                     if total is not None else None,
        "clamped": page != requested_page,
    }


# --- preview submits (read-only) -------------------------------------------------


def _preview_existing(request, movement):
    """Run the accepted read-only prepare for the one candidate the owner named."""
    source_kind = request.POST.get("candidate_kind") or ""
    raw_source = request.POST.get("candidate_source") or ""
    try:
        source_id = int(raw_source)
    except ValueError:
        messages.error(
            request, "Previewing a match needs the exact candidate this page "
                     "listed (its kind and source id). Nothing was previewed.")
        return None
    try:
        preview = match_service.prepare_existing_match(
            movement.pk, MOVEMENT_RESOLUTION_EXISTING, source_id,
            source_kind=source_kind)
    except match_service.StatementMatchError as exc:
        messages.error(request, f"{exc} No match preview was shown, and nothing "
                               "was confirmed.")
        return None
    context = preview.as_dict()
    context["candidate"] = _candidate_display(preview.candidate)
    context["kind_label"] = CANDIDATE_KIND_LABELS.get(
        preview.source_kind, preview.source_kind)
    context["action"] = ACTION_CONFIRM_EXISTING
    context["token"] = _issue_token(
        preview, action=ACTION_CONFIRM_EXISTING, movement=movement,
        actor=request.user.get_username(),
        extra={"kind": MOVEMENT_RESOLUTION_EXISTING,
               "source_id": preview.source_id,
               "source_kind": preview.source_kind})
    return context


def _preview_transfer(request, movement):
    """Run the accepted read-only prepare for the pairing the owner named. The
    settlement date is asked for separately: neither statement date is assumed."""
    raw_pair = request.POST.get("pair_with") or ""
    try:
        pair_with = int(raw_pair)
    except ValueError:
        messages.error(
            request, "Previewing a pairing needs one of the register movements "
                     "this page listed. Nothing was previewed.")
        return None
    settlement_date = (request.POST.get("settlement_date") or "").strip()
    if not settlement_date:
        messages.error(
            request, "Previewing a pairing needs the settlement date you reviewed, "
                     "named deliberately: neither movement's statement date is "
                     "assumed to be it, and no institution timing is guessed. "
                     "Nothing was previewed.")
        return None
    try:
        preview = transfer_service.prepare_transfer(
            movement.pk, pair_with, settlement_date=settlement_date)
    except transfer_service.StatementTransferError as exc:
        messages.error(request, f"{exc} No pairing preview was shown, and nothing "
                               "was confirmed.")
        return None
    context = preview.as_dict()
    context["mapping_label"] = MAPPING_LABELS.get(preview.mapping, preview.mapping)
    context["action"] = ACTION_CONFIRM_TRANSFER
    context["token"] = _issue_token(
        preview, action=ACTION_CONFIRM_TRANSFER, movement=movement,
        actor=request.user.get_username(),
        extra={"first_movement_id": preview.first_movement_id,
               "second_movement_id": preview.second_movement_id,
               "settlement_date": preview.settlement_date})
    return context


# --- confirm submits (the only writes, entirely through the services) -----------


def _token_is_for(request, movement, payload):
    """Refuse a token that was not issued for this movement and this action."""
    submitted_action = request.POST.get("action") or ""
    if payload["action"] != submitted_action:
        return ("That confirmation token was issued for a different action than "
                "the one submitted. Nothing was confirmed.")
    if payload["movement_id"] != movement.pk:
        return ("That confirmation token belongs to a different movement's "
                "review. Nothing was confirmed.")
    if payload["actor"] != request.user.get_username():
        return ("That confirmation token was issued for a different actor than "
                "the signed-in owner. Nothing was confirmed.")
    if payload["action"] == ACTION_CONFIRM_TRANSFER and movement.pk not in (
            payload.get("first_movement_id"), payload.get("second_movement_id")):
        return ("That confirmation token pairs two other movements. Nothing was "
                "confirmed.")
    return None


def _reason_or_refusal(request, payload):
    reason = (request.POST.get("reason") or "").strip()
    if not reason:
        messages.error(
            request, "Confirming needs a reason in your own words: why this "
                     "movement is this event or this settlement. Nothing was "
                     "confirmed, and the preview you reviewed is shown again "
                     "below unchanged.")
        return None
    return reason


def _confirm_existing(request, movement):
    payload, refusal = _read_token(request.POST.get("token"))
    if refusal:
        messages.error(request, refusal)
        return {}
    refusal = _token_is_for(request, movement, payload)
    if refusal:
        messages.error(request, refusal)
        return {}
    reason = _reason_or_refusal(request, payload)
    if reason is None:
        return _kept_preview_or_notice(request, payload)
    try:
        result = match_service.confirm_existing_match(
            payload["movement_id"], payload["kind"], payload["source_id"],
            request_id=payload["request_uuid"], actor=payload["actor"],
            reason=reason, expected_digest=payload["digest"],
            source_kind=payload["source_kind"])
    except match_service.StatementMatchError as exc:
        messages.error(request, f"{exc} Nothing was confirmed.")
        return {}
    receipt = result.as_dict()
    receipt["source_id"] = payload["source_id"]  # the candidate the token signed
    receipt["title"] = (
        "Match already recorded — this request replayed the recorded claim "
        "instead of applying it a second time."
        if result.replayed else "Match confirmed.")
    receipt["kind_label"] = CANDIDATE_KIND_LABELS.get(
        payload["source_kind"], payload["source_kind"])
    return {"receipt": receipt}


def _confirm_transfer(request, movement):
    payload, refusal = _read_token(request.POST.get("token"))
    if refusal:
        messages.error(request, refusal)
        return {}
    refusal = _token_is_for(request, movement, payload)
    if refusal:
        messages.error(request, refusal)
        return {}
    reason = _reason_or_refusal(request, payload)
    if reason is None:
        return _kept_preview_or_notice(request, payload)
    try:
        result = transfer_service.confirm_transfer(
            payload["first_movement_id"], payload["second_movement_id"],
            settlement_date=payload["settlement_date"],
            request_id=payload["request_uuid"], actor=payload["actor"],
            reason=reason, expected_digest=payload["digest"])
    except transfer_service.StatementTransferError as exc:
        messages.error(request, f"{exc} Nothing was confirmed.")
        return {}
    receipt = result.as_dict()
    receipt["title"] = (
        "Pairing already recorded — this request replayed the recorded settlement "
        "instead of applying it a second time."
        if result.replayed else "Pairing confirmed.")
    receipt["mapping_label"] = MAPPING_LABELS.get(result.mapping, result.mapping)
    return {"receipt": receipt}


def _kept_preview_or_notice(request, payload):
    """Re-run the read-only prepare for exactly what the token signed. When the
    facts have not changed, the same preview and token are shown again so the
    owner can add the missing reason; when they have, the stale preview is
    dropped and the fresh listing is shown instead."""
    if payload["action"] == ACTION_CONFIRM_EXISTING:
        try:
            preview = match_service.prepare_existing_match(
                payload["movement_id"], payload["kind"], payload["source_id"],
                source_kind=payload["source_kind"])
        except match_service.StatementMatchError:
            preview = None
    else:
        try:
            preview = transfer_service.prepare_transfer(
                payload["first_movement_id"], payload["second_movement_id"],
                settlement_date=payload["settlement_date"])
        except transfer_service.StatementTransferError:
            preview = None
    if preview is None or preview.digest != payload["digest"]:
        messages.error(request, "The facts changed since that preview was signed: "
                                "nothing was confirmed, and the current listing is "
                                "shown instead.")
        return {}
    context = preview.as_dict()
    context["candidate"] = _candidate_display(getattr(preview, "candidate", None))
    context["mapping_label"] = MAPPING_LABELS.get(
        getattr(preview, "mapping", ""), getattr(preview, "mapping", ""))
    context["kind_label"] = CANDIDATE_KIND_LABELS.get(
        payload.get("source_kind", ""), payload.get("source_kind", ""))
    context["action"] = payload["action"]
    context["token"] = signing.dumps(payload, salt=PREVIEW_SIGNER_SALT)
    return {"preview": context}


# --- the one route ---------------------------------------------------------------


@login_required
def match_movement(request, movement_pk):
    """One movement's detail, its match candidates and its pairing options.

    GET and both preview submits read only; only a confirm submit writes, and
    only through the accepted services, from the facts the signed token carries.
    """
    movement = get_object_or_404(
        StatementMovement.objects.select_related(
            "account", "original_row__statement_import"),
        pk=movement_pk)

    # The pairing page the owner chose, carried by the page links and by the
    # pairing forms, so a preview or a refusal keeps that page visible.
    pairing_page = _requested_pairing_page(request)
    extra = {}
    if request.method == "POST":
        action = request.POST.get("action") or ""
        if action == ACTION_PREVIEW_EXISTING:
            extra = {"preview": _preview_existing(request, movement)}
        elif action == ACTION_PREVIEW_TRANSFER:
            extra = {"preview": _preview_transfer(request, movement)}
        elif action == ACTION_CONFIRM_EXISTING:
            extra = _confirm_existing(request, movement)
        elif action == ACTION_CONFIRM_TRANSFER:
            extra = _confirm_transfer(request, movement)
        else:
            messages.error(request, "That action is not one this page offers. "
                                    "Nothing was confirmed.")
        if "preview" not in extra and "receipt" not in extra:
            extra = {}  # a refusal re-renders the fresh listing, with no action

    # The listing is always read from the state as it stands after any accepted
    # confirm: a movement just resolved is shown with its claim, not as a new offer.
    resolution = StatementMovementResolution.objects.filter(movement=movement).first()
    candidates, candidate_refusal = _candidate_rows(movement, resolution)

    # Read-only direction flags for the handoff card at the bottom of the page,
    # derived here on the server from the movement's signed cents and its
    # account type. On a credit card a positive amount is a charge against the
    # card and a negative amount is a credit reducing what is owed on it; on
    # every other tracked account a negative amount is money leaving the
    # account and a positive amount is money arriving in it. A zero amount is
    # neither. These flags choose guidance and links only: they are not part of
    # any preview or confirmation token and change no match or pairing flow.
    is_card = movement.account.account_type == ACCOUNT_TYPE_CREDIT_CARD
    amount_cents = movement.amount_cents
    context = {
        "movement": movement,
        "facts": _movement_facts(movement),
        "claim": _claim_facts(resolution) if resolution else None,
        "candidates": candidates,
        "candidate_refusal": candidate_refusal,
        "pairing": _pairing_context(movement, resolution, pairing_page),
        "preview": extra.get("preview"),
        "receipt": extra.get("receipt"),
        "is_card_credit": is_card and amount_cents < 0,
        "is_cash_inflow": (not is_card) and amount_cents > 0,
        "is_purchase": (amount_cents < 0 and not is_card) or (is_card and amount_cents > 0),
    }
    return render(request, "core/statement_match.html", context)
