"""M7-005 owner-facing adapter path: generate the target import set from an
*approved* canonical archive.

Controlling contracts: ``M7_005_TICKET.md`` (adapters are built from the canonical
archive; no duplicate revenue; no full-migration claim), ``V1_PORTABILITY.md``
("target files are adapters, not the archive's source of truth"; the guardrail that an
adapter must warn and refuse when target import semantics would double-count
cash-basis activity), and the accepted M7-004 approval flow in
``core.export_views`` whose preview-token discipline this page reuses rather than
reinvents.

What this path does
-------------------
One page, ``GET /export/adapters/``, and one action, ``POST /export/adapters/build/``.

* The page shows the **adapter contract** — the target columns, the account-mapping
  decisions the owner still has to make, the migration strategies this adapter refuses,
  the invoice/customer feasibility note, and the explicit list of what the package does
  *not* claim — next to the same export preview selection the owner already approves on
  ``/export/archive/``. It is signed with its own token, the same way the export page
  is signed, and it writes nothing.
* The build action is the only step that produces bytes. It requires that signed
  preview: the same scope, the same attachment decisions, the same generation instant,
  and the same acknowledgement when the preview disclosed omissions. It then runs
  ``core.export_archive.build_export_archive`` — the approved canonical archive, refused
  if the books changed after the preview — and hands those exact bytes to
  ``core.export_adapters.build_target_adapters``, which re-checks every member against
  the archive's own manifest before writing a target file.

What it cannot do
-----------------
There is no route here that builds adapters from unapproved books, from a hand-picked
CSV, or from a different date range than the one the preview showed. The personal
register package has no adapters at all (V1_PORTABILITY rule 6). A refused migration
strategy produces an error message and no bytes. Nothing on either step posts,
corrects, confirms or reclassifies anything: the books are read twice and written
only into the returned ZIP.
"""

from __future__ import annotations

import io
import uuid

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.http import FileResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from . import export_adapters as adapters
from . import export_archive as archive
from . import export_evidence as evidence
from . import export_views as export_flow

ADAPTER_SIGNER_SALT = "core.export_adapter_views.m7-005"
ADAPTER_MAX_AGE_SECONDS = 15 * 60
ACTION_PREVIEW = "m7-005-adapter-preview"
TOKEN_VERSION = 1

#: The strategy the form may ask for. The refused names are still read from the form
#: so the refusal is a stated decision the owner can see, not a hidden default.
STRATEGY_FIELD = "migration_strategy"
DEFAULT_STRATEGY = adapters.DEFAULT_MIGRATION_STRATEGY

#: Optional owner-stated target facts. They travel into the adapter manifest as
#: *reported* facts; the adapter's own claims stay false no matter what is typed here.
ENVIRONMENT_FIELDS = {"gnucash": "gnucash_version",
                      "quickbooks-online": "quickbooks_company"}


# --- the two steps -----------------------------------------------------------------


@login_required
@require_GET
def export_adapters(request):
    """The adapter contract, shown against the exact export selection it would be
    built from. Read-only: no archive bytes, no target file, no posting."""
    package = _business_package(request, request.GET)
    preview = export_flow._preview_from(request, request.GET, package, decisions=None)
    return _render(request, preview, package)


@login_required
@require_POST
def export_adapters_build(request):
    """Build the adapter package for the archive this preview approved, or refuse."""
    package = _business_package(request, request.POST)
    if _personal_requested(request.POST):
        return _render(request, export_flow._preview_from(request, request.POST, package,
                                                          decisions=None), package)
    token = _read_token(request)
    if token is None:
        messages.error(
            request,
            "That adapter approval is not valid: it is not your own signed preview of "
            f"the {evidence.PACKAGE_BUSINESS} book from within "
            f"{max(1, export_flow.PREVIEW_MAX_AGE_SECONDS // 60)} minutes. Adapters are "
            "generated only from an archive you approved, so nothing was built. Preview "
            "the adapters again.")
        return _render(request, export_flow._preview_from(request, request.POST, package,
                                                          decisions=None), package)
    if token["package"] != evidence.PACKAGE_BUSINESS:
        messages.error(
            request,
            "Adapters exist only for the business book. The opt-in personal-register "
            "export has no target adapters, because v1 personal finance stops at "
            "classification and balances (V1_PORTABILITY.md rule 6). Nothing was built.")
        return _render(request, export_flow._preview_from(request, request.POST, package,
                                                          decisions=None), package)

    # The build rebuilds the *previewed* request: same scope params, and the generation
    # instant the preview used, so the archive it builds is the one the digest covers.
    try:
        report_request = export_flow._report_request_from(
            request.POST,
            generation_time=export_flow._instant_from_token(token["generation_time"]),
            knowledge_as_of=export_flow._instant_from_token(token["knowledge_as_of"]))
    except archive.ExportArchiveInputError as exc:
        messages.error(request, str(exc))
        return _render(request, export_flow._preview_from(request, request.POST, package,
                                                          decisions=None), package)
    if report_request["economic_window"] != token["economic_window"]:
        messages.error(
            request,
            "That adapter approval names a different date range than this form asks "
            "for: nothing was built. Preview the adapters again and approve the range "
            "you want.")
        return _render(request, export_flow._preview_from(request, request.POST, package,
                                                          decisions=None), package)

    try:
        decisions = export_flow._decisions_from(request.POST)
    except archive.ExportArchiveInputError as exc:
        messages.error(request, str(exc))
        return _render(request, export_flow._preview_from(request, request.POST, package,
                                                          decisions=None), package)
    if token["omissions"] and not request.POST.get(export_flow.ACKNOWLEDGE_FIELD):
        messages.error(
            request,
            "That preview disclosed omissions: a source file is missing, changed or "
            "unreadable. Confirm the acknowledgement to build adapters from the books "
            "as they stand, or fix the evidence and preview again. Nothing was built.")
        return _render(request, _preview_with(request, report_request, package, decisions),
                       package)

    try:
        built = archive.build_export_archive(
            report_request, package=evidence.PACKAGE_BUSINESS, decisions=decisions,
            approval=_approval_facts(token, request))
    except archive.ExportApprovalError as exc:
        messages.error(request, str(exc) + " Nothing was built.")
        return _render(request, _preview_with(request, report_request, package, decisions),
                       package)
    except (evidence.ExportEvidenceError,
            archive.ExportArchiveInputError) as exc:
        messages.error(request, str(exc))
        return _render(request, export_flow._preview_from(request, request.POST, package,
                                                          decisions=None), package)

    strategy = (request.POST.get(STRATEGY_FIELD) or "").strip() or DEFAULT_STRATEGY
    try:
        package_bytes = adapters.build_target_adapters(
            built, migration_strategy=strategy,
            target_environment=_environment_from(request.POST))
    except adapters.AdapterMigrationError as exc:
        messages.error(request, str(exc))
        return _render(request, _preview_with(request, report_request, package, decisions),
                       package)
    except (adapters.AdapterInputError, adapters.AdapterLayoutError) as exc:
        messages.error(request, str(exc))
        return _render(request, _preview_with(request, report_request, package, decisions),
                       package)

    response = FileResponse(io.BytesIO(package_bytes["bytes"]), as_attachment=True,
                            filename=package_bytes["filename"],
                            content_type=package_bytes["content_type"])
    # The adapter package is bound to the archive it was built from: the digest the
    # owner approved travels in a header, so these target files can later be proved to
    # derive from that approved selection.
    response["X-Adapter-Version"] = package_bytes["version"]
    response["X-Adapter-Archive-Selection-Digest"] = built["selection_digest"]
    manifest = package_bytes["manifest"]
    totals = manifest["totals"]
    messages.success(
        request,
        f"Built {package_bytes['filename']} from the approved archive: "
        f"{manifest['file_count']} adapter files, {totals['entries']} journal entries "
        f"({totals['journal_lines']} lines, {totals['multi_split_entries']} multi-split). "
        "No invoice or customer file was emitted, and the books were read only: nothing "
        "was posted, corrected, confirmed or reclassified.")
    return response


# --- preview and token ---------------------------------------------------------------


def _preview_with(request, report_request, package: str, decisions):
    """Re-preview over the owner's own decisions, so a refusal shows the selection the
    next approval will actually cover."""
    return export_flow._preview(report_request, package, decisions=decisions)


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
    return signing.dumps(payload, salt=ADAPTER_SIGNER_SALT)


def _read_token(request) -> dict | None:
    """The signed adapter preview this build is bound to, or ``None``.

    The token — never the submitted form — carries the approved selection digest, the
    approving actor, the window and the generation instant. A token that fails signing,
    has expired, names another package, belongs to another user, or is not this action
    is refused.
    """
    try:
        payload = signing.loads(
            request.POST.get("token") or "",
            salt=ADAPTER_SIGNER_SALT, max_age=ADAPTER_MAX_AGE_SECONDS)
    except signing.BadSignature:
        return None
    if (not isinstance(payload, dict) or payload.get("v") != TOKEN_VERSION
            or payload.get("action") != ACTION_PREVIEW
            or payload.get("package") not in evidence.EXPORT_PACKAGES
            or payload.get("actor") != request.user.get_username()
            or not payload.get("selection_digest")
            or not payload.get("generation_time")):
        return None
    return payload


def _approval_facts(token: dict, request) -> dict:
    """The approval the archive build requires, carried by this page's own token."""
    return {
        "selection_digest": token["selection_digest"],
        "approved_by": token["actor"],
        "approved_at": token["issued_at"],
        "token_id": token["token_id"],
        "omissions_acknowledged": bool(request.POST.get(export_flow.ACKNOWLEDGE_FIELD)),
    }


# --- form reading ---------------------------------------------------------------------


def _business_package(request, params) -> str:
    """Adapters are a business-book step. A personal package parameter is reported,
    never followed."""
    raw = (params.get("package") or "").strip()
    if raw and raw != evidence.PACKAGE_BUSINESS:
        messages.error(
            request,
            f"export package {raw!r} has no target adapters: adapters are generated "
            f"from the {evidence.PACKAGE_BUSINESS} archive, and the opt-in "
            f"{evidence.PACKAGE_PERSONAL} register stays outside them "
            "(V1_PORTABILITY.md rule 6).")
        return evidence.PACKAGE_BUSINESS
    return evidence.PACKAGE_BUSINESS


def _personal_requested(params) -> bool:
    """True when the form explicitly asks for a package adapters do not exist for.
    An absent or malformed parameter is not a request for the personal register."""
    raw = (params.get("package") or "").strip()
    return bool(raw) and raw != evidence.PACKAGE_BUSINESS


def _environment_from(params) -> dict:
    """The target facts the owner states, kept as stated facts and nothing more."""
    environment: dict = {}
    for target, field in ENVIRONMENT_FIELDS.items():
        value = (params.get(field) or "").strip()
        if value:
            environment[target] = {"stated_by_owner": value}
    return environment


# --- rendering -------------------------------------------------------------------------


def _contract() -> dict:
    """The adapter contract, straight from ``core.export_adapters``: what the target
    files will look like, which strategies are refused, and what is never claimed."""
    return {
        "version": adapters.ADAPTER_VERSION,
        "source_review_date": adapters.SOURCE_REVIEW_DATE,
        "hierarchy_review_date": adapters.HIERARCHY_REVIEW_DATE,
        "sources": adapters.SOURCES,
        "gnucash_account_columns": list(adapters.GNUCASH_ACCOUNT_COLUMNS),
        "gnucash_transaction_columns": list(adapters.GNUCASH_TRANSACTION_COLUMNS),
        "gnucash_import_field_map": adapters.GNUCASH_IMPORT_FIELD_MAP,
        # The account-tree rule the build enforces, shown before the owner approves so the
        # refusal is something they can act on in the chart, not only an error after a build.
        "gnucash_account_type_rule": adapters.account_type_rule(),
        "qbo_account_columns": list(adapters.QBO_ACCOUNT_COLUMNS),
        "qbo_journal_columns": list(adapters.QBO_JOURNAL_COLUMNS),
        "members": [adapters.MEMBER_MANIFEST, adapters.MEMBER_README,
                    adapters.GNUCASH_ACCOUNTS_MEMBER, adapters.GNUCASH_TRANSACTIONS_MEMBER,
                    adapters.GNUCASH_ACCOUNT_MAP_MEMBER, adapters.QBO_ACCOUNTS_MEMBER,
                    adapters.QBO_JOURNALS_MEMBER, adapters.QBO_ACCOUNT_MAP_MEMBER,
                    adapters.MEMBER_RECEIPT_EXPOSURE, adapters.MEMBER_LIMITATIONS],
        "available_strategies": list(adapters.AVAILABLE_MIGRATION_STRATEGIES),
        "refused_strategies": adapters.REFUSED_MIGRATION_STRATEGIES,
        "claims": adapters.ADAPTER_CLAIMS,
        "invoice_fields": list(adapters.GNUCASH_INVOICE_FIELDS),
        "customer_fields": list(adapters.GNUCASH_CUSTOMER_FIELDS),
    }


def _render(request, preview: dict, package: str):
    scope = export_flow._scope_form_values(preview["request"])
    contract = _contract()
    return render(request, "core/export_adapters.html", {
        "preview": preview,
        "package": package,
        "contract": contract,
        "default_strategy": DEFAULT_STRATEGY,
        "strategy_field": STRATEGY_FIELD,
        # Plain names for the template: a dotted template lookup cannot contain a hyphen.
        "gnucash_field": ENVIRONMENT_FIELDS["gnucash"],
        "quickbooks_field": ENVIRONMENT_FIELDS["quickbooks-online"],
        "token": _issue_token(preview, request.user.get_username()),
        "scope_fields": {name: scope.get(name, "") for name in export_flow.SCOPE_FIELDS},
        "window": preview["request"]["economic_window"],
        "accounts": preview["accounts"],
        "coverage": preview["coverage"],
        "ledger": preview["ledger_summary"],
        "files": preview["files"],
        "evidence_rows": preview["evidence"],
        "omissions": preview["integrity_omissions"],
        "integrity_omissions": preview["integrity_omissions"],
        "acknowledge_required": bool(preview["integrity_omissions"]),
        "acknowledge_field": export_flow.ACKNOWLEDGE_FIELD,
        "decision_prefix": export_flow.DECISION_FIELD_PREFIX,
        "decision_include": export_flow.DECISION_INCLUDE,
        "decision_exclude": export_flow.DECISION_EXCLUDE,
        "archive_version": archive.EXPORT_ARCHIVE_VERSION,
    })
