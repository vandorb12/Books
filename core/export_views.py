"""M7-004 authenticated export pages: preview the exact archive, then download it.

Controlling contracts: ``M7_004_TICKET.md`` (preview the exact attachment
selection; preselect business evidence; separate opt-in personal-register
export; "a change after approval requires fresh approval"), ``M7_ROADMAP.md``
§Resolve before the affected slice starts — the accepted M7-004 evidence default
("Show the owner the exact selection before download and let them deselect
attachments. List withheld, missing and changed evidence separately") — and
``V1_PORTABILITY.md`` item 5 ("The owner reviews inclusion because the package
can contain private financial data") with its read-only guardrail.

The flow is the accepted M6/M7 preview→confirm discipline, applied to a download
instead of a posting:

1. ``GET /export/archive`` builds the export over the shared M7-001 report
   request and shows the *whole* selection: every record file with its hash,
   every attachment candidate with its integrity status, and every withheld,
   missing or changed file with its reason. The page is signed with a token
   carrying the ``selection_digest`` of exactly that state.
2. ``POST /export/archive/preview`` re-renders the preview after the owner
   deselects attachments. Deselecting is a *preview* action: it issues a new
   token bound to the new selection. A decision that tries to force a withheld,
   missing or changed file into the package is refused, because the accepted rule
   is what may be removed, not what may be forced in.
3. ``POST /export/archive/download`` is the only step that produces bytes. It
   rebuilds the same report request — the same window, the same account scope,
   and the same generation instant the preview used, carried in the signed token
   — then reassembles the archive from the books *now* and compares it with the
   digest that token carries. A changed selection, a changed source file, a
   changed window, or a changed book fact is refused with "preview again": the
   archive is never built from an approval that no longer matches the books. An
   explicit acknowledgement is required whenever the preview disclosed a
   withheld, missing or changed file.

Nothing here writes: no model is created or updated, no posting, review,
reconciliation or coverage state changes, and the only bytes produced are the
returned ZIP. Every page is ``@login_required``; both POSTs are CSRF-gated by
Django.
"""

from __future__ import annotations

import io
import uuid
from datetime import date, datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.http import FileResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from . import export_archive as archive
from . import export_evidence as evidence
from .report_scope import ReportScopeError, build_report_request
from .report_views import _scope_form_values, month_index_window

PREVIEW_SIGNER_SALT = "core.export_views.m7-004"
PREVIEW_MAX_AGE_SECONDS = 15 * 60
ACTION_PREVIEW = "m7-004-export-preview"
TOKEN_VERSION = 1

#: One radio pair per attachment: ``attachment-<attachment id>`` with value
#  ``include`` or ``exclude``. A radio group always submits, so an absent field
#  is never silently read as a deselection.
DECISION_FIELD_PREFIX = "attachment-"
DECISION_INCLUDE = "include"
DECISION_EXCLUDE = "exclude"
ACKNOWLEDGE_FIELD = "acknowledge_omissions"

#: The scope the preview was built over travels in the form as hidden fields, so
#  a download cannot be approved for one window and executed over another.
SCOPE_FIELDS = ("start", "end", "as_of")


@login_required
@require_GET
def export_archive(request):
    """The export preview: the exact package, before any bytes are produced."""
    package = _requested_package(request, request.GET)
    return _render_preview(
        request, _preview_from(request, request.GET, package, decisions=None),
        package)


@login_required
@require_POST
def export_archive_preview(request):
    """Re-preview after the owner changes the attachment selection.

    The new preview is the state the next approval can bind to; the previous
    token is not carried over, because it named the previous selection.
    """
    package = _requested_package(request, request.POST)
    try:
        decisions = _decisions_from(request.POST)
    except archive.ExportArchiveInputError as exc:
        messages.error(request, str(exc))
        decisions = {}
    if not decisions:
        return _render_preview(
            request, _preview_from(request, request.POST, package,
                                   decisions=None), package)
    try:
        preview = _preview(_report_request_from(request.POST), package,
                           decisions=decisions)
    except (evidence.ExportEvidenceError, archive.ExportArchiveError) as exc:
        messages.error(request, str(exc))
        preview = _preview_from(request, request.POST, package, decisions=None)
    return _render_preview(request, preview, package)


@login_required
@require_POST
def export_archive_download(request):
    """Download the approved archive, or refuse because it is no longer approved."""
    package = _requested_package(request, request.POST)
    token = _read_token(request, package)
    if token is None:
        messages.error(
            request,
            "That export approval is not valid: it is not your own preview of "
            f"this package, signed within {max(1, PREVIEW_MAX_AGE_SECONDS // 60)} "
            "minutes. Nothing was exported. Preview the export again.")
        return _render_preview(request, _preview_from(request, request.POST, package,
                                                      decisions=None), package)

    # The download rebuilds the *previewed* request: same scope params, and the
    # generation instant the preview used. Without the pinned instant the scope
    # echo — and therefore the digest the owner approved — could not match.
    try:
        report_request = _report_request_from(
            request.POST, generation_time=_instant_from_token(token["generation_time"]),
            knowledge_as_of=_instant_from_token(token["knowledge_as_of"]))
    except archive.ExportArchiveInputError as exc:
        messages.error(request, str(exc))
        return _render_preview(request, _preview_from(request, request.POST, package,
                                                      decisions=None), package)
    if report_request["economic_window"] != token["economic_window"]:
        messages.error(
            request,
            "That approval names a different date range than this form asks for: "
            "nothing was exported. Preview the export again and approve the "
            "range you want.")
        return _render_preview(request, _preview_from(request, request.POST, package,
                                                      decisions=None), package)

    try:
        decisions = _decisions_from(request.POST)
    except archive.ExportArchiveInputError as exc:
        messages.error(request, str(exc))
        return _render_preview(request, _preview_from(request, request.POST, package,
                                                      decisions=None), package)
    if token["omissions"] and not request.POST.get(ACKNOWLEDGE_FIELD):
        messages.error(
            request,
            "That preview disclosed omissions: a source file is missing, changed "
            "or unreadable. Confirm the acknowledgement to export the books as "
            "they stand, or fix the evidence and preview again. Nothing was "
            "exported.")
        return _render_preview(request, _preview(
            report_request, package, decisions=decisions), package)

    try:
        built = archive.build_export_archive(
            report_request, package=package, decisions=decisions,
            approval=_approval_facts(token, request))
    except archive.ExportApprovalError as exc:
        messages.error(request, str(exc))
        return _render_preview(request, _preview(
            report_request, package, decisions=decisions), package)
    except (evidence.ExportEvidenceError, archive.ExportArchiveInputError) as exc:
        messages.error(request, str(exc))
        return _render_preview(request, _preview_from(request, request.POST, package,
                                                      decisions=None), package)

    response = FileResponse(
        io.BytesIO(built["bytes"]), as_attachment=True, filename=built["filename"],
        content_type=built["content_type"])
    # The archive is a copy of recorded facts: a download is a read. The digest
    # the owner approved travels in a header, so these bytes can later be proved
    # to be the bytes that preview showed.
    response["X-Export-Selection-Digest"] = built["selection_digest"]
    manifest = built["manifest"]
    messages.success(
        request,
        f"Exported {built['filename']}: {manifest['file_count']} files "
        f"({manifest['counts_total']['csv_rows']} record rows plus "
        f"{manifest['approval']['included_attachment_count']} source-evidence "
        "files). The books were read only: nothing was posted, corrected, "
        "confirmed or reclassified.")
    return response


# --- preview and token ----------------------------------------------------------


def _preview(report_request, package, *, decisions):
    return archive.build_export_preview(
        report_request, package=package, decisions=decisions)


def _issue_token(preview: dict, actor: str) -> str:
    request = preview["request"]
    payload = {
        "v": TOKEN_VERSION,
        "action": ACTION_PREVIEW,
        "package": preview["package"],
        "actor": actor,
        "token_id": str(uuid.uuid4()),
        "issued_at": timezone.now().isoformat(),
        "selection_digest": preview["selection_digest"],
        "economic_window": request["economic_window"],
        "generation_time": request["generation_time"],
        "knowledge_as_of": request["knowledge_as_of"],
        "omissions": len(preview["integrity_omissions"]),
    }
    return signing.dumps(payload, salt=PREVIEW_SIGNER_SALT)


def _read_token(request, package: str) -> dict | None:
    """The signed preview this download is bound to, or ``None``.

    The token — never the submitted form — carries the approved selection
    digest, the approving actor, the window and the generation instant. A token
    that fails signing, has expired, names another package or another user, or
    is not this action is refused.
    """
    try:
        payload = signing.loads(
            request.POST.get("token") or "",
            salt=PREVIEW_SIGNER_SALT, max_age=PREVIEW_MAX_AGE_SECONDS)
    except signing.BadSignature:
        return None
    if (not isinstance(payload, dict) or payload.get("v") != TOKEN_VERSION
            or payload.get("action") != ACTION_PREVIEW
            or payload.get("package") != package
            or payload.get("actor") != request.user.get_username()
            or not payload.get("selection_digest")
            or not payload.get("generation_time")):
        return None
    return payload


def _approval_facts(token: dict, request) -> dict:
    return {
        "selection_digest": token["selection_digest"],
        "approved_by": token["actor"],
        "approved_at": token["issued_at"],
        "token_id": token["token_id"],
        "omissions_acknowledged": bool(request.POST.get(ACKNOWLEDGE_FIELD)),
    }


def _instant_from_token(value):
    """The token carries the preview's instants as ISO strings; the shared
    scope builder takes datetimes. Parsing here keeps the download's rebuild
    bound to the very instant the approved preview used."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise archive.ExportArchiveInputError(
            "that approval token does not carry a valid generation time: "
            "nothing was exported. Preview the export again.")


# --- request building -------------------------------------------------------------


def _requested_package(request, params) -> str:
    """The package the form asks for, or the business book after a reported
    refusal. The personal register is opt-in, so a malformed parameter must
    never reach it."""
    try:
        return _package_param(params)
    except archive.ExportArchiveInputError as exc:
        messages.error(request, str(exc))
        return evidence.PACKAGE_BUSINESS


def _preview_from(request, params, package: str, *, decisions):
    """Build a preview over the form's own scope. When the form's dates are
    unusable the export falls back to its own accepted default — the whole
    span of posted history through today (``month_index_window``) — never the
    Reports page's month-to-date default."""
    try:
        report_request = _report_request_from(params)
    except archive.ExportArchiveInputError as exc:
        messages.error(request, str(exc))
        start, end = month_index_window()
        report_request = build_report_request(start_date=start, end_date=end)
    return _preview(report_request, package, decisions=decisions)


def _package_param(params) -> str:
    """The package the owner asked for. The personal register is opt-in: it is
    only ever chosen explicitly, never inferred."""
    raw = (params.get("package") or "").strip()
    if not raw:
        return evidence.PACKAGE_BUSINESS
    if raw not in evidence.EXPORT_PACKAGES:
        raise archive.ExportArchiveInputError(
            f"export package {raw!r} is not contracted: the export offers the "
            f"{evidence.PACKAGE_BUSINESS} book and the separate opt-in "
            f"{evidence.PACKAGE_PERSONAL} register, never a third kind.")
    return raw


def _date_param(params, name: str):
    raw = (params.get(name) or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise archive.ExportArchiveInputError(
            f"“{raw}” is not a YYYY-MM-DD {name} date: the export was not "
            "built. Choose a valid date range and preview again.")


def _report_request_from(params, *, generation_time=None, knowledge_as_of=None):
    """Build the shared M7-001 report request from the form's scope fields.

    The export consumes exactly the scope the report pages use
    (``core.report_scope.build_report_request``), so explicit dates mean the
    archive and the reports the owner already accepted cannot disagree. With
    no dates the export keeps its own M7 default — the whole span of posted
    history through today (``month_index_window``) — and an unusable range
    falls back to that same span; the caller's approval check then refuses a
    download that does not match its own preview.
    """
    start = _date_param(params, "start")
    end = _date_param(params, "end")
    as_of = _date_param(params, "as_of")
    if as_of is not None and (start is not None or end is not None):
        raise archive.ExportArchiveInputError(
            "choose either an as-of date or a start/end range, not both: the "
            "export was not built.")
    if as_of is None and start is None and end is None:
        start, end = month_index_window()
    try:
        return build_report_request(
            start_date=start, end_date=end, as_of=as_of,
            generation_time=generation_time, knowledge_as_of=knowledge_as_of)
    except ReportScopeError as exc:
        raise archive.ExportArchiveInputError(str(exc))


def _decisions_from(params) -> dict:
    decisions: dict = {}
    for field, values in params.lists():
        if not field.startswith(DECISION_FIELD_PREFIX):
            continue
        attachment_id = field[len(DECISION_FIELD_PREFIX):]
        if not attachment_id:
            continue
        # A radio group submits one value; two values for one attachment id is a
        # malformed form, not a choice, and it is refused rather than guessed at.
        if len(values) != 1 or values[0] not in (DECISION_INCLUDE, DECISION_EXCLUDE):
            raise archive.ExportArchiveInputError(
                f"attachment choice {values!r} for {attachment_id} is not a "
                f"choice: the preview offers {DECISION_INCLUDE} or "
                f"{DECISION_EXCLUDE}.")
        decisions[attachment_id] = values[0] == DECISION_INCLUDE
    return decisions


# --- rendering ---------------------------------------------------------------------


def _render_preview(request, preview: dict, package: str):
    scope = _scope_form_values(preview["request"])
    context = {
        "preview": preview,
        "package": package,
        "packages": evidence.EXPORT_PACKAGES,
        "token": _issue_token(preview, request.user.get_username()),
        "scope_fields": {name: scope.get(name, "") for name in SCOPE_FIELDS},
        "window": preview["request"]["economic_window"],
        "accounts": preview["accounts"],
        "coverage": preview["coverage"],
        "cumulative": preview["cumulative_coverage"],
        "ledger": preview["ledger_summary"],
        "files": preview["files"],
        "evidence": preview["evidence"],
        "omissions": preview["omissions"],
        "integrity_omissions": preview["integrity_omissions"],
        "privacy": preview["privacy"],
        "claims": preview["claims"],
        "acknowledge_required": bool(preview["integrity_omissions"]),
        "decision_prefix": DECISION_FIELD_PREFIX,
        "decision_include": DECISION_INCLUDE,
        "decision_exclude": DECISION_EXCLUDE,
        "status_labels": evidence.STATUS_LABELS,
        "reason_labels": evidence.REASON_LABELS,
        "archive_version": archive.EXPORT_ARCHIVE_VERSION,
    }
    return render(request, "core/export_archive.html", context)
