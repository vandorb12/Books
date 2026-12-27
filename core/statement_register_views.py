"""M6-002 (UI half): the owner's register review pages.

Controlling documents: ``M6_002_TICKET.md`` (register identity),
``M0_CUTOVER_CONTRACT.md`` §§ Registers, checkpoints and Coverage,
``M0_POSTING_RULES.md`` (one economic event posts once),
``M0_TECHNICAL_PLAN.md`` (owner session auth, no public signup).

Two owner-authenticated routes, and nothing else. Both are plain front ends
for the accepted services:

* ``statement_register_review`` reads one staged import's plan through the
  read-only ``preview_register_import`` and shows it in plain language: what
  each row counts as and why, the counts by disposition, the signed balance
  delta the proposed new movements would add to *this* account's own balance,
  and for a weak-overlap row the candidate movements it was offered against.
  The owner can leave a row pending, link it to one listed candidate as a
  duplicate, or confirm it as a distinct purchase with a stated reason. The
  optional external-id namespace is untrusted until the owner acknowledges it
  names a verified or owner-asserted stable namespace for this account. When two
  effective mappings claim the exact same bytes for this account, the page also
  offers one explicit mapping choice, and shows which mapping these bytes are
  already settled to.
* ``account_register`` shows what the register already holds — canonical date,
  signed cents, description, source count per movement — plus how many staged
  rows are still unregistered, linked back to the imports they came from.

What these pages never do
-------------------------
GET and the review POST only call the read-only preview: no import, row,
movement, source link, receipt or file is written by them. Only the confirm
POST reaches ``confirm_register_import``, and only after the signed context
issued for the exact preview the owner reviewed is checked: preview signature,
request UUID, import id, account, reviewed namespace, and actor. A forged,
expired, foreign, or mismatched action is refused before the service is asked
to write anything. A confirmation the service refuses as stale sends the owner
to a fresh preview; a refusal that wrote nothing keeps the submitted signed
context only while it still matches the current preview. A row action this page
does not offer is refused in the page itself, before any service is called: it
is never mapped onto a default disposition.

No ledger, journal, posting, classification, checkpoint recount, or automatic
duplicate decision happens here. Money is exact integer cents throughout.

One exception is a write that is not a registration: when the exact same bytes
were staged for this account under two different effective mappings, the page
offers the explicit ``Use this mapping for these exact bytes`` action. It records
one append-only ``StatementInterpretationDecision`` through
``core.statement_register_interpretation`` — a settled reading, bound to the
exact preview reviewed, with the actor and reason — and it creates no movement,
no provenance link and no posting. The rejected mapping's rows stay visible in
Needs Review as the held reading.
"""

from __future__ import annotations

import uuid

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.paginator import Paginator
from django.db.models import Count, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import urlencode

from . import (
    report_links,
    statement_register,
    statement_register_confirmation,
    statement_register_interpretation,
)
from .models import (
    ACCOUNT_TYPE_CREDIT_CARD,
    MOVEMENT_SOURCE_CHOICES,
    FinancialAccount,
    StatementImport,
    StatementImportRow,
    StatementInterpretationDecision,
    StatementMovement,
    StatementRegisterConfirmation,
)

#: This page's own purpose: a token signed for another page (the staging
#: token, a backfill preview) is not a register confirmation, and vice versa.
PREVIEW_SIGNER_SALT = "core.statement_register_views.m6-002"
PREVIEW_MAX_AGE_SECONDS = int(getattr(
    settings, "STATEMENT_REGISTER_PREVIEW_MAX_AGE_SECONDS", 900))
SIGNATURE_LENGTH = 64

#: Bounded pages. Nothing here hides an unresolved row: the owner pages
#: through the file instead of the page silently dropping rows.
DECISIONS_PER_PAGE = 25
MOVEMENTS_PER_PAGE = 50
PENDING_IMPORTS_SHOWN = 12
RECENT_RECEIPTS_SHOWN = 5

ACTION_REVIEW = "review"
ACTION_CONFIRM = "confirm"
ACTION_SELECT = "select_interpretation"
ACTION_LEAVE_PENDING = "leave_pending"
ACTION_LINK_DUPLICATE = "link_duplicate"
ACTION_CONFIRM_DISTINCT = "confirm_distinct"

#: The only row-level radio actions this page offers. Anything else is refused
#: before the confirmation service is ever asked to write: an unrecognized
#: action must never fall through to a default disposition.
ROW_ACTIONS = (ACTION_LEAVE_PENDING, ACTION_LINK_DUPLICATE, ACTION_CONFIRM_DISTINCT)


class RegisterReviewResolutionError(ValueError):
    """A submitted row action is not one this page offers. It is raised before
    any write so an unrecognized action cannot be mapped to a default."""

#: What the page calls each preview disposition, in owner words.
DISPOSITION_LABELS = {
    statement_register.DISPOSITION_LINKED: "Already registered",
    statement_register.DISPOSITION_NEW: "New movement",
    statement_register.DISPOSITION_REPLAY: "Same file, same mapping: replay",
    statement_register.DISPOSITION_TRUSTED: "Trusted id match",
    statement_register.DISPOSITION_OVERLAP: "Needs Review: possible duplicate",
    statement_register.DISPOSITION_REVIEW: "Needs Review: conflicting evidence",
    statement_register.DISPOSITION_LOCKED: "Refused: locked range",
    statement_register.DISPOSITION_INVALID: "Not register activity",
}
#: Dispositions that stay pending: nothing is registered for them and nothing
#: is silently merged away either.
PENDING_DISPOSITIONS = (
    statement_register.DISPOSITION_OVERLAP,
    statement_register.DISPOSITION_REVIEW,
    statement_register.DISPOSITION_LOCKED,
    statement_register.DISPOSITION_INVALID,
)
SOURCE_KIND_LABELS = dict(MOVEMENT_SOURCE_CHOICES)


def _dollars(cents):
    """Exact two-decimal dollars for one signed integer-cent amount."""
    cents = int(cents)
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}{cents // 100}.{cents % 100:02d}"


def _balance_noun(account):
    return ("amount owed" if account.account_type == ACCOUNT_TYPE_CREDIT_CARD
            else "funds held")


def _delta_note(preview, account):
    """What confirming this preview would do to this account's own balance."""
    noun = _balance_noun(account)
    return (
        f"Confirming this preview would create "
        f"{preview.proposed_new_movement_count} canonical movement(s) with a "
        f"signed total of ${_dollars(preview.proposed_new_movement_total_cents)} "
        f"for '{account.name}'. These amounts are the account's own balance "
        f"direction: a positive amount means its {noun} increased, a negative "
        "amount means it decreased. Replays, trusted-id matches and rows left "
        "pending add no movement and no balance change, and nothing here is "
        "posted to the ledger or added to a cash-basis report.")


def _count_rows(preview):
    """Every disposition this preview produced, with its owner-facing label."""
    return [
        {
            "disposition": name,
            "label": DISPOSITION_LABELS.get(name, name),
            "count": preview.counts[name],
        }
        for name in statement_register.DISPOSITIONS
        if preview.counts.get(name)
    ]


# --- the signed preview context ------------------------------------------------
#
# It binds exactly what a confirmation is allowed to mean: the import, the
# account, the exact preview signature the owner reviewed, the request UUID
# that makes a retry one confirmation rather than two, the reviewed namespace,
# and the actor who reviewed it.


def _issue_token(preview, account, actor, *, request_uuid=None):
    payload = {
        "v": 1,
        "import_id": preview.import_id,
        "account_id": account.pk,
        "actor": actor,
        "request_uuid": str(request_uuid or uuid.uuid4()),
        "namespace": preview.trusted_namespace,
        "signature": preview.signature,
    }
    return signing.dumps(payload, salt=PREVIEW_SIGNER_SALT)


def _read_token(submitted):
    """Return ``(payload, refusal_message)`` for a submitted token."""
    if not submitted:
        return None, ("No reviewed preview was attached to this action: press "
                      "Preview (reads only) and confirm the plan it shows.")
    try:
        payload = signing.loads(submitted, salt=PREVIEW_SIGNER_SALT,
                                max_age=PREVIEW_MAX_AGE_SECONDS)
    except signing.SignatureExpired:
        return None, ("That reviewed preview has expired. Nothing was "
                      "registered: review the current preview and confirm that one.")
    except (signing.BadSignature, ValueError, TypeError):
        return None, ("That confirmation token is not a preview this app signed "
                      "for a register review. Nothing was registered.")
    if (not isinstance(payload, dict) or payload.get("v") != 1
            or not isinstance(payload.get("signature"), str)
            or len(payload["signature"]) != SIGNATURE_LENGTH
            or not isinstance(payload.get("request_uuid"), str)
            or not isinstance(payload.get("actor"), str)):
        return None, ("That confirmation token is incomplete or was not issued "
                      "by the register review page. Nothing was registered.")
    return payload, None


#: The two writes this page can make, in the words the owner is answering for.
SUBJECT_WORDS = {
    ACTION_CONFIRM: {"verb": "confirm", "done": "confirmed", "gerund": "Confirming"},
    ACTION_SELECT: {"verb": "settle", "done": "settled", "gerund": "Choosing"},
}


def _token_mismatch(payload, statement_import, account, actor, namespace,
                    acknowledged, subject) -> str | None:
    """Why a submitted signed preview context cannot authorize this action.

    The same checks guard both writes this page can make: a token issued for
    another import or another account, one issued for a different signed-in
    owner, a submission whose namespace is not the namespace the plan was signed
    under, or a trusted namespace whose reliability acknowledgment the submission
    does not carry. Only the verb changes between confirming and settling a
    mapping; the checks themselves are the same.
    """
    words = SUBJECT_WORDS[subject]
    if (payload.get("import_id") != statement_import.pk
            or payload.get("account_id") != account.pk):
        return (f"That reviewed preview belongs to a different statement import "
                f"or account, so it cannot {words['verb']} this one. Nothing was "
                "registered.")
    if payload.get("actor") != actor:
        return ("That reviewed preview was issued for a different signed-in owner. "
                "Nothing was registered.")
    signed_namespace = payload.get("namespace")
    if signed_namespace != namespace:
        return ("The namespace submitted does not match the namespace the "
                "previewed plan was signed under: a plan reviewed with untrusted "
                f"ids cannot be {words['done']} under a trusted one, or the other "
                "way round. Nothing was registered.")
    if signed_namespace and not acknowledged:
        return (f"{words['gerund']} under the trusted id namespace "
                f"{signed_namespace!r} needs this submission to carry the "
                "reliability acknowledgment that it names a stable id namespace "
                "for this account. Nothing was registered.")
    return None


# --- reading one preview -------------------------------------------------------


def _read_preview(statement_import, namespace):
    """Read one preview. Returns ``(preview, namespace_used, refusal)``.

    A malformed namespace is refused and the untrusted preview is read in its
    place, because 'no reviewed namespace' is always a valid reading. Any other
    preview refusal (a missing import, an account that cannot have a register)
    is returned as a message: nothing was written either way.
    """
    try:
        return (statement_register.preview_register_import(
            statement_import.pk, trusted_namespace=namespace), namespace, None)
    except statement_register.RegisterNamespaceError as exc:
        try:
            return (statement_register.preview_register_import(
                statement_import.pk), None, str(exc))
        except statement_register.RegisterPreviewError as inner:
            return None, None, str(inner)
    except statement_register.RegisterPreviewError as exc:
        return None, None, str(exc)


def _namespace_from_request(request, source):
    """The optional reviewed namespace, and whether it was acknowledged.

    Supplying a namespace is only meaningful together with the reliability
    acknowledgment; without it the namespace is not applied at all and every
    external id stays untrusted, which is the default reading.
    """
    text = (source.get("namespace") or "").strip()
    acknowledged = (source.get("namespace_ack") or "").strip().lower() in {
        "1", "on", "true", "yes"}
    return (text or None), acknowledged


def _namespace_notice(namespace, account) -> str:
    """Why a typed namespace is not being applied."""
    return (f"External ids stay untrusted until you acknowledge that "
            f"{namespace!r} names a verified or owner-asserted stable id "
            f"namespace for {account.name}. The plan below is the untrusted "
            "reading.")


# --- the review page -----------------------------------------------------------


@login_required
def statement_register_review(request, pk):
    """One staged import's register plan, and the owner's decisions on it.

    GET and ``action=review`` read only. Only ``action=confirm`` can write,
    and only through ``confirm_register_import`` on a valid signed context.
    """
    statement_import = get_object_or_404(
        StatementImport.objects.select_related("profile", "profile__account"),
        pk=pk)
    account = statement_import.profile.account

    if request.method == "POST":
        return _handle_review_post(request, statement_import, account)

    namespace, acknowledged = _namespace_from_request(request, request.GET)
    if namespace and not acknowledged:
        # A namespace without the reliability acknowledgment is not applied at
        # all: what is shown is the untrusted reading, and it says so.
        preview, used, refusal = _read_preview(statement_import, None)
        if preview is None:
            messages.error(request, f"{refusal} No register plan was shown, and "
                                    "nothing was written.")
            return redirect("statement_register_review", pk=statement_import.pk)
        return _render_after_read(
            request, statement_import, account, preview, used, acknowledged,
            _namespace_notice(namespace, account), typed_namespace=namespace)
    preview, used_namespace, refusal = _read_preview(statement_import, namespace)
    if preview is None:
        messages.error(request, f"{refusal} No register plan was shown, and "
                               "nothing was written.")
        return redirect("statement_import_detail", pk=statement_import.pk)
    return _render_review(
        request, statement_import, account, preview,
        token=_issue_token(preview, account, request.user.get_username()),
        namespace=used_namespace, acknowledged=acknowledged,
        page=request.GET.get("page"),
        notice=refusal if namespace and used_namespace is None else None)


def _handle_review_post(request, statement_import, account):
    action = request.POST.get("action")
    actor = request.user.get_username()
    namespace, acknowledged = _namespace_from_request(request, request.POST)

    if action == ACTION_REVIEW:
        # Read-only re-preview: the owner can look at the same file under a
        # reviewed namespace before deciding anything, and a namespace without
        # the acknowledgment is simply not applied.
        if namespace and not acknowledged:
            preview, used, refusal = _read_preview(statement_import, None)
            return _render_after_read(request, statement_import, account,
                                      preview, used, acknowledged,
                                      _namespace_notice(namespace, account),
                                      typed_namespace=namespace)
        preview, used, refusal = _read_preview(statement_import, namespace)
        if preview is None:
            messages.error(request, f"{refusal} No register plan was shown, and "
                                    "nothing was written.")
            return redirect("statement_register_review", pk=statement_import.pk)
        return _render_after_read(request, statement_import, account, preview,
                                  used, acknowledged,
                                  refusal if namespace and used is None else None)

    if action not in (ACTION_CONFIRM, ACTION_SELECT):
        messages.error(
            request,
            "Choose “Preview with this namespace (reads only)”, “Confirm "
            "these decisions”, or “Use this mapping for these exact bytes”. "
            "Nothing was registered.")
        return redirect("statement_register_review", pk=statement_import.pk)

    submitted = (request.POST.get("preview_token") or "").strip()
    payload, refusal = _read_token(submitted)
    if payload is None:
        messages.error(request, refusal)
        return redirect("statement_register_review", pk=statement_import.pk)
    signed_namespace = payload.get("namespace")
    mismatch = _token_mismatch(
        payload, statement_import, account, actor, namespace, acknowledged,
        subject=action)
    if mismatch is not None:
        messages.error(request, mismatch)
        return redirect("statement_register_review", pk=statement_import.pk)

    if action == ACTION_SELECT:
        return _handle_interpretation_choice(
            request, statement_import, account, actor, payload, signed_namespace,
            submitted)

    try:
        resolutions = _collect_resolutions(request)
    except RegisterReviewResolutionError as exc:
        # An unrecognized row action is refused here, before the confirmation
        # service is ever asked to write anything.
        return _rerender_after_refusal(
            request, statement_import, account, payload, submitted,
            f"{exc} Nothing was registered.")
    try:
        result = statement_register_confirmation.confirm_register_import(
            statement_import.pk,
            request_id=payload["request_uuid"],
            actor=actor,
            expected_signature=payload["signature"],
            trusted_namespace=signed_namespace,
            resolutions=resolutions)
    except statement_register_confirmation.RegisterConfirmationResolutionError as exc:
        # Nothing was written: the submitted signed context is kept when it
        # still matches the current preview, so the owner can fix the reason or
        # the candidate and confirm the same reviewed plan again.
        return _rerender_after_refusal(
            request, statement_import, account, payload, submitted,
            f"{exc} Nothing was registered.")
    except statement_register_confirmation.RegisterConfirmationStalePreview as exc:
        # The register moved under this plan: the reviewed plan is gone, so the
        # owner must review the fresh preview instead of re-confirming the old one.
        messages.error(request, f"{exc} The fresh preview is shown below.")
        return redirect("statement_register_review", pk=statement_import.pk)
    except statement_register_confirmation.RegisterConfirmationReplayConflict as exc:
        messages.error(
            request,
            f"{exc} The confirmation that already stands for that request id is "
            "recorded; review the current preview below.")
        return redirect("statement_register_review", pk=statement_import.pk)
    except statement_register_confirmation.RegisterConfirmationRace as exc:
        # A busy register refused the whole unit: nothing was written, so the
        # same signed request may be confirmed again — while it still matches.
        return _rerender_after_refusal(
            request, statement_import, account, payload, submitted,
            f"{exc} Your reviewed plan is preserved below while it still "
            "matches the register.")
    except statement_register_confirmation.RegisterConfirmationRequestError as exc:
        messages.error(request, f"{exc} Nothing was registered.")
        return redirect("statement_register_review", pk=statement_import.pk)

    if result.replayed:
        messages.success(
            request,
            f"This exact confirmation was already recorded once (receipt "
            f"{result.receipt_id}): it created {result.new_movement_count} "
            f"movement(s) and added {result.counts.get('sources_added', 0)} "
            "provenance link(s), and nothing was applied a second time.")
    else:
        messages.success(
            request,
            f"Confirmed for '{account.name}': {result.new_movement_count} new "
            f"movement(s) with a signed total of "
            f"${_dollars(result.new_movement_total_cents)}, "
            f"{result.counts.get('sources_added', 0)} provenance link(s) added "
            f"to movements this register already held, and "
            f"{result.counts.get('untouched', 0)} row(s) left untouched. "
            "Nothing was posted to the ledger, classified, or reconciled.")
    return redirect("statement_register_review", pk=statement_import.pk)


def _handle_interpretation_choice(request, statement_import, account, actor,
                                  payload, signed_namespace, submitted_token):
    """The owner settled two conflicting mappings for these exact bytes.

    The choice is the mapping *this page reviews*: the submitted mapping id must
    be this import's own mapping version, so a forged form cannot ask the service
    to settle the bytes to some other profile. Everything else — is there a real
    conflict, is this mapping an effective reading of these bytes, are these bytes
    already registered under another reading, is the reviewed plan still current —
    is decided by ``statement_register_interpretation`` before it writes, and what
    it writes is one append-only decision row and nothing else.
    """
    reason = (request.POST.get("interpretation_reason") or "").strip()
    if not reason:
        messages.error(
            request,
            "Settling two conflicting mappings needs your reason in your own "
            "words: which mapping reads these bytes, and why. Nothing was "
            "recorded.")
        return redirect("statement_register_review", pk=statement_import.pk)
    chosen = (request.POST.get("chosen_profile") or "").strip()
    if chosen != str(statement_import.profile_id):
        messages.error(
            request,
            "The mapping this submission names is not the mapping this page "
            f"reviews (this import reads under version {statement_import.profile_id}). "
            "Use the review page of the import whose mapping you mean. Nothing "
            "was recorded.")
        return redirect("statement_register_review", pk=statement_import.pk)

    try:
        result = statement_register_interpretation.select_import_interpretation(
            statement_import.pk,
            profile_id=statement_import.profile_id,
            actor=actor,
            reason=reason,
            expected_signature=payload["signature"],
            trusted_namespace=signed_namespace)
    except statement_register_interpretation.InterpretationStalePreview as exc:
        messages.error(request, f"{exc} The fresh preview is shown below.")
        return redirect("statement_register_review", pk=statement_import.pk)
    except statement_register_interpretation.InterpretationDecisionRequestError as exc:
        messages.error(request, f"{exc} Nothing was recorded.")
        return redirect("statement_register_review", pk=statement_import.pk)
    except statement_register_interpretation.InterpretationDecisionError as exc:
        # Nothing was written. The reviewed plan is kept only while it still
        # matches the register, exactly as a refused confirmation keeps it.
        return _rerender_after_refusal(
            request, statement_import, account, payload, submitted_token,
            f"{exc} Nothing was recorded.")

    if result.replayed:
        messages.success(
            request,
            f"These bytes were already settled once (decision {result.decision_id}) "
            f"to mapping {result.mapping_hash[:12]} (version {result.profile_id}): "
            "the recorded decision stands and nothing was recorded a second time.")
    else:
        messages.success(
            request,
            f"Settled for '{account.name}': these {result.byte_length} bytes "
            f"(sha256 {result.file_sha256[:12]}…) are read under mapping "
            f"{result.mapping_hash[:12]} (version {result.profile_id}). Decision "
            f"{result.decision_id} records your reason, by {result.actor}. "
            f"Imports {list(result.held_import_ids)} keep their rows visible in "
            "Needs Review as the rejected reading. No movement, provenance link "
            "or ledger posting was created.")
    return redirect("statement_register_review", pk=statement_import.pk)


def _interpretation_context(statement_import, account):
    """What this page can say about how these exact bytes are being read.

    Shown only when there is something to say: two or more effective mappings
    claim these bytes, or the owner has already settled them. Readings that could
    not parse the file are listed as what they are — recorded, not effective — so
    they are visible but can never be chosen or contaminate a valid import.
    """
    readings = statement_register.conflicting_interpretations(statement_import)
    settled = StatementInterpretationDecision.objects.filter(
        account_id=account.pk,
        file_sha256=statement_import.file_sha256,
        byte_length=statement_import.byte_length).select_related("profile").first()
    effective_profiles = {entry["profile"].pk for entry in readings if entry["effective"]}
    if settled is None and len(effective_profiles) < 2:
        return None

    registered = {}
    for movement in StatementMovement.objects.filter(
            account_id=account.pk,
            original_row__statement_import_id__in=[entry["import"].pk
                                                   for entry in readings]):
        import_id = movement.original_row.statement_import_id
        registered[import_id] = registered.get(import_id, 0) + 1

    rows = []
    for entry in readings:
        entry_import = entry["import"]
        rows.append({
            "import_id": entry_import.pk,
            "filename": entry_import.original_filename,
            "profile_id": entry["profile"].pk,
            "mapping_hash": entry["profile"].mapping_hash,
            "valid_rows": entry["valid_rows"],
            "staged_rows": entry["staged_rows"],
            "file_errors": bool(entry_import.file_errors),
            "effective": entry["effective"],
            "is_current": entry_import.pk == statement_import.pk,
            "is_selected": settled is not None and entry["profile"].pk == settled.profile_id,
            "registered_movements": registered.get(entry_import.pk, 0),
        })
    return {
        "rows": rows,
        "conflicting": len(effective_profiles) >= 2,
        "settled": settled,
        "settled_mapping": (settled.mapping_hash[:12] if settled is not None else ""),
        "can_choose": (settled is None and len(effective_profiles) >= 2
                       and bool(statement_import.file_sha256)),
    }


def _render_after_read(request, statement_import, account, preview, namespace,
                       acknowledged, notice, typed_namespace=None):
    """Render a read-only preview page (nothing was written)."""
    if preview is None:
        messages.error(request, f"{notice} No register plan was shown, and "
                                "nothing was written.")
        return redirect("statement_register_review", pk=statement_import.pk)
    return _render_review(
        request, statement_import, account, preview,
        token=_issue_token(preview, account, request.user.get_username()),
        namespace=namespace, acknowledged=acknowledged,
        page=request.POST.get("page"), notice=notice,
        typed_namespace=typed_namespace)


def _rerender_after_refusal(request, statement_import, account, payload,
                            submitted_token, message):
    """Re-render after a refusal that wrote nothing.

    The submitted signed context (same request UUID, same preview signature) is
    kept only while a freshly read preview still matches it. Otherwise the owner
    is sent to a fresh preview, because a plan that no longer describes the
    register must not be confirmed.
    """
    preview, used, refusal = _read_preview(
        statement_import, payload.get("namespace"))
    if preview is None:
        messages.error(request, f"{message} {refusal}")
        return redirect("statement_register_review", pk=statement_import.pk)
    if preview.signature != payload.get("signature"):
        messages.error(
            request,
            f"{message} The plan you reviewed no longer matches the register, so "
            "it cannot be confirmed again: review the fresh preview and confirm "
            "that one.")
        return redirect("statement_register_review", pk=statement_import.pk)
    messages.error(request, message)
    return _render_review(
        request, statement_import, account, preview,
        token=submitted_token, namespace=used,
        acknowledged=True, page=request.POST.get("page"),
        submitted=request.POST)


def _collect_resolutions(request) -> dict:
    """The owner's explicit overlap decisions, keyed by preview decision id.

    Only the fields this page offers are read; nothing is invented here. Whether
    a decision id exists in the preview being confirmed, whether it accepts a
    resolution, and whether the named movement was offered as a candidate is the
    service's decision, and it refuses before writing.
    """
    resolutions: dict = {}
    for key, value in request.POST.items():
        if not key.startswith("action_"):
            continue
        decision_id = key[len("action_"):]
        action = (value or "").strip()
        if action == ACTION_LEAVE_PENDING:
            continue
        if action not in ROW_ACTIONS:
            # An action this page never offers is refused here, before anything
            # is handed to the confirmation service: it must never fall through
            # to a default disposition such as "new movement".
            raise RegisterReviewResolutionError(
                f"Row {decision_id} was submitted with the action "
                f"{action!r}, which this page does not offer.")
        if action == ACTION_LINK_DUPLICATE:
            movement_id = _candidate_choice(
                request.POST.get(f"movement_{decision_id}"))
        else:  # ACTION_CONFIRM_DISTINCT
            movement_id = None
        resolutions[decision_id] = {
            "action": (statement_register_confirmation.ACTION_LINK_DUPLICATE
                       if action == ACTION_LINK_DUPLICATE else
                       statement_register_confirmation.ACTION_NEW_MOVEMENT),
            "movement_id": movement_id,
            "reason": (request.POST.get(f"reason_{decision_id}") or "").strip(),
        }
    return resolutions


def _candidate_choice(raw):
    """A candidate movement id as an int, or a number that is never one."""
    text = (raw or "").strip()
    try:
        return int(text)
    except (TypeError, ValueError):
        return -1


def _candidate_details(preview, account):
    """Candidate movements a decision was made against, account-scoped only.

    A candidate id that is not a movement of this account is never presented as
    a selectable candidate: it is shown as what it is, and the service refuses
    it.
    """
    wanted = {movement_id
              for decision in preview.decisions
              for movement_id in decision.candidate_movement_ids}
    if not wanted:
        return {}
    details = {}
    movements = (StatementMovement.objects
                 .filter(pk__in=wanted, account_id=account.pk)
                 .select_related("original_row",
                                 "original_row__statement_import")
                 .annotate(source_count=Count("sources")))
    for movement in movements:
        origin = movement.original_row.statement_import
        details[movement.pk] = {
            "movement_id": movement.pk,
            "statement_date": movement.statement_date,
            "amount": _dollars(movement.amount_cents),
            "amount_cents": movement.amount_cents,
            "description": movement.description or "",
            "external_id": movement.external_id or "",
            "source_count": movement.source_count,
            "origin_import_id": origin.pk,
            "origin_filename": origin.original_filename,
            "origin_ordinal": movement.original_row.ordinal,
            "not_this_account": False,
        }
    return details


def _row_context(decision, candidates, trusted, submitted):
    listed = []
    for movement_id in decision.candidate_movement_ids:
        detail = candidates.get(movement_id)
        if detail is None:
            detail = {"movement_id": movement_id, "not_this_account": True}
        listed.append(detail)
    submitted = submitted or {}
    decision_key = f"decision_{decision.decision_id}"
    return {
        "ordinal": decision.ordinal,
        "decision_id": decision.decision_id,
        "decision_field": decision_key,
        "disposition": decision.disposition,
        "disposition_label": DISPOSITION_LABELS.get(
            decision.disposition, decision.disposition),
        "reason": decision.reason,
        "reason_code": decision.reason_code,
        "date": decision.statement_date,
        "amount": (None if decision.amount_cents is None
                   else _dollars(decision.amount_cents)),
        "amount_cents": decision.amount_cents,
        "description": decision.description or "",
        "external_id": decision.external_id or "",
        "id_trusted": bool(trusted and decision.external_id),
        "row_errors": list(decision.row_errors),
        "candidates": listed,
        "accepts_resolution": (
            decision.disposition == statement_register.DISPOSITION_OVERLAP),
        "creates_movement": decision.creates_movement,
        "submitted_action": submitted.get(f"action_{decision.decision_id}") or "",
        "submitted_movement": submitted.get(
            f"movement_{decision.decision_id}") or "",
        "submitted_reason": submitted.get(f"reason_{decision.decision_id}") or "",
    }


def _render_review(request, statement_import, account, preview, *, token,
                   namespace, acknowledged, page=None, notice=None,
                   submitted=None, typed_namespace=None):
    candidates = _candidate_details(preview, account)
    trusted = bool(namespace)
    page_obj = Paginator(list(preview.decisions), DECISIONS_PER_PAGE).get_page(page)
    rows = [_row_context(decision, candidates, trusted, submitted)
            for decision in page_obj]
    pending_total = sum(preview.counts.get(name, 0)
                        for name in PENDING_DISPOSITIONS)
    context = {
        "import": statement_import,
        "account": account,
        "balance_noun": _balance_noun(account),
        "preview": preview,
        "count_rows": _count_rows(preview),
        "delta_note": _delta_note(preview, account),
        "pending_total": pending_total,
        "rows": rows,
        "page_obj": page_obj,
        "total_decisions": len(preview.decisions),
        "preview_token": token,
        "namespace": namespace or "",
        "typed_namespace": (typed_namespace if typed_namespace is not None
                            else namespace or ""),
        "acknowledged": acknowledged,
        "trusted": trusted,
        "notice": notice,
        "interpretation": _interpretation_context(statement_import, account),
        "query_suffix": (f"&{urlencode({'namespace': namespace})}&namespace_ack=1"
                         if namespace else ""),
    }
    return render(request, "core/statement_register_review.html", context)


# --- the account register page -------------------------------------------------


@login_required
def account_register(request, account_pk):
    """What one account's register already holds. GET reads only."""
    account = get_object_or_404(FinancialAccount, pk=account_pk)
    noun = _balance_noun(account)

    totals = StatementMovement.objects.filter(account_id=account.pk).aggregate(
        movement_count=Count("id"), movement_total_cents=Sum("amount_cents"))
    movements = (StatementMovement.objects
                 .filter(account_id=account.pk)
                 .select_related("original_row",
                                 "original_row__statement_import")
                 .annotate(source_count=Count("sources"))
                 .order_by("statement_date", "id"))
    parsed_filter = report_links.parse_id_list(request, "movement_ids")
    return_url = report_links.safe_return_url(request)
    if parsed_filter["active"]:
        if parsed_filter["ids"]:
            movements = movements.filter(pk__in=parsed_filter["ids"])
        else:
            movements = movements.none()
        existing_ids = set(movements.values_list("pk", flat=True))
        missing_ids = [value for value in parsed_filter["ids"]
                       if value not in existing_ids]
    else:
        existing_ids = []
        missing_ids = []
    filter_state = report_links.filter_context(
        param="movement_ids", parsed=parsed_filter,
        matched_ids=existing_ids, missing_ids=missing_ids,
        return_url=return_url, total_count=totals["movement_count"] or 0)
    page_obj = Paginator(list(movements), MOVEMENTS_PER_PAGE).get_page(
        request.GET.get("page"))
    movement_rows = [
        {
            "movement_id": movement.pk,
            "date": movement.statement_date,
            "amount": _dollars(movement.amount_cents),
            "amount_cents": movement.amount_cents,
            "currency": movement.currency,
            "description": movement.description or "",
            "external_id": movement.external_id or "",
            "external_namespace": movement.external_namespace or "",
            "source_count": movement.source_count,
            "import_id": movement.original_row.statement_import_id,
            "filename": movement.original_row.statement_import.original_filename,
            "ordinal": movement.original_row.ordinal,
        }
        for movement in page_obj
    ]

    pending_rows = StatementImportRow.objects.filter(
        statement_import__profile__account_id=account.pk,
        movement__isnull=True, movement_source__isnull=True)
    pending_total = pending_rows.count()
    pending_imports = [
        {
            "import_id": entry["statement_import_id"],
            "filename": entry["statement_import__original_filename"],
            "pending": entry["pending"],
        }
        for entry in pending_rows
        .values("statement_import_id", "statement_import__original_filename")
        .annotate(pending=Count("id"))
        .order_by("-statement_import_id")[:PENDING_IMPORTS_SHOWN]
    ]
    receipt_total = StatementRegisterConfirmation.objects.filter(
        account_id=account.pk).count()
    recent_receipts = [
        {
            "receipt_id": receipt.pk,
            "actor": receipt.actor,
            "created_at": receipt.created_at,
            "import_id": receipt.statement_import_id,
            "namespace": receipt.trusted_namespace or "",
            "new_movements": (receipt.outcome or {}).get("movement_count", 0),
        }
        for receipt in StatementRegisterConfirmation.objects.filter(
            account_id=account.pk).select_related("statement_import")
        .order_by("-created_at")[:RECENT_RECEIPTS_SHOWN]
    ]

    return render(request, "core/statement_register_account.html", {
        "account": account,
        "balance_noun": noun,
        "movement_count": totals["movement_count"] or 0,
        "movement_total": _dollars(totals["movement_total_cents"] or 0),
        "movements": movement_rows,
        "page_obj": page_obj,
        "pending_total": pending_total,
        "pending_imports": pending_imports,
        "pending_truncated": len(pending_imports) >= PENDING_IMPORTS_SHOWN,
        "receipt_total": receipt_total,
        "recent_receipts": recent_receipts,
        "filter_state": filter_state,
    })
