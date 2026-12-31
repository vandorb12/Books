"""M7-004 portable business archive: the versioned UTF-8 CSV ZIP and its manifest.

Controlling contracts: ``M7_004_TICKET.md`` (a versioned UTF-8 CSV ZIP and
manifest with stable IDs, complete journal splits, opening/prior-period
representation, operational records, lineage and coverage; preview the exact
attachment selection; preselect business evidence; separate opt-in
personal-register export), ``V1_PORTABILITY.md`` §V1 deliverable and its six
minimum package contents (the export must be usable "without a running copy of
this app or knowledge of its database schema"), and ``M7_ROADMAP.md`` §Resolve
before the affected slice starts (the accepted evidence default and the accepted
privacy line for mixed-use statements).

What this module owns
---------------------
One canonical read of the books, assembled once and written twice: the preview
the owner reviews and the ZIP the owner approves are built from the *same*
assembly, so an approved archive can never contain facts the preview did not
show.

* the ledger facts come from ``core.report_ledger._ledger_facts`` — the same
  read every M7-002 report builds from — and the trial balance file comes from
  ``core.report_ledger.ledger_trial_balance``. Coverage comes from
  ``core.report_coverage.report_coverage`` and
  ``core.report_ledger.cumulative_coverage``. The archive re-derives nothing:
  ``V1_PORTABILITY.md`` guardrail "Export is read-only and must not post,
  reclassify, or alter reconciliation", and rule 2 "an economic event posts
  once" (``M0_POSTING_RULES.md``) — the CSVs export the actual ledger, never
  report totals or raw imported statement rows as a second posting.
* the evidence selection comes from ``core.export_evidence``, which re-reads
  every recorded source file and reports what it actually found.
* the ``selection_digest`` binds the scope, every record file's bytes and every
  attachment's include decision, integrity status and withholding reason. For a
  withheld personal file the digest binds its bytes through a keyed aggregate
  digest (``core.export_evidence._privacy_safe_integrity_digest``), never its own
  published hash or byte count, so the privacy redaction does not weaken the
  binding. ``build_export_archive`` reassembles and compares: if any selected or
  withheld file's bytes or availability changed, any journal fact changed, or the
  include decisions differ from the ones that were signed, the download is refused
  and a fresh preview is required. That is the ticket's "a change after approval
  requires fresh approval", proved by digest rather than by trust.

Privacy line (``V1_PORTABILITY.md`` rule 6, the accepted M7-004 default)
-----------------------------------------------------------------------
The business package carries the business book: the chart, the posted journal
with exact splits, opening anchors and bridges, operational records, coverage,
lineage, and business evidence files. It names personal accounts, the dates and
the reasons the accepted M7-001 coverage rule requires ("the personal-card
Needs-Recheck April gap marks the report Partial with account/dates/reason"),
and it keeps the business postings that personal funding supported — the $60
personally funded April expense stays posted and its reviewed split stays
visible. What it never carries: personal register balances, personal-only rows
(a reviewed wholly personal purchase and its audited no-post decision), full
mixed-use or personal-only statement files, and row-level personal register
data. Those belong only to the opt-in personal package, which is a separate ZIP
with its own manifest.

Boundary: no target adapters (GnuCash/QuickBooks layouts are M7-005) and no
standalone file conversion. This module writes bytes into the returned ZIP and
nothing else: no model is created, updated or deleted, no posting, review,
reconciliation or coverage state is touched, and no file outside the returned
bytes is written.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import zipfile
from datetime import date, datetime, timezone as dt_timezone
from decimal import Decimal

from django.db.models import Q
from django.utils import timezone as dj_timezone

from . import export_evidence as evidence
from . import ledger_cutover as cutover
from . import receivables as recv
from . import report_coverage as coverage_reader
from . import report_ledger as ledger_reader
from . import report_operations as ops
from . import report_scope as scope_reader
from .models import (
    JOURNAL_DIRECTION_CREDIT,
    JOURNAL_DIRECTION_DEBIT,
    JOURNAL_ENTRY_OPENING,
    OWNERSHIP_BUSINESS,
    ClientPayment,
    CorrectionCredit,
    ExpenseCapture,
    ExpenseCorrection,
    ExpenseRefund,
    ExpenseReview,
    FinancialAccount,
    Invoice,
    InvoiceWorkAllocation,
    JournalEntry,
    LedgerAccount,
    LegacyInvoice,
    MileageTrip,
    MileageTripAllocation,
    MonthReview,
    PaymentApplication,
    PaymentCorrection,
    PeriodImpact,
    PostingRecord,
    PurchaseAllocation,
    ReimbursablePurchase,
    StatementImport,
    StatementImportRow,
    StatementMovement,
    StatementMovementResolution,
    StatementReconciliation,
    StatementReconciliationReview,
    StatementRegisterConfirmation,
    WorkWeek,
)

EXPORT_ARCHIVE_VERSION = "m7-004-archive-2"

MANIFEST_MEMBER = "manifest.json"
README_MEMBER = "README.md"
#: The one directory inside the ZIP that holds attachment bytes. The member
#  names inside it are built by ``core.export_evidence._archive_path``: a flat
#  ``source-evidence/<attachment id>--<sanitized name>`` with no traversal.
SOURCE_MEMBER_PREFIX = "source-evidence/"

#: Money is exported as exact integer minor units in ``*_cents`` columns. No
#  column is a float, and no amount is rounded: ``M0_TECHNICAL_PLAN.md`` and
#  every M4/M5/M6 checkpoint keep integer cents, and V1_PORTABILITY item 2 asks
#  for "exact decimal amounts" — cents are exact and self-describing.
CENTS_NOTE = (
    "Every *_cents column is an exact integer minor unit of the row's currency "
    "(100 cents = 1 unit). Amounts are never floats and never rounded.")


class ExportArchiveError(Exception):
    """Base for every export refusal."""


class ExportArchiveInputError(ExportArchiveError):
    """The export request is not a shared M7-001 report request, the package is
    not one of the two contracted packages, or the approval is malformed."""


class ExportApprovalError(ExportArchiveError):
    """The archive was not approved against the exact selection this build
    produced: the attachment selection, a source file's bytes, or a recorded
    book fact changed after the preview, so a fresh preview is required."""


# --- public API ----------------------------------------------------------------


def build_export_preview(export_request: dict, *, package: str,
                         decisions=None, using: str = "default") -> dict:
    """The exact export the owner is being asked to approve.

    Everything the download will contain is present here: the scope echo, the
    coverage judgments, the ledger control totals, every record file with its
    hash and row count, every attachment candidate with its integrity status and
    reason, and the ``selection_digest`` the confirmation must reproduce.
    """
    assembled = _assemble(export_request, package, decisions, using)
    return {
        "version": EXPORT_ARCHIVE_VERSION,
        "package": package,
        "request": assembled["request"],
        "window": assembled["window"],
        "accounts": assembled["request"]["accounts"],
        "coverage": assembled["coverage_view"],
        "coverage_status": assembled["coverage"]["coverage_status"],
        "cumulative_coverage": assembled["cumulative"],
        "trial_balance": assembled["trial"],
        "ledger_summary": assembled["ledger_summary"],
        "evidence": assembled["attachments"],
        "files": assembled["file_index"],
        "included_attachments": assembled["included_attachments"],
        "omissions": assembled["omissions"],
        "integrity_omissions": assembled["integrity_omissions"],
        "counts": assembled["counts"],
        "privacy": assembled["privacy"],
        "records_digest": assembled["records_digest"],
        "evidence_digest": assembled["evidence_digest"],
        "selection_digest": assembled["selection_digest"],
        "claims": assembled["claims"],
    }


def build_export_archive(export_request: dict, *, package: str, decisions,
                         approval: dict, using: str = "default") -> dict:
    """Build the approved ZIP, or refuse because it is no longer approvable.

    ``approval`` carries what the owner approved: the ``selection_digest`` from
    the signed preview, the approving actor, and the recorded approval time.
    The archive is reassembled from the books *now* and compared with that
    digest. Any difference — a deselected or reselected attachment, a source
    file whose bytes no longer hash the way the preview saw them, a new or
    corrected journal entry, a new register row — raises
    :class:`ExportApprovalError` and nothing is returned or written.
    """
    if not isinstance(approval, dict) or not approval.get("selection_digest"):
        raise ExportArchiveInputError(
            "an archive download must carry the approval facts of a previewed "
            "export: the selection digest the owner approved, who approved it, "
            "and when.")
    assembled = _assemble(export_request, package, decisions, using)
    approved = str(approval["selection_digest"])
    if approved != assembled["selection_digest"]:
        raise ExportApprovalError(
            "the export selection or the books behind it changed after that "
            "preview: the archive was not built. Preview the export again and "
            "approve the selection the new preview shows.")
    manifest = _manifest(assembled, approval)
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True,
                                 ensure_ascii=False) + "\n").encode("utf-8")
    members = ([(README_MEMBER, _readme(assembled).encode("utf-8")),
                (MANIFEST_MEMBER, manifest_bytes)]
               + assembled["csv_members"] + assembled["source_members"])
    return {
        "version": EXPORT_ARCHIVE_VERSION,
        "package": package,
        "filename": _archive_filename(assembled),
        "content_type": "application/zip",
        "bytes": _zip_bytes(members, assembled["request"]["generation_time"]),
        "manifest": manifest,
        "selection_digest": assembled["selection_digest"],
    }


# --- assembly ------------------------------------------------------------------


def _assemble(export_request: dict, package: str, decisions, using: str) -> dict:
    """One canonical read of everything the archive will contain."""
    if not isinstance(export_request, dict) or (
            export_request.get("version") != scope_reader.REPORT_SCOPE_VERSION):
        raise ExportArchiveInputError(
            "the export consumes a request built by "
            "core.report_scope.build_report_request, the same scope every "
            "report reads; a hand-assembled dict is not an export request.")
    if package not in evidence.EXPORT_PACKAGES:
        raise ExportArchiveInputError(
            f"export package {package!r} is not contracted: only the "
            f"{evidence.PACKAGE_BUSINESS} and {evidence.PACKAGE_PERSONAL} "
            "packages exist.")

    window_start = date.fromisoformat(export_request["economic_window"]["start"])
    window_end = date.fromisoformat(export_request["economic_window"]["end"])

    coverage = coverage_reader.report_coverage(export_request, using=using)
    cumulative = ledger_reader.cumulative_coverage(export_request, using=using)
    # The same posted-line read every ledger report builds from, so the archive
    # and the reports the owner signed off on cannot disagree.
    facts = ledger_reader._ledger_facts(export_request, using=using)
    trial = ledger_reader.ledger_trial_balance(export_request, coverage=coverage,
                                               using=using)
    integrity_sink: dict = {}
    attachments = evidence.attachment_inventory(
        export_request, package=package, decisions=decisions, using=using,
        integrity_sink=integrity_sink)

    ctx = {
        "request": export_request,
        "package": package,
        "using": using,
        "window": {"start": window_start, "end": window_end},
        "coverage": coverage,
        "cumulative": cumulative,
        "facts": facts,
        "trial": trial,
        "anchors": cutover.current_opening_anchors(using=using),
        "lineage": cutover.balance_only_lineage(using=using),
        "attachments": attachments,
        "source_links": _source_link_map(facts),
    }
    ctx["scope"] = _operational_scope(ctx)

    omissions = [_omission_row(row) for row in attachments
                 if row["integrity_status"] != evidence.STATUS_AVAILABLE
                 or (row["withheld_reason"] and not row["include"])]
    ctx["omissions"] = omissions
    # An acknowledgement is demanded for the omissions the owner did *not*
    # choose: a source file that is missing, changed, unreadable or oversized.
    # A privacy withholding or the owner's own deselection is still declared,
    # but it is not a defect the owner must sign off on.
    integrity_omissions = [row for row in omissions
                           if row["integrity_status"] != evidence.STATUS_AVAILABLE]

    if package == evidence.PACKAGE_BUSINESS:
        csv_members = _business_members(ctx)
    else:
        csv_members = _personal_members(ctx)
    source_members = _source_members(attachments)

    counts = {name: _row_count(payload) for name, payload in csv_members}
    file_index = ([{"path": name, "kind": "csv", "sha256": _sha(payload),
                    "bytes": len(payload), "rows": counts[name]}
                   for name, payload in csv_members]
                  + [{"path": name, "kind": "source-evidence",
                      "sha256": _sha(payload), "bytes": len(payload), "rows": None}
                     for name, payload in source_members])

    records_digest = hashlib.sha256("".join(
        f"{name}\n{_sha(payload)}\n{len(payload)}\n"
        for name, payload in csv_members).encode("utf-8")).hexdigest()
    # The evidence digest binds every candidate's include decision, integrity
    # status and withholding reason. For a withheld personal candidate its own
    # hash and byte count are None here (they were redacted from the row), so the
    # digest input carries no personal fingerprint; the keyed aggregate from
    # ``attachment_inventory`` binds those withheld bytes privately instead. A
    # changed withheld file — its availability or its bytes — changes the aggregate,
    # so the selection digest changes and a stale approval is refused.
    evidence_digest = hashlib.sha256(json.dumps(
        {"candidates": [
            {"attachment_id": row["attachment_id"], "include": row["include"],
             "integrity_status": row["integrity_status"],
             "recorded_sha256": row["recorded_sha256"],
             "observed_sha256": row["observed_sha256"],
             "withheld_reason": row["withheld_reason"]}
             for row in attachments],
         "personal_evidence_digest": integrity_sink.get("personal_evidence_digest")},
        sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    selection_digest = hashlib.sha256(json.dumps(
        {"version": EXPORT_ARCHIVE_VERSION, "package": package,
         "scope": _scope_echo(export_request), "records_digest": records_digest,
         "evidence_digest": evidence_digest},
        sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()

    return {
        **ctx,
        "csv_members": csv_members,
        "source_members": source_members,
        "omissions": omissions,
        "integrity_omissions": integrity_omissions,
        "counts": counts,
        "file_index": file_index,
        "included_attachments": [row for row in attachments if row["include"]],
        "records_digest": records_digest,
        "evidence_digest": evidence_digest,
        "selection_digest": selection_digest,
        "ledger_summary": _ledger_summary(facts, trial),
        # The same rendering the M7-002 report pages use, so the export page and
        # the reports cannot label coverage differently.
        "coverage_view": ledger_reader._coverage_view(coverage),
        "privacy": _privacy_declaration(package),
        "claims": _claims(package),
    }


def _source_members(attachments: list) -> list:
    """Read the bytes of every included attachment and prove they are the bytes
    the preview hashed. A file that changed between the preview and the build
    changes the digest, so it is refused rather than silently shipped."""
    members: list = []
    names: set = set()
    for row in attachments:
        if not row["include"] or not row["archive_path"]:
            continue
        observed = evidence.read_attachment_bytes(row, content=True)
        if (observed["status"] != evidence.STATUS_AVAILABLE
                or observed["sha256"] != row["observed_sha256"]):
            raise ExportApprovalError(
                f"source evidence {row['attachment_id']} changed while the "
                "export was being assembled: nothing was downloaded. Preview "
                "the export again so the disclosed selection matches the files.")
        if row["archive_path"] in names:
            raise ExportArchiveError(
                f"two attachments would be written as {row['archive_path']}: "
                "the archive names each member once.")
        names.add(row["archive_path"])
        members.append((row["archive_path"], observed["content"]))
    return sorted(members, key=lambda item: item[0])


def _ledger_summary(facts: dict, trial: dict) -> dict:
    """The control totals the archive must reproduce, with the balance proofs."""
    debit = sum(line["amount_cents"] for entry in facts["entries"].values()
                for line in entry["lines"] if line["direction"] == JOURNAL_DIRECTION_DEBIT)
    credit = sum(line["amount_cents"] for entry in facts["entries"].values()
                 for line in entry["lines"] if line["direction"] == JOURNAL_DIRECTION_CREDIT)
    per_entry = []
    for entry_id, entry in facts["entries"].items():
        entry_debit = sum(line["amount_cents"] for line in entry["lines"]
                          if line["direction"] == JOURNAL_DIRECTION_DEBIT)
        entry_credit = sum(line["amount_cents"] for line in entry["lines"]
                           if line["direction"] == JOURNAL_DIRECTION_CREDIT)
        per_entry.append({"entry_id": entry_id, "debit_cents": entry_debit,
                          "credit_cents": entry_credit, "balanced": entry_debit == entry_credit})
    return {
        "entry_count": len(facts["entries"]),
        "line_count": facts["carried_line_count"] + facts["period_line_count"],
        "carried_line_count": facts["carried_line_count"],
        "period_line_count": facts["period_line_count"],
        "journal_debit_cents": debit,
        "journal_credit_cents": credit,
        "journal_balanced": debit == credit,
        "every_entry_balanced": all(row["balanced"] for row in per_entry),
        "unbalanced_entry_ids": [row["entry_id"] for row in per_entry
                                 if not row["balanced"]],
        "opening_totals": trial["opening_totals"],
        "period_totals": trial["period_totals"],
        "ending_totals": trial["ending_totals"],
        "bands": [("opening", trial["opening_totals"]),
                  ("period", trial["period_totals"]),
                  ("ending", trial["ending_totals"])],
        "balance_only_entry_ids": trial["balance_only_entry_ids"],
        "reversal_entry_ids": trial["reversal_entry_ids"],
        "correction_entry_ids": trial["correction_entry_ids"],
    }


# --- ZIP and manifest -----------------------------------------------------------


def _archive_filename(assembled: dict) -> str:
    """The name the owner's browser saves. Neutral and descriptive: what the
    package is, which window it covers. Nothing in the name is a build marker."""
    window = assembled["request"]["economic_window"]
    return (f"books-{assembled['package']}-archive-"
            f"{window['start']}-to-{window['end']}.zip")


def _zip_bytes(members: list, generation_time: str) -> bytes:
    """Assemble the ZIP. Member names are validated, and every entry carries
    the export request's own generation instant, so re-running the export over
    unchanged books with the same approval produces byte-identical output
    (``V1_PORTABILITY.md`` acceptance 3: "Re-run export without data changes:
    economic records and totals are identical")."""
    stamp = _zip_timestamp(generation_time)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        seen: set = set()
        for name, payload in members:
            _require_member_name(name)
            if name in seen:
                raise ExportArchiveError(
                    f"the archive would write {name!r} twice.")
            seen.add(name)
            info = zipfile.ZipInfo(name, date_time=stamp)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            info.create_system = 3  # unix-style attributes, no local quirks
            archive.writestr(info, payload)
    return buffer.getvalue()


def _zip_timestamp(generation_time: str) -> tuple:
    try:
        moment = datetime.fromisoformat(generation_time)
    except ValueError:
        moment = datetime.now(dt_timezone.utc)
    moment = moment.astimezone(dt_timezone.utc)
    year = max(1980, moment.year)  # the ZIP format cannot store earlier dates
    return (year, moment.month, moment.day, moment.hour, moment.minute,
            moment.second)


def _require_member_name(name: str) -> None:
    """Path safety for archive members: no traversal, no absolute path, no drive
    letter, no backslash, no empty or dot segment, no control characters."""
    if not isinstance(name, str) or not name:
        raise ExportArchiveError("an archive member needs a name.")
    if "\\" in name or name.startswith("/") or name.startswith("\\"):
        raise ExportArchiveError(f"archive member name {name!r} is refused.")
    if len(name) > 2 and name[1] == ":":
        raise ExportArchiveError(f"archive member name {name!r} names a drive.")
    if any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise ExportArchiveError(
            f"archive member name {name!r} contains control characters.")
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ExportArchiveError(
            f"archive member name {name!r} is not a plain relative path.")


def _manifest(assembled: dict, approval: dict) -> dict:
    """The machine-readable manifest: schema version, scope, hashes of every
    member, what was omitted and why, the approval it is bound to, and the
    privacy and coverage declarations a recipient needs to read the package
    honestly."""
    request = assembled["request"]
    coverage = assembled["coverage"]
    cumulative = assembled["cumulative"]
    trial = assembled["trial"]
    return {
        "schema_version": EXPORT_ARCHIVE_VERSION,
        "archive_kind": ("business-book" if assembled["package"] ==
                         evidence.PACKAGE_BUSINESS else "personal-register"),
        "package": assembled["package"],
        "generated_at": request["generation_time"],
        "timezone": request["timezone"],
        "basis": request["basis"],
        "economic_window": request["economic_window"],
        "mode": request["mode"],
        "knowledge_as_of": request["knowledge_as_of"],
        "money": CENTS_NOTE,
        "accounts": {
            "business": [_account_echo(row) for row in request["accounts"]["business"]],
            "personal_funding": [_account_echo(row)
                                 for row in request["accounts"]["personal_funding"]],
            "personal_excluded": [_account_echo(row)
                                  for row in request["accounts"]["personal_excluded"]],
        },
        "files": assembled["file_index"],
        "file_count": len(assembled["file_index"]),
        "counts": assembled["counts"],
        "counts_total": {
            "record_files": len(assembled["counts"]),
            "csv_rows": sum(assembled["counts"].values()),
            "evidence_candidates": len(assembled["attachments"]),
            "included_evidence_files": len(assembled["included_attachments"]),
            "declared_omissions": len(assembled["omissions"]),
        },
        "digests": {
            "records_digest": assembled["records_digest"],
            "evidence_digest": assembled["evidence_digest"],
            "selection_digest": assembled["selection_digest"],
        },
        "approval": {
            "approved_selection_digest": approval["selection_digest"],
            "approved_by": approval.get("approved_by"),
            "approved_at": approval.get("approved_at"),
            "approval_token_id": approval.get("token_id"),
            "omissions_acknowledged": bool(approval.get("omissions_acknowledged")),
            "included_attachment_count": len(assembled["included_attachments"]),
            "attachment_decisions": [
                {"attachment_id": row["attachment_id"], "include": row["include"],
                 "preselected_by_default": row["preselected"],
                 "integrity_status": row["integrity_status"],
                 "withheld_reason": row["withheld_reason"]}
                for row in assembled["attachments"]],
        },
        "ledger": assembled["ledger_summary"],
        "trial_balance_totals": {
            "opening": trial["opening_totals"], "period": trial["period_totals"],
            "ending": trial["ending_totals"],
        },
        "coverage": {
            "window_status": coverage["coverage_status"],
            "window_reason_count": len(coverage["reasons"]),
            "cumulative_status": cumulative["status"],
            "cumulative_applies": cumulative["applies"],
            "cumulative_reason_count": len(cumulative["reasons"]),
            "cumulative_scope": cumulative.get("scope"),
            "source_files_reverified": True,
            "source_files_note": (
                "The archive itself re-read every included and every withheld "
                "source file and recorded what it found; the M6/M7 coverage read "
                "model alone reports source_files_reverified false "
                "(M6_M7_HANDOFF.md §3, §6)."),
        },
        "omissions": assembled["omissions"],
        "privacy": assembled["privacy"],
        "claims": assembled["claims"],
        "not_included": {
            "target_adapter_files": (
                "GnuCash and QuickBooks Online import layouts are a separate "
                "M7-005 adapter step; target files are adapters, never the "
                "archive's source of truth (V1_PORTABILITY.md)."),
            "tax_advice": (
                "Nothing in this package is tax advice or a tax-ready claim; "
                "deductibility is an owner/accountant decision "
                "(AGENTS.md: accounting and tax behavior needs explicit review)."),
        },
    }


def _readme(assembled: dict) -> str:
    """Human-readable import instructions: what the package is, how to read it,
    and what it deliberately does not say."""
    business = assembled["package"] == evidence.PACKAGE_BUSINESS
    window = assembled["request"]["economic_window"]
    coverage = assembled["coverage"]
    cumulative = assembled["cumulative"]
    lines = [
        f"# {'Business book' if business else 'Personal register'} export",
        "",
        f"Schema version: `{EXPORT_ARCHIVE_VERSION}`. Generated at "
        f"{assembled['request']['generation_time']} ({assembled['request']['timezone']}). "
        f"Economic window: {window['start']} through {window['end']} inclusive"
        f" ({window['days']} days). Basis: {assembled['request']['basis']}.",
        "",
        "## How to read this package",
        "",
        CENTS_NOTE,
        "",
        "- `manifest.json` is the machine-readable index: every file, its SHA-256,",
        "  byte length, row count, the coverage status of both scopes, the",
        "  control totals, the omissions with their reasons, and the selection",
        "  digest this archive was approved against.",
        "- `journal_entries.csv` and `journal_lines.csv` are the ledger: every",
        "  posted entry with its exact debit/credit lines. Each entry's debit",
        "  total equals its credit total; the whole journal balances.",
        "  A `band` column separates `opening` (posted lines dated before the",
        "  window, which is what a carried-in balance is made of) from `period`",
        "  (the movement inside the window). `trial_balance.csv` and",
        "  `trial_balance_totals.csv` are derived from those same lines:",
        "  sum `journal_lines.csv` by `code` and `band` and you get the trial",
        "  balance's opening and period debit/credit columns, and",
        "  ending = opening + movement for every account.",
        "- Reversal and correction entries stay in the export as posted rows",
        "  with their `reverses_entry_id` / `replaces_entry_id` links, so a",
        "  corrected event reads as its whole chain instead of an overwrite.",
        "- Operational files (`invoices.csv`, `client_payments.csv`,",
        "  `payment_applications.csv`, `reimbursable_purchases.csv`,",
        "  `mileage_trips.csv`, `work_weeks.csv`) are the operational",
        "  sub-ledger. An issued but unpaid invoice is a receivable here; it is",
        "  never invented as a posted receivable in the journal, because the",
        "  contracted basis is cash (`M0_ACCOUNTING_CONTRACT.md`, DEC-ACC-001).",
        "  `invoices.csv` `derived_*` columns are the dated receivables reading",
        "  **as of `derived_as_of`** (the window's last day) — the same accepted",
        "  reading the app's receivables aging report shows. An application or",
        "  receipt dated after that day is never folded into the balance: it is",
        "  stated apart in `derived_applications_after_window_end_cents` /",
        "  `..._count`. `derived_receivable_state` names where the invoice stood",
        "  then (`awaiting_submission`, `submitted`, `historical`, `not_issued`,",
        "  `undated`). A blank `derived_*` cell is a stated gap, never a zero and",
        "  never today's figure: the reading does not age a `historical` row, and",
        "  a row it could not place leaves its amounts blank, with the reason in",
        "  `derived_dated_reading_notes` and an entry in `unresolved_items.csv`.",
        "  `derived_active_receivable` answers **that date** (`true` for",
        "  `awaiting_submission`/`submitted`, `false` for `historical`/",
        "  `not_issued`, blank for `undated`); `current_active_receivable` is the",
        "  live screen's flag **today**, named as such.",
        "  `unresolved_items.csv` lists the receivables gaps of the records this",
        "  package actually carries; a gap about a record outside the window",
        "  belongs to a wider export, and is not named here.",
        "- `statement_coverage.csv`, `coverage_reasons.csv`,",
        "  `unresolved_items.csv` and `opening_balances.csv` say what this",
        "  package can and cannot prove about history. A `Partial` label is a",
        "  coverage statement, never a change to an amount.",
        "- `source-evidence/` holds the exact attachments this archive's preview",
        "  showed and the owner approved. `evidence_manifest.csv` lists every",
        "  candidate, whether it was included, and why anything was withheld,",
        "  missing or changed.",
        "",
        "## Importing into another program",
        "",
        "- Import `journal_entries.csv` / `journal_lines.csv` as the journal, and",
        "  `chart_of_accounts.csv` as the account list. Import the operational",
        "  files as customers, invoices and payments *only* with an explicit",
        "  decision about which side of a cash-basis event you want, because",
        "  importing both an invoice and the receipt posting for the same money",
        "  would count that money twice (`V1_PORTABILITY.md` guardrail).",
        "- `invoice_versions.csv` names each preserved PDF version and the",
        "  attachment path that carries it, so a document link survives the move.",
        "- Target-specific layouts (a GnuCash account/transaction set, a",
        "  QuickBooks Online CSV mapping) are a separate adapter step. This",
        "  package is the canonical archive; adapters are generated from it, not",
        "  the other way around.",
        "",
        "## Coverage of this export",
        "",
        f"- Selected window: **{coverage['coverage_status']}** "
        f"({len(coverage['reasons'])} reason(s)).",
        f"- Cumulative history through the window end: "
        f"**{cumulative['status'] or 'not judged'}** "
        f"({len(cumulative['reasons'])} reason(s)).",
        "- Opening balances are the net of posted lines dated before the window",
        "  plus the reviewed opening anchors in `opening_balances.csv`; an",
        "  opening anchor proves a balance on one date, not a covered range.",
        "",
        "## What this package deliberately does not contain",
        "",
    ]
    if business:
        lines += [
            "- Personal register balances. Personal accounts are named, with the",
            "  dates and reasons the coverage rules require, but their balances",
            "  and their row-level register data are not business figures.",
            "- Full statements of a mixed-use or personal-only register. Those",
            "  files would disclose personal activity; they are offered only in",
            "  the separate opt-in personal-register export, and every withheld",
            "  file is named in `evidence_manifest.csv` with its reason.",
            "- Personal-only rows: a purchase the owner reviewed as wholly",
            "  personal, and its audited no-post decision, stay out of the",
            "  business book. The business part of a mixed purchase is kept, with",
            "  its exact split and its owner-funding side.",
            "- A receipt that is not clearly business-only: one for a purchase",
            "  carrying a personal split, which documents the personal part too,",
            "  so it is withheld here and exported only with the opt-in",
            "  personal-register package. A wholly business expense with no",
            "  personal split is clearly business-only even when a personal card",
            "  funded it, so its receipt is carried in this package.",
            "- A personal-only register's own rows and metadata: it contributes no",
            "  coverage, import, reconciliation or claim row to this package.",
            "  A personal funding register contributes only the privacy-safe",
            "  coverage dates, statuses and identity links the coverage rule",
            "  requires.",
            "- A personal register's own words and file names: its statement file",
            "  name, its reconciliation note and confirmation reason, its",
            "  statement balance, its saved coverage ranges, and the purchase",
            "  total and personal side of a personally funded expense are withheld,",
            "  as is the private fingerprint (hash) and byte count of any withheld",
            "  personal statement or withheld personal receipt, whose availability",
            "  and omission reason are still declared; each withholding says why in",
            "  its own `*_withheld_reason` column.",
        ]
    else:
        lines += [
            "- Business journal postings and business evidence: those are in the",
            "  business package. This register export carries the personal",
            "  register, its reviewed classification and split links (with each",
            "  personally funded purchase's own vendor and purpose), the personal",
            "  statement files the owner opted into, and the receipts the business",
            "  package withheld because they are not clearly business-only.",
            "- Any budgeting or spending-category conclusion. v1 personal",
            "  finance stops at classification and balances (AGENTS.md rule 8).",
        ]
    lines += [
        "",
        "Every omission is declared rather than silent. If a file is missing or",
        "its bytes no longer match the hash the books pinned, that fact is in",
        "`evidence_manifest.csv` and in the manifest, and the books are exported",
        "as they stand.",
        "",
    ]
    return "\n".join(lines)


def _privacy_declaration(package: str) -> dict:
    if package == evidence.PACKAGE_BUSINESS:
        return {
            "package": evidence.PACKAGE_BUSINESS,
            "included": [
                "the business chart, posted journal and exact splits, opening",
                "anchors and bridges, operational records, coverage and lineage",
                "the business part of a personally funded purchase, with its",
                "reviewed split and its 3100 Owner Contribution funding side",
                "the receipt of a wholly business expense, even one a personal",
                "card funded, because its reviewed split is all business",
                "the names, dates and reasons of personal registers the accepted",
                "M7-001 coverage rule requires for a Partial judgment",
                "privacy-safe links from a business posting to the register row",
                "and statement file that supported it (identity, dates, exact",
                "claimed amounts, never personal file hashes or row text,",
                "personal file names or personal confirmation wording)",
            ],
            "excluded": [
                "personal register balances (opening anchors and derived",
                "register balances of personal accounts)",
                "personal-only rows: a reviewed wholly personal purchase, its",
                "audited no-post decision, and its receipt file",
                "the receipt of a purchase that is not clearly business-only:",
                "carrying a personal split, it documents the personal part too,",
                "so it travels only in the opt-in personal-register export. A",
                "wholly business expense with no personal split is clearly",
                "business-only even when a personal card funded it, so its",
                "receipt is carried here",
                "personal-only registers as a source of rows or metadata: no",
                "coverage, import, reconciliation, confirmation or claim row of a",
                "personal-only account appears in this package",
                "full statement files of a mixed-use or personal-only register,",
                "and the file name, archive member name, storage location, private",
                "file fingerprint (hash) and byte count of any personal register's",
                "own withheld document or withheld personal receipt",
                "row-level data of a personal register import (descriptions and",
                "per-row text); only the business-linked claim identity is kept",
                "a personal register's own words and figures: its reconciliation",
                "note, its confirmation reason, its statement balance, its saved",
                "coverage ranges and evidence lineage, and the purchase total and",
                "personal side of a personally funded expense",
            ],
            "rule": ("V1_PORTABILITY.md rule 6 and the accepted M7-004 evidence "
                     "default: the default business package excludes personal-only "
                     "rows and full personal balances, and full mixed-use "
                     "statements belong only to the separate opt-in "
                     "personal-register export."),
        }
    return {
        "package": evidence.PACKAGE_PERSONAL,
        "included": [
            "the personal registers, their reviewed opening anchors and derived "
            "register balances",
            "the full register rows and the preserved statement files the owner "
            "opted into",
            "classification and split links to the business postings the same "
            "rows supported, with each personally funded purchase's own vendor "
            "and purpose as the owner recorded it",
            "the receipts the business package withheld as not clearly "
            "business-only, and a wholly personal purchase's receipt: this is "
            "where that evidence travels",
        ],
        "excluded": [
            "the business journal and business evidence, which are in the "
            "business package",
        ],
        "rule": ("V1_PORTABILITY.md rule 6: a separate personal-register export "
                 "option, clearly separate from the business book. v1 personal "
                 "finance stops at classification and account balances "
                 "(AGENTS.md rule 8)."),
    }


def _claims(package: str) -> dict:
    claims = {
        "archive_is_a_copy_of_recorded_facts": (
            "Every row is a copy of an already recorded, already posted fact. "
            "Exporting is read-only: it posts, confirms, corrects, reclassifies "
            "or reconciles nothing, changes no record, and writes nothing into "
            "protected document storage (V1_PORTABILITY.md guardrail; "
            "M0_POSTING_RULES rule 2)."),
        "one_source_of_truth": (
            "The ledger rows come from the same posted-line selection every M7 "
            "report reads (core.report_scope.select_journal_lines through "
            "core.report_ledger), so archive totals and report totals cannot "
            "disagree."),
        "coverage_is_separate": (
            "A coverage label never changes an exported amount, and an exported "
            "amount never closes a coverage gap."),
        "files_are_reverified": (
            "The archive re-reads each source file and reports availability and "
            "hash; a missing or changed file is declared in the preview, the "
            "manifest and evidence_manifest.csv instead of vanishing."),
        "approval_is_bound": (
            "The ZIP is bound to a selection digest. A changed selection, a "
            "changed source file, or a changed book fact after the preview "
            "refuses the download and requires a fresh preview."),
        "not_a_tax_claim": (
            "Nothing here certifies tax treatment or deductibility; a UI "
            "category is not a tax conclusion."),
        "receivables_are_dated": (
            "invoices.csv `derived_*` columns are the accepted dated receivables "
            "reading as of `derived_as_of`, the window's last day "
            "(core.report_operations.build_receivables_as_of) — the same reading "
            "the app's aging page shows. `derived_active_receivable` answers "
            "'was this a receivable on that day' and is blank when the record "
            "cannot date the invoice; `current_active_receivable` is the single "
            "column that deliberately answers 'today' and is named that way. A "
            "blank derived cell is a stated gap, never a zero and never today's "
            "figure."),
    }
    if package == evidence.PACKAGE_BUSINESS:
        claims["personal_activity_stays_out"] = (
            "Personal-only rows and full personal balances are absent from the "
            "default business package; the personal-register export is a "
            "separate, opt-in package.")
    else:
        claims["separate_from_the_business_book"] = (
            "This package is a distinct ZIP with its own manifest; it is never "
            "mixed into the business book.")
    return claims


# --- scope echo and small row shapes -------------------------------------------


def _scope_echo(request: dict) -> dict:
    """The part of the request the digest binds: window, basis, timezone,
    generation instant, knowledge instant, and the exact account membership in
    each scope group."""
    scope = request["accounts"]
    return {
        "mode": request["mode"],
        "economic_window": request["economic_window"],
        "timezone": request["timezone"],
        "basis": request["basis"],
        "generation_time": request["generation_time"],
        "knowledge_as_of": request["knowledge_as_of"],
        "requested_ids": scope["requested_ids"],
        "business": [{"id": row["id"], "ledger_code": row["ledger_code"]}
                     for row in scope["business"]],
        "personal_funding": [{"id": row["id"],
                              "business_activity_kinds": row["business_activity_kinds"]}
                             for row in scope["personal_funding"]],
        "personal_excluded": [{"id": row["id"]} for row in scope["personal_excluded"]],
    }


def _account_echo(row: dict) -> dict:
    return {"id": row["id"], "name": row["name"], "type": row["type"],
            "ownership": row["ownership"], "currency": row["currency"],
            "ledger_code": row.get("ledger_code"),
            "business_activity_kinds": row.get("business_activity_kinds", [])}


def _omission_row(row: dict) -> dict:
    return {
        "attachment_id": row["attachment_id"],
        "kind": row["kind"],
        "source_kind": row["source_kind"],
        "source_id": row["source_id"],
        "source_label": row["source_label"],
        "account_id": row["account_id"],
        "account_name": row["account_name"],
        "scope_group": row["scope_group"],
        "original_filename": row["original_filename"],
        "filename_withheld_reason": row.get("filename_withheld_reason"),
        "integrity_status": row["integrity_status"],
        "status_label": row["status_label"],
        "integrity_detail": row["integrity_detail"],
        "recorded_sha256": row["recorded_sha256"],
        "observed_sha256": row["observed_sha256"],
        "recorded_bytes": row["recorded_bytes"],
        "observed_bytes": row["observed_bytes"],
        "withheld_reason": row["withheld_reason"],
        "reason_text": row["reason_text"],
        "declared_in": "preview, manifest.json and evidence_manifest.csv",
    }


def _source_link_map(facts: dict) -> dict:
    """``{(source_kind, source_ref): [posting facts]}`` for the entries in this
    export's scope: the link an operational row cites to name its posting."""
    links: dict = {}
    for entry in facts["entries"].values():
        for ref in entry["source_refs"] or []:
            if not isinstance(ref, dict) or not ref.get("kind"):
                continue
            key = (str(ref["kind"]), str(ref.get("ref", "")))
            links.setdefault(key, []).append({
                "entry_id": entry["entry_id"], "event_key": entry["event_key"],
                "revision": entry["revision"],
                "economic_date": entry["economic_date"].isoformat(),
                "entry_type": entry["entry_type"],
            })
    return links


def _entry_facts_for(links: list) -> dict:
    entry_ids = [link["entry_id"] for link in links if link["entry_id"] is not None]
    event_keys = sorted({link["event_key"] for link in links if link["event_key"]})
    return {"entry_ids": sorted(entry_ids), "event_keys": event_keys}


# --- operational scope ----------------------------------------------------------


def _operational_scope(ctx: dict) -> dict:
    """Which operational records belong in this export.

    A record belongs when its own economic date falls inside the inclusive
    window, or when it is linked to a record that does (a replacement chain, an
    application, an allocation). Scope is closure-by-link, not a wider date
    guess: a linked record keeps the archive's references resolvable, and
    nothing outside the window is swept in on a hunch.
    """
    using = ctx["using"]
    start, end = ctx["window"]["start"], ctx["window"]["end"]

    def in_window(value):
        return value is not None and start <= value <= end

    invoices: dict = {}

    def add_invoice(invoice, band):
        if invoice is None or invoice.pk in invoices:
            return False
        invoices[invoice.pk] = (invoice, band)
        return True

    for invoice in (Invoice.objects.using(using)
                    .select_related("client", "replacement_for").order_by("id")):
        created = _local_date(invoice.created_at)
        if in_window(invoice.issue_date) or (invoice.issue_date is None
                                             and in_window(created)):
            add_invoice(invoice, "window")

    applications: dict = {}
    purchases: dict = {}
    trips: dict = {}
    weeks: dict = {}
    payments: dict = {}
    legacy: dict = {}
    captures: dict = {}

    grown = True
    while grown:
        grown = False
        for invoice, band in list(invoices.values()):
            if invoice.replacement_for_id:
                grown |= add_invoice(Invoice.objects.using(using)
                                     .filter(pk=invoice.replacement_for_id).first(), band)
            if invoice.superseded_by_id:
                grown |= add_invoice(Invoice.objects.using(using)
                                     .filter(pk=invoice.superseded_by_id).first(), band)
            for replacement in invoice.replacements.all():
                grown |= add_invoice(replacement, band)
        for application in (PaymentApplication.objects.using(using)
                            .filter(effective_date__gte=start,
                                    effective_date__lte=end)
                            .select_related("invoice", "payment")):
            if application.invoice_id is not None and application.invoice_id in invoices:
                if application.pk not in applications:
                    applications[application.pk] = application
                    grown = True
            elif application.invoice_id is not None:
                if add_invoice(application.invoice, "linked"):
                    grown = True
            if application.legacy_invoice_id is not None and application.legacy_invoice_id not in legacy:
                legacy[application.legacy_invoice_id] = (
                    LegacyInvoice.objects.using(using)
                    .filter(pk=application.legacy_invoice_id).first())
                grown = True
        for purchase in (ReimbursablePurchase.objects.using(using)
                         .prefetch_related("allocations").order_by("id")):
            if in_window(purchase.purchase_date):
                purchases.setdefault(purchase.pk, purchase)
                continue
            for allocation in purchase.allocations.all():
                if allocation.is_active and allocation.invoice_id in invoices:
                    if purchase.pk not in purchases:
                        purchases[purchase.pk] = purchase
                        grown = True
                    break
        for trip in MileageTrip.objects.using(using).prefetch_related("allocations").order_by("id"):
            if in_window(trip.trip_date):
                trips.setdefault(trip.pk, trip)
                continue
            for allocation in trip.allocations.all():
                if allocation.is_active and allocation.invoice_id in invoices:
                    if trip.pk not in trips:
                        trips[trip.pk] = trip
                        grown = True
                    break
        for week in WorkWeek.objects.using(using).order_by("id"):
            if week.service_start_date <= end and week.service_end_date >= start:
                weeks.setdefault(week.pk, week)
                continue
            for allocation in week.allocations.all():
                if allocation.is_active and allocation.invoice_id in invoices:
                    # Growth is recorded only when the scope actually gained a
                    # record. A linked record that is already in scope must not
                    # re-arm the closure pass: with a window that starts after
                    # the allocated work week (a May export of an April week
                    # billed on an invoice paid in May) the unguarded flag made
                    # this loop re-add the same week forever and the export
                    # never finished. Found by the M7-006 integrated run.
                    if week.pk not in weeks:
                        weeks[week.pk] = week
                        grown = True
                    break
        for payment in ClientPayment.objects.using(using).order_by("id"):
            if (in_window(payment.received_on) or in_window(payment.notice_date)
                    or in_window(_local_date(payment.recorded_at))):
                payments.setdefault(payment.pk, payment)
        for application in (PaymentApplication.objects.using(using)
                            .select_related("payment", "invoice").order_by("id")):
            linked = (application.payment_id in payments
                      or application.invoice_id in invoices
                      or application.legacy_invoice_id in legacy)
            if linked or in_window(application.effective_date):
                if application.pk not in applications:
                    applications[application.pk] = application
                    grown = True
                if application.payment_id is not None and application.payment_id not in payments:
                    payments[application.payment_id] = (ClientPayment.objects.using(using)
                                                        .filter(pk=application.payment_id).first())
                    grown = True
                if application.invoice_id is not None and application.invoice_id not in invoices:
                    if add_invoice(application.invoice, "linked"):
                        grown = True
        for capture in (ExpenseCapture.objects.using(using)
                        .select_related("funding_account", "linked_purchase").order_by("id")):
            if in_window(capture.capture_date):
                captures.setdefault(capture.pk, capture)
        for review in (ExpenseReview.objects.using(using)
                       .select_related("capture", "funding_account")):
            if review.capture_id in captures:
                continue
            for link in ctx["source_links"].get(("expense_capture", str(review.capture_id)), []):
                if link["entry_id"] is not None:
                    captures.setdefault(review.capture_id,
                                        ExpenseCapture.objects.using(using)
                                        .filter(pk=review.capture_id).first())
                    grown = True
        for _pk, (invoice, _band) in list(invoices.items()):
            for allocation in invoice.purchase_allocations.all():
                purchases.setdefault(allocation.purchase_id,
                                     ReimbursablePurchase.objects.using(using)
                                     .filter(pk=allocation.purchase_id).first())
            for allocation in invoice.mileage_allocations.all():
                trips.setdefault(allocation.trip_id,
                                 MileageTrip.objects.using(using)
                                 .filter(pk=allocation.trip_id).first())
            for allocation in invoice.allocations.all():
                weeks.setdefault(allocation.work_week_id,
                                 WorkWeek.objects.using(using)
                                 .filter(pk=allocation.work_week_id).first())

    for legacy_invoice in (LegacyInvoice.objects.using(using).order_by("id")):
        if (in_window(legacy_invoice.issue_date)
                or in_window(_local_date(legacy_invoice.created_at))):
            legacy.setdefault(legacy_invoice.pk, legacy_invoice)

    clients: dict = {}
    for invoice, _band in invoices.values():
        clients.setdefault(invoice.client_id, invoice.client)
    for payment in payments.values():
        if payment is not None:
            clients.setdefault(payment.client_id, payment.client)
    for purchase in purchases.values():
        if purchase is not None:
            clients.setdefault(purchase.client_id, purchase.client)
    for trip in trips.values():
        if trip is not None:
            clients.setdefault(trip.client_id, trip.client)
    for row in legacy.values():
        if row is not None:
            clients.setdefault(row.client_id, row.client)

    return {
        "invoices": invoices, "applications": applications, "payments": payments,
        "purchases": purchases, "trips": trips, "weeks": weeks,
        "captures": captures, "legacy": legacy, "clients": clients,
    }


# --- business package files -----------------------------------------------------


def _business_members(ctx: dict) -> list:
    """The business package's record files, in the order they are written."""
    builders = [
        _chart_file, _tracked_accounts_file, _opening_balances_file,
        _journal_entries_file, _journal_lines_file, _trial_balance_file,
        _trial_balance_totals_file, _clients_file, _work_weeks_file,
        _invoices_file, _invoice_versions_file, _invoice_line_items_file,
        _client_payments_file, _payment_applications_file,
        _payment_corrections_file, _correction_credits_file,
        _reimbursable_purchases_file, _mileage_trips_file,
        _expense_captures_file, _expense_reviews_file, _expense_corrections_file,
        _expense_refunds_file, _legacy_invoices_file, _reconciliations_file,
        _reconciliation_reviews_file, _statement_coverage_file,
        _coverage_reasons_file, _period_impacts_file, _unresolved_items_file,
        _month_reviews_file, _posting_lineage_file, _evidence_links_file,
        _evidence_manifest_file,
    ]
    members = [builder(ctx) for builder in builders]
    members.insert(27, _statement_imports_file(ctx, business_package=True))
    members.insert(28, _statement_import_rows_file(ctx, business_only=True))
    members.insert(29, _movement_claims_file(ctx, business_package=True))
    members.insert(30, _register_confirmations_file(ctx, business_package=True))
    return members


def _chart_file(ctx):
    rows = []
    parents = {account.pk: account.code for account in
               LedgerAccount.objects.using(ctx["using"])}
    for account in LedgerAccount.objects.using(ctx["using"]).order_by("code"):
        rows.append({
            "code": account.code, "label": account.label,
            "category": account.category, "role": account.role,
            "currency": account.currency,
            "parent_code": parents.get(account.parent_id),
            "source_account_id": account.source_account_id,
            "is_active": account.is_active, "posting_allowed": account.posting_allowed,
        })
    return _csv("chart_of_accounts.csv", [
        "code", "label", "category", "role", "currency", "parent_code",
        "source_account_id", "is_active", "posting_allowed"], rows)


def _tracked_accounts_file(ctx):
    scope = ctx["request"]["accounts"]
    accounts = {account.pk: account for account in
                FinancialAccount.objects.using(ctx["using"]).order_by("pk")}
    rows = []
    for group, entries in (("business", scope["business"]),
                           ("personal_funding", scope["personal_funding"]),
                           ("personal_excluded", scope["personal_excluded"])):
        for entry in entries:
            account = accounts.get(entry["id"])
            rows.append({
                "account_id": entry["id"], "name": entry["name"],
                "account_type": entry["type"], "ownership": entry["ownership"],
                "currency": entry["currency"],
                "is_active": entry["is_active"], "ledger_code": entry["ledger_code"],
                "scope_group": group,
                "business_activity_kinds": entry.get("business_activity_kinds", []),
                # A personal register's institution and card digits identify the
                # personal account itself; the business book has no need of them,
                # and the opt-in personal package carries them.
                "institution": (account.institution
                                if account and group == "business" else None),
                "last4": (account.last4 if account and group == "business" else None),
                # A balance is deliberately absent here: the default business
                # package excludes full personal balances (V1_PORTABILITY rule 6).
                "opening_balance_cents": (entry.get("opening_balance_cents")
                                          if group == "business" else None),
            })
    return _csv("tracked_accounts.csv", [
        "account_id", "name", "account_type", "ownership", "currency",
        "institution", "last4", "is_active", "ledger_code", "scope_group",
        "business_activity_kinds", "opening_balance_cents"], rows)


def _opening_balances_file(ctx):
    """Reviewed opening anchors and the balance-only bridge chains that carry a
    prior period into this window (V1_PORTABILITY item 4)."""
    using = ctx["using"]
    lineage = ctx["lineage"]
    rows = []
    for anchor in ctx["anchors"]:
        account = anchor["account"]
        if account.ownership != OWNERSHIP_BUSINESS:
            # A personal register's reviewed opening balance is a personal
            # figure: it belongs to the opt-in personal package, never to the
            # business book (V1_PORTABILITY rule 6).
            continue
        rows.append({
            "row_type": "opening_anchor", "account_id": account.pk,
            "account_name": account.name, "ownership": account.ownership,
            "ledger_code": f"FA-{account.pk}", "event_key": anchor["event_key"],
            "revision": anchor["revision"], "economic_date": anchor["economic_date"],
            "journal_entry_id": anchor["entry_id"], "has_journal": anchor["has_journal"],
            "entry_type": anchor["entry_type"],
            "balance_only_root_type": (lineage.get(anchor["entry_id"] or -1, {})
                                       .get("root_type")),
            "closing_balance_cents": anchor["closing_balance_cents"],
        })
    for entry_id, entry in sorted(ctx["facts"]["entries"].items()):
        if not entry["balance_only"] or entry["entry_type"] == JOURNAL_ENTRY_OPENING:
            continue
        root = lineage.get(entry_id, {})
        account_id = next((line["source_account_id"] for line in entry["lines"]
                           if line["source_account_id"] is not None), None)
        account = FinancialAccount.objects.using(using).filter(pk=account_id).first()
        if account is not None and account.ownership != OWNERSHIP_BUSINESS:
            continue  # a personal register's balance-only chain is not a business figure
        net = sum(line["signed_cents"] for line in entry["lines"]
                  if line["source_account_id"] == account_id)
        rows.append({
            "row_type": ("opening_bridge" if entry["entry_type"] == "bridge"
                         else f"balance_only_{entry['entry_type']}"),
            "account_id": account_id, "account_name": account.name if account else None,
            "ownership": account.ownership if account else None,
            "ledger_code": f"FA-{account_id}" if account_id is not None else None,
            "event_key": entry["event_key"], "revision": entry["revision"],
            "economic_date": entry["economic_date"], "journal_entry_id": entry_id,
            "has_journal": True, "entry_type": entry["entry_type"],
            "balance_only_root_type": root.get("root_type"),
            "closing_balance_cents": net,
        })
    rows.sort(key=lambda row: (row["economic_date"], row["event_key"],
                               str(row["journal_entry_id"])))
    return _csv("opening_balances.csv", [
        "row_type", "account_id", "account_name", "ownership", "ledger_code",
        "event_key", "revision", "economic_date", "journal_entry_id",
        "has_journal", "entry_type", "balance_only_root_type",
        "closing_balance_cents"], rows)


def _journal_entries_file(ctx):
    facts = ctx["facts"]
    sealed = _sealed_at_map(ctx)
    rows = []
    for entry_id, entry in _ordered_entries(facts):
        debit = sum(line["amount_cents"] for line in entry["lines"]
                    if line["direction"] == JOURNAL_DIRECTION_DEBIT)
        credit = sum(line["amount_cents"] for line in entry["lines"]
                     if line["direction"] == JOURNAL_DIRECTION_CREDIT)
        rows.append({
            "entry_id": entry_id, "entry_type": entry["entry_type"],
            "status": entry["status"], "band": ("period" if entry["in_period"]
                                                else "opening"),
            "economic_date": entry["economic_date"], "recorded_at": entry["recorded_at"],
            "sealed_at": sealed.get(entry_id),
            "actor": entry["actor"], "reason": entry["reason"],
            "currency": entry["currency"], "event_key": entry["event_key"],
            "revision": entry["revision"],
            "reverses_entry_id": entry["reverses_id"],
            "replaces_entry_id": entry["replaces_id"],
            "reversed_by_entry_ids": entry["reversed_by_ids"],
            "replaced_by_entry_ids": entry["replaced_by_ids"],
            "balance_only": entry["balance_only"],
            "balance_only_root_type": entry["balance_only_root_type"],
            "debit_total_cents": debit, "credit_total_cents": credit,
            "balanced": debit == credit,
            "source_refs": entry["source_refs"],
            "line_count": len(entry["lines"]),
        })
    return _csv("journal_entries.csv", [
        "entry_id", "entry_type", "status", "band", "economic_date", "recorded_at",
        "sealed_at", "actor", "reason", "currency", "event_key", "revision",
        "reverses_entry_id", "replaces_entry_id", "reversed_by_entry_ids",
        "replaced_by_entry_ids", "balance_only", "balance_only_root_type",
        "debit_total_cents", "credit_total_cents", "balanced", "source_refs",
        "line_count"], rows)


def _journal_lines_file(ctx):
    facts = ctx["facts"]
    rows = []
    for entry_id, entry in _ordered_entries(facts):
        for line in entry["lines"]:
            rows.append({
                "line_id": line["line_id"], "entry_id": entry_id,
                "band": ("period" if entry["in_period"] else "opening"),
                "economic_date": entry["economic_date"],
                "entry_type": entry["entry_type"],
                "code": line["code"], "label": line["label"],
                "category": line["category"], "role": line["role"],
                "source_account_id": line["source_account_id"],
                "direction": line["direction"], "amount_cents": line["amount_cents"],
                "signed_cents": line["signed_cents"], "currency": entry["currency"],
                "memo": line["memo"], "event_key": entry["event_key"],
                "reverses_entry_id": entry["reverses_id"],
                "replaces_entry_id": entry["replaces_id"],
            })
    return _csv("journal_lines.csv", [
        "line_id", "entry_id", "band", "economic_date", "entry_type", "code",
        "label", "category", "role", "source_account_id", "direction",
        "amount_cents", "signed_cents", "currency", "memo", "event_key",
        "reverses_entry_id", "replaces_entry_id"], rows)


def _ordered_entries(facts: dict) -> list:
    """Chronological, then by id: the same order the ledger reports read."""
    return sorted(facts["entries"].items(),
                  key=lambda item: (item[1]["economic_date"], item[0]))


def _sealed_at_map(ctx: dict) -> dict:
    """``sealed_at`` for every exported entry, read in one query."""
    entry_ids = list(ctx["facts"]["entries"])
    if not entry_ids:
        return {}
    return {pk: sealed_at for pk, sealed_at in
            JournalEntry.objects.using(ctx["using"])
            .filter(pk__in=entry_ids).values_list("pk", "sealed_at")}


def _trial_balance_file(ctx):
    rows = []
    for row in ctx["trial"]["accounts"]:
        rows.append(dict(row))
    return _csv("trial_balance.csv", [
        "code", "label", "category", "role", "source_account_id", "currency",
        "opening_debit_cents", "opening_credit_cents", "opening_balance_cents",
        "period_debit_cents", "period_credit_cents", "period_movement_cents",
        "movement_balance_cents", "ending_debit_cents", "ending_credit_cents",
        "ending_balance_cents", "debit_balance_cents", "credit_balance_cents",
        "entry_ids", "opening_entry_ids", "period_entry_ids",
        "balance_only_entry_ids"], rows)


def _trial_balance_totals_file(ctx):
    trial = ctx["trial"]
    rows = []
    for band in ("opening", "period", "ending"):
        totals = trial[f"{band}_totals"]
        rows.append({
            "band": band, "debit_cents": totals["debit_cents"],
            "credit_cents": totals["credit_cents"], "balanced": totals["balanced"],
            "debit_balance_total_cents": totals["debit_balance_total_cents"],
            "credit_balance_total_cents": totals["credit_balance_total_cents"],
            "balances_balanced": totals["balances_balanced"],
        })
    return _csv("trial_balance_totals.csv", [
        "band", "debit_cents", "credit_cents", "balanced",
        "debit_balance_total_cents", "credit_balance_total_cents",
        "balances_balanced"], rows)


def _document_link(row: dict | None) -> dict:
    """The three columns that connect a record to its archive member, without
    repeating the hash and size the record already carries."""
    citation = _attachment_citation(row)
    return {"attachment_id": citation["attachment_id"],
            "archive_path": citation["archive_path"],
            "evidence_status": citation["evidence_status"]}


def _attachment_map(ctx: dict, kind: str) -> dict:
    """``{source_id: attachment row}`` for one attachment kind, so an
    operational row can name the archive member that carries its document."""
    return {row["source_id"]: row for row in ctx["attachments"]
            if row["kind"] == kind}


def _attachment_citation(row: dict | None) -> dict:
    """The privacy-safe document citation an operational row exports: what the
    archive holds, or why it does not."""
    if row is None:
        return {"attachment_id": None, "archive_path": None,
                "evidence_status": "no stored file recorded",
                "recorded_sha256": None, "byte_length": None}
    return {
        "attachment_id": row["attachment_id"],
        "archive_path": row["archive_path"],
        "evidence_status": row["integrity_status"],
        "recorded_sha256": row["recorded_sha256"],
        "byte_length": row["observed_bytes"] or row["recorded_bytes"],
    }


def _clients_file(ctx):
    rows = []
    for pk in sorted(ctx["scope"]["clients"]):
        client = ctx["scope"]["clients"][pk]
        if client is None:
            continue
        rows.append({
            "client_id": client.pk, "name": client.name, "email": client.email,
            "postal_address": client.postal_address, "phone": client.phone,
            "contact_details": client.contact_details,
            "default_payment_term": client.default_payment_term,
            "late_payment_wording": client.late_payment_wording,
            "is_active": client.is_active,
            "created_at": client.created_at, "updated_at": client.updated_at,
        })
    return _csv("clients.csv", [
        "client_id", "name", "email", "postal_address", "phone",
        "contact_details", "default_payment_term", "late_payment_wording",
        "is_active", "created_at", "updated_at"], rows)


def _work_weeks_file(ctx):
    using = ctx["using"]
    weeks = ctx["scope"]["weeks"]
    allocated: dict = {}
    for allocation in (InvoiceWorkAllocation.objects.using(using)
                       .filter(work_week_id__in=list(weeks))
                       .prefetch_related("segments")):
        if not allocation.is_active:
            continue  # a released allocation is history, not this week's billing
        cents = sum(segment.line_cents for segment in allocation.segments.all()
                    if segment.is_current)
        hours = sum((segment.allocated_hours for segment in allocation.segments.all()
                     if segment.is_current), Decimal("0"))
        entry = allocated.setdefault(allocation.work_week_id,
                                     {"cents": 0, "hours": Decimal("0"),
                                      "invoice_ids": []})
        entry["cents"] += cents
        entry["hours"] += hours
        entry["invoice_ids"].append(allocation.invoice_id)
    rows = []
    for pk in sorted(weeks):
        week = weeks[pk]
        if week is None:
            continue
        entry = allocated.get(pk, {"cents": 0, "hours": Decimal("0"), "invoice_ids": []})
        rows.append({
            "work_week_id": week.pk, "engagement_id": week.engagement_id,
            "client_id": week.engagement.client_id if week.engagement_id else None,
            "client_name": (week.engagement.client.name
                            if week.engagement_id and week.engagement else None),
            "service_start_date": week.service_start_date,
            "service_end_date": week.service_end_date,
            "baseline_hours": week.baseline_hours, "status": week.status,
            "confirmed_at": week.confirmed_at,
            "allocated_cents": entry["cents"], "allocated_hours": entry["hours"],
            "allocated_invoice_ids": entry["invoice_ids"],
            "unbilled": not entry["invoice_ids"],
            "created_at": week.created_at, "updated_at": week.updated_at,
        })
    return _csv("work_weeks.csv", [
        "work_week_id", "engagement_id", "client_id", "client_name",
        "service_start_date", "service_end_date", "baseline_hours", "status",
        "confirmed_at", "allocated_cents", "allocated_hours",
        "allocated_invoice_ids", "unbilled", "created_at", "updated_at"], rows)


# What "is this a receivable on derived_as_of?" means for each dated lifecycle
# state. The live Receivables screen's own flag is a separate, separately named
# column (`current_active_receivable`): this one answers the window's last day.
# `undated` has no entry, so the cell stays blank: the record cannot say.
ACTIVE_RECEIVABLE_AS_OF = {ops.STATE_AWAITING: True, ops.STATE_SUBMITTED: True,
                           ops.STATE_HISTORICAL: False, ops.STATE_NOT_ISSUED: False}


def _invoices_file(ctx):
    as_of = ctx["window"]["end"]
    pdfs = _attachment_map(ctx, evidence.KIND_INVOICE_PDF)
    # The derived receivable columns are the accepted M7-003 *dated* reading, not
    # the live Receivables screen: an export states what the window's last day
    # looked like, so an application or receipt recorded after that day cannot be
    # folded into it (report_operations dated_lifecycle, "later_facts_apart").
    # The accepted reading is reused here rather than re-derived, so the archive
    # and the aging page cannot disagree about the same invoice.
    dated = ops.build_receivables_as_of(as_of, using=ctx["using"])
    dated_reading: dict = {}
    for section, state in ((ops.STATE_AWAITING, ops.STATE_AWAITING),
                           ("open_submitted", ops.STATE_SUBMITTED),
                           ("paid", ops.STATE_SUBMITTED)):
        for row in dated[section]:
            dated_reading[row["invoice"].pk] = (state, row)
    for row in dated["historical"]:
        dated_reading[row["invoice"].pk] = (ops.STATE_HISTORICAL, row)
    # What the dated reading could not use (an undated finalization, retraction,
    # void, reversal or receipt date, money recorded later, an invoice issued
    # after the as-of date) is named on the row and carried into
    # unresolved_items.csv instead of being quietly counted or quietly ignored.
    # Scope discipline: the dated reading scans the whole book, but this package
    # carries only the window's records and their links. A disclosed gap about a
    # record this package does not carry belongs to a wider export; naming it
    # here would put an unrelated out-of-window record into a narrow package.
    scope_invoices = set(ctx["scope"]["invoices"])
    scope_legacy = set(ctx["scope"]["legacy"])
    ctx["receivables_disclosures"] = [
        disclosure for disclosure in dated["disclosures"]
        if (disclosure.get("invoice_id") is not None
            and disclosure["invoice_id"] in scope_invoices)
        or (disclosure.get("legacy_id") is not None
            and disclosure["legacy_id"] in scope_legacy)]
    notes: dict = {}
    for disclosure in ctx["receivables_disclosures"]:
        if disclosure.get("invoice_id") is not None:
            notes.setdefault(disclosure["invoice_id"], []).append(disclosure)
    rows = []
    for pk in sorted(ctx["scope"]["invoices"]):
        invoice, band = ctx["scope"]["invoices"][pk]
        if invoice is None:
            continue
        read = dated_reading.get(pk)
        if read is None:
            # The dated reading declined to place this invoice at that date. Ask
            # the same accepted reading why rather than guessing from today's
            # fields: "not_issued" or "undated" is the archive's honest answer,
            # and the reason it names travels in the notes column.
            state = ops.classify_invoice_as_of(invoice, as_of)["state"]
            read_row = None
        else:
            state, read_row = read

        def dated_value(key: str):
            """The dated reading's own figure, or blank when it has none. The
            archive never fills a historical gap with the current-state
            projection: an invoice the reading could not classify, or one that
            had already left aging at that date, has no as-of payment status or
            aging bucket there, and inventing one would present today's facts as
            history. A blank cell is a stated gap, never a zero."""
            if read_row is not None and key in read_row:
                return read_row[key]
            return None

        versions = [{
            "version": pdf.version, "is_current": bool(pdf.is_current),
            "sha256": pdf.sha256_hex,
            "attachment_id": (pdfs.get(pdf.pk) or {}).get("attachment_id"),
        } for pdf in invoice.pdf_versions.all()]
        rows.append({
            "invoice_id": invoice.pk, "number": invoice.number,
            "status": invoice.status, "scope_band": band,
            "client_id": invoice.client_id, "client_name": invoice.client.name,
            "issue_date": invoice.issue_date, "due_date": invoice.due_date,
            "due_date_override": invoice.due_date_override,
            "finalized_at": invoice.finalized_at,
            "submission_date": invoice.submission_date,
            "submission_reference": invoice.submission_reference,
            "submitted_pdf_version": invoice.submitted_pdf_version,
            "payment_term_override": invoice.payment_term_override,
            "omit_late_wording": invoice.omit_late_wording,
            "late_wording_override": invoice.late_wording_override,
            "frozen_service_cents": invoice.frozen_service_cents,
            "frozen_reimbursements_cents": invoice.frozen_reimbursements_cents,
            "frozen_total_cents": invoice.frozen_total_cents,
            "replacement_for_invoice_id": invoice.replacement_for_id,
            "superseded_by_invoice_id": invoice.superseded_by_id,
            "correction_reason": invoice.correction_reason,
            "retracted_at": invoice.retracted_at,
            "retraction_reference": invoice.retraction_reference,
            "abandoned_at": invoice.abandoned_at,
            "rate_review_acknowledged_at": invoice.rate_review_acknowledged_at,
            "versions": versions,
            "derived_as_of": as_of,
            "derived_receivable_state": state,
            "derived_receivable_kind": (read_row or {}).get("kind") or "",
            "derived_total_cents": dated_value("total_cents"),
            "derived_applied_cents": dated_value("applied_cents"),
            "derived_balance_cents": dated_value("balance_cents"),
            "derived_payment_status": dated_value("payment_status"),
            "derived_payment_status_label": dated_value("payment_status_label"),
            "derived_awaiting_submission": dated_value("awaiting_submission"),
            # The shipped column name, kept. Its value is now the honest dated
            # answer — was this a receivable on `derived_as_of` — and a record the
            # reading could not date leaves it blank instead of borrowing today's
            # answer. Today's own flag is `current_active_receivable`, below.
            "derived_active_receivable": ACTIVE_RECEIVABLE_AS_OF.get(state),
            "derived_aging_bucket": dated_value("aging_bucket"),
            "derived_days_past_due_as_of_window_end": dated_value("days_past_due"),
            "derived_applications_after_window_end_cents": dated_value(
                "applications_after_as_of_cents"),
            "derived_applications_after_window_end_count": dated_value(
                "applications_after_as_of_count"),
            "derived_dated_reading": read is not None,
            "derived_dated_reading_notes": "; ".join(
                disclosure["kind_label"] for disclosure in notes.get(pk, [])),
            # A deliberately current-state field, named as one: what this invoice
            # is on the live Receivables screen today, never a claim about the
            # window's last day.
            "current_active_receivable": recv.is_active_receivable(invoice),
            "created_at": invoice.created_at, "updated_at": invoice.updated_at,
        })
    return _csv("invoices.csv", [
        "invoice_id", "number", "status", "scope_band", "client_id", "client_name",
        "issue_date", "due_date", "due_date_override", "finalized_at",
        "submission_date", "submission_reference", "submitted_pdf_version",
        "payment_term_override", "omit_late_wording", "late_wording_override",
        "frozen_service_cents", "frozen_reimbursements_cents",
        "frozen_total_cents", "replacement_for_invoice_id",
        "superseded_by_invoice_id", "correction_reason", "retracted_at",
        "retraction_reference", "abandoned_at", "rate_review_acknowledged_at",
        "versions", "derived_as_of", "derived_receivable_state",
        "derived_receivable_kind", "derived_total_cents", "derived_applied_cents",
        "derived_balance_cents", "derived_payment_status",
        "derived_payment_status_label", "derived_awaiting_submission",
        "derived_active_receivable", "derived_aging_bucket",
        "derived_days_past_due_as_of_window_end",
        "derived_applications_after_window_end_cents",
        "derived_applications_after_window_end_count", "derived_dated_reading",
        "derived_dated_reading_notes", "current_active_receivable",
        "created_at", "updated_at"], rows)


def _invoice_versions_file(ctx):
    rows = []
    for pk in sorted(ctx["scope"]["invoices"]):
        invoice, _band = ctx["scope"]["invoices"][pk]
        if invoice is None:
            continue
        pdfs = _attachment_map(ctx, evidence.KIND_INVOICE_PDF)
        for pdf in invoice.pdf_versions.order_by("version"):
            citation = _attachment_citation(pdfs.get(pdf.pk))
            rows.append({
                "invoice_id": invoice.pk, "invoice_number": invoice.number,
                "invoice_status": invoice.status, "version": pdf.version,
                "is_current_version": bool(pdf.is_current),
                "is_submitted_version": (invoice.submitted_pdf_version == pdf.version),
                "stored_filename": _basename(pdf.storage_path),
                "recorded_sha256": pdf.sha256_hex, "recorded_bytes": pdf.byte_length,
                "template_version": pdf.template_version,
                "created_at": pdf.created_at,
                **citation,
            })
    return _csv("invoice_versions.csv", [
        "invoice_id", "invoice_number", "invoice_status", "version",
        "is_current_version", "is_submitted_version", "stored_filename",
        "recorded_sha256", "recorded_bytes", "template_version", "created_at",
        "attachment_id", "archive_path", "evidence_status", "byte_length"], rows)


def _invoice_line_items_file(ctx):
    using = ctx["using"]
    invoice_ids = sorted(ctx["scope"]["invoices"])
    rows: list = []
    for allocation in (InvoiceWorkAllocation.objects.using(using)
                       .filter(invoice_id__in=invoice_ids)
                       .select_related("work_week", "invoice")
                       .prefetch_related("segments").order_by("id")):
        cents = sum(segment.line_cents for segment in allocation.segments.all()
                    if segment.is_current)
        hours = sum((segment.allocated_hours for segment in allocation.segments.all()
                     if segment.is_current), Decimal("0"))
        rates = [{"segment_id": segment.pk, "rate_id": segment.rate_id,
                  **({"day_kind": segment.day_kind} if segment.day_kind == "weekend" else {}),
                  "hourly_cents": segment.hourly_cents,
                  "allocated_hours": segment.allocated_hours,
                  "line_cents": segment.line_cents,
                  "is_current": bool(segment.is_current)}
                 for segment in allocation.segments.order_by("id")]
        week = allocation.work_week
        rows.append({
            "item_type": "work", "allocation_id": allocation.pk,
            "invoice_id": allocation.invoice_id, "is_active": allocation.is_active,
            "source_kind": "work_week", "source_id": allocation.work_week_id,
            "service_start_date": week.service_start_date if week else None,
            "service_end_date": week.service_end_date if week else None,
            "description": allocation.description_snapshot,
            "allocated_hours": hours, "line_cents": cents, "rates": rates,
            "created_at": allocation.created_at,
        })
    for allocation in (PurchaseAllocation.objects.using(using)
                       .filter(invoice_id__in=invoice_ids)
                       .select_related("purchase", "invoice").order_by("id")):
        purchase = allocation.purchase
        rows.append({
            "item_type": "purchase", "allocation_id": allocation.pk,
            "invoice_id": allocation.invoice_id, "is_active": allocation.is_active,
            "source_kind": "reimbursable_purchase", "source_id": allocation.purchase_id,
            "service_start_date": purchase.purchase_date if purchase else None,
            "service_end_date": None,
            "description": (f"{purchase.vendor or purchase.description}"
                            if purchase else ""),
            "allocated_hours": None, "line_cents": allocation.amount_cents_snapshot,
            "rates": [], "created_at": allocation.created_at,
        })
    for allocation in (MileageTripAllocation.objects.using(using)
                       .filter(invoice_id__in=invoice_ids)
                       .select_related("trip", "invoice").order_by("id")):
        trip = allocation.trip
        rows.append({
            "item_type": "mileage", "allocation_id": allocation.pk,
            "invoice_id": allocation.invoice_id, "is_active": allocation.is_active,
            "source_kind": "mileage_trip", "source_id": allocation.trip_id,
            "service_start_date": trip.trip_date if trip else None,
            "service_end_date": None,
            "description": (f"{trip.start_location} → {trip.destination}"
                            if trip else ""),
            "allocated_hours": None,
            "line_cents": None,
            "entered_miles_snapshot": allocation.entered_miles_snapshot,
            "rates": [allocation.pricing] if allocation.pricing else [], "created_at": allocation.created_at,
        })
    rows.sort(key=lambda row: (row["invoice_id"], row["item_type"], row["allocation_id"]))
    return _csv("invoice_line_items.csv", [
        "item_type", "allocation_id", "invoice_id", "is_active", "source_kind",
        "source_id", "service_start_date", "service_end_date", "description",
        "allocated_hours", "line_cents", "entered_miles_snapshot", "rates",
        "created_at"], rows)


def _client_payments_file(ctx):
    rows = []
    for pk in sorted(ctx["scope"]["payments"]):
        payment = ctx["scope"]["payments"][pk]
        if payment is None:
            continue
        links = _entry_facts_for(
            ctx["source_links"].get(("m3_receipt", str(payment.pk)), []))
        classification = getattr(payment, "classification", None)
        rows.append({
            "payment_id": payment.pk, "client_id": payment.client_id,
            "client_name": payment.client.name if payment.client_id else None,
            "request_id": payment.request_id, "amount_cents": payment.amount_cents,
            "currency": payment.currency, "status": payment.status,
            "notice_date": payment.notice_date, "received_on": payment.received_on,
            "bank_posted_on": payment.bank_posted_on,
            "destination_account_id": payment.destination_account_id,
            "destination_account_name": (payment.destination_account.name
                                         if payment.destination_account_id else None),
            "destination_ownership": (payment.destination_account.ownership
                                      if payment.destination_account_id else None),
            "reference": payment.reference, "evidence_note": payment.evidence_note,
            "consumed_cents": payment.consumed_cents,
            "reserved_cents": payment.reserved_cents,
            "recorded_by": payment.recorded_by, "recorded_at": payment.recorded_at,
            "confirmed_at": payment.confirmed_at, "confirmed_by": payment.confirmed_by,
            "needs_review": payment.needs_review, "review_note": payment.review_note,
            "duplicate_of_payment_id": payment.duplicate_of_id,
            "reversal_of_payment_id": payment.reversal_of_id,
            "reversed_at": payment.reversed_at,
            "purpose_classification": classification.purpose if classification else None,
            "purpose_reviewed_by": classification.reviewed_by if classification else None,
            "purpose_reviewed_on": classification.reviewed_on if classification else None,
            "journal_entry_ids": links["entry_ids"],
            "posting_event_keys": links["event_keys"],
        })
    return _csv("client_payments.csv", [
        "payment_id", "client_id", "client_name", "request_id", "amount_cents",
        "currency", "status", "notice_date", "received_on", "bank_posted_on",
        "destination_account_id", "destination_account_name",
        "destination_ownership", "reference", "evidence_note", "consumed_cents",
        "reserved_cents", "recorded_by", "recorded_at", "confirmed_at",
        "confirmed_by", "needs_review", "review_note", "duplicate_of_payment_id",
        "reversal_of_payment_id", "reversed_at", "purpose_classification",
        "purpose_reviewed_by", "purpose_reviewed_on", "journal_entry_ids",
        "posting_event_keys"], rows)


def _payment_applications_file(ctx):
    rows = []
    for pk in sorted(ctx["scope"]["applications"]):
        application = ctx["scope"]["applications"][pk]
        if application is None:
            continue
        invoice = application.invoice
        rows.append({
            "application_id": application.pk, "payment_id": application.payment_id,
            "invoice_id": application.invoice_id,
            "invoice_number": invoice.number if invoice else None,
            "legacy_invoice_id": application.legacy_invoice_id,
            "invoice_pdf_version": application.invoice_pdf_version,
            "amount_cents": application.amount_cents,
            "effective_date": application.effective_date, "status": application.status,
            "actor": application.actor, "created_at": application.created_at,
            "reversed_at": application.reversed_at,
            "component_review_status": application.component_review_status,
            "service_cents": application.service_cents,
            "reimbursement_cents": application.reimbursement_cents,
            "mileage_cents": application.mileage_cents,
            "component_note": application.component_note,
            "funding_kind": application.funding_kind,
            "correction_credit_id": application.correction_credit_id,
            "request_id": application.request_id,
            "journal_entry_ids": _entry_facts_for(
                ctx["source_links"].get(("m3_application", str(application.pk)),
                                        []))["entry_ids"],
        })
    return _csv("payment_applications.csv", [
        "application_id", "payment_id", "invoice_id", "invoice_number",
        "legacy_invoice_id", "invoice_pdf_version", "amount_cents",
        "effective_date", "status", "actor", "created_at", "reversed_at",
        "component_review_status", "service_cents", "reimbursement_cents", "mileage_cents",
        "component_note", "funding_kind", "correction_credit_id", "request_id",
        "journal_entry_ids"], rows)


def _payment_corrections_file(ctx):
    application_ids = sorted(ctx["scope"]["applications"])
    rows = []
    for correction in (PaymentCorrection.objects.using(ctx["using"])
                       .filter(application_id__in=application_ids)
                       .select_related("application", "payment").order_by("id")):
        rows.append({
            "correction_id": correction.pk, "application_id": correction.application_id,
            "payment_id": correction.payment_id, "field": correction.field,
            "previous_value": correction.previous_value,
            "new_value": correction.new_value, "reason": correction.reason,
            "actor": correction.actor, "created_at": correction.created_at,
        })
    return _csv("payment_application_corrections.csv", [
        "correction_id", "application_id", "payment_id", "field", "previous_value",
        "new_value", "reason", "actor", "created_at"], rows)


def _correction_credits_file(ctx):
    payment_ids = sorted(ctx["scope"]["payments"])
    rows = []
    for credit in (CorrectionCredit.objects.using(ctx["using"])
                   .filter(payment_id__in=payment_ids)
                   .select_related("payment", "proposal").order_by("id")):
        rows.append({
            "credit_id": credit.pk, "payment_id": credit.payment_id,
            "proposal_id": credit.proposal_id, "amount_cents": credit.amount_cents,
            "remaining_cents": credit.remaining_cents,
            "ledger_entry_id": credit.ledger_entry_id,
            "created_at": credit.created_at, "updated_at": credit.updated_at,
        })
    return _csv("correction_credits.csv", [
        "credit_id", "payment_id", "proposal_id", "amount_cents",
        "remaining_cents", "ledger_entry_id", "created_at", "updated_at"], rows)


def _reimbursable_purchases_file(ctx):
    receipts = _attachment_map(ctx, evidence.KIND_PURCHASE_RECEIPT)
    rows = []
    for pk in sorted(ctx["scope"]["purchases"]):
        purchase = ctx["scope"]["purchases"][pk]
        if purchase is None:
            continue
        active = next((allocation for allocation in purchase.allocations.all()
                       if allocation.is_active), None)
        citations = [_attachment_citation(receipts.get(receipt.pk))
                     for receipt in purchase.receipts.order_by("id")]
        rows.append({
            "purchase_id": purchase.pk, "client_id": purchase.client_id,
            "client_name": purchase.client.name if purchase.client_id else None,
            "engagement_id": purchase.engagement_id,
            "purchase_date": purchase.purchase_date, "vendor": purchase.vendor,
            "description": purchase.description, "amount_cents": purchase.amount_cents,
            "business_purpose": purchase.business_purpose,
            "payment_source_hint": purchase.payment_source_hint,
            "allocated_invoice_id": active.invoice_id if active else None,
            "allocated_cents": active.amount_cents_snapshot if active else None,
            "linked_capture_id": (purchase.expense_capture.pk
                                  if getattr(purchase, "expense_capture", None) else None),
            "legacy_invoice_ids": [row.pk for row in purchase.legacy_invoices.all()],
            "evidence": citations,
            "created_at": purchase.created_at, "updated_at": purchase.updated_at,
        })
    return _csv("reimbursable_purchases.csv", [
        "purchase_id", "client_id", "client_name", "engagement_id",
        "purchase_date", "vendor", "description", "amount_cents",
        "business_purpose", "payment_source_hint", "allocated_invoice_id",
        "allocated_cents", "linked_capture_id", "legacy_invoice_ids", "evidence",
        "created_at", "updated_at"], rows)


def _mileage_trips_file(ctx):
    rows = []
    for pk in sorted(ctx["scope"]["trips"]):
        trip = ctx["scope"]["trips"][pk]
        if trip is None:
            continue
        active = next((allocation for allocation in trip.allocations.all()
                       if allocation.is_active), None)
        rows.append({
            "trip_id": trip.pk, "client_id": trip.client_id,
            "client_name": trip.client.name if trip.client_id else None,
            "engagement_id": trip.engagement_id, "trip_date": trip.trip_date,
            "start_location": trip.start_location, "destination": trip.destination,
            "purpose": trip.purpose, "entered_miles": trip.entered_miles,
            "odometer_start": trip.odometer_start, "odometer_end": trip.odometer_end,
            "allocated_invoice_id": active.invoice_id if active else None,
            "entered_miles_snapshot": (active.entered_miles_snapshot if active else None),
            "legacy_invoice_ids": [row.pk for row in trip.legacy_invoices.all()],
            "created_at": trip.created_at, "updated_at": trip.updated_at,
        })
    return _csv("mileage_trips.csv", [
        "trip_id", "client_id", "client_name", "engagement_id", "trip_date",
        "start_location", "destination", "purpose", "entered_miles",
        "odometer_start", "odometer_end", "allocated_invoice_id",
        "entered_miles_snapshot", "legacy_invoice_ids", "created_at",
        "updated_at"], rows)


def _capture_receipt_map(ctx: dict) -> dict:
    """``{capture_id: [attachment row]}`` for expense-capture receipts."""
    grouped: dict = {}
    for row in ctx["attachments"]:
        if row["kind"] != evidence.KIND_EXPENSE_RECEIPT:
            continue
        grouped.setdefault(row["capture_id"], []).append(row)
    return grouped


def _expense_captures_file(ctx):
    """Reviewed captures with a business part, and captures still awaiting
    review. A capture the owner reviewed as wholly personal is a personal-only
    row and stays out of the business package (V1_PORTABILITY rule 6)."""
    using = ctx["using"]
    captures = ctx["scope"]["captures"]
    receipts = _capture_receipt_map(ctx)
    reviews = {review.capture_id: review for review in
               ExpenseReview.objects.using(using)
               .filter(capture_id__in=list(captures))}
    rows = []
    for pk in sorted(captures):
        capture = captures[pk]
        if capture is None:
            continue
        review = reviews.get(pk)
        if review is not None and review.business_cents == 0:
            continue  # personal-only row: excluded from the business package
        personal_funded = (capture.funding_account_id is not None
                           and capture.funding_account.ownership != OWNERSHIP_BUSINESS)
        links = _entry_facts_for(
            ctx["source_links"].get(("expense_capture", str(capture.pk)), []))
        rows.append({
            "capture_id": capture.pk, "capture_token": capture.capture_token,
            "capture_date": capture.capture_date,
            "vendor": capture.vendor, "description": capture.description,
            # A capture funded on a personal register keeps its full capture
            # amount and any personal split as personal-register detail: only its
            # confirmed business portion travels in the business book, and those
            # figures stay with the opt-in personal package. A wholly business
            # expense on a personal card has no personal split, but its reviewed
            # business portion is still shown as reviewed_business_cents.
            "amount_cents": (None if personal_funded else capture.amount_cents),
            "currency": capture.currency,
            "business_purpose": capture.business_purpose,
            "category_id": capture.category_id,
            "category_name": capture.category.name if capture.category_id else None,
            "payment_source_id": capture.payment_source_id,
            "payment_source_name": (capture.payment_source.name
                                    if capture.payment_source_id else None),
            "funding_account_id": capture.funding_account_id,
            "funding_account_name": (capture.funding_account.name
                                     if capture.funding_account_id else None),
            "funding_ownership": (capture.funding_account.ownership
                                  if capture.funding_account_id else None),
            "linked_purchase_id": capture.linked_purchase_id,
            "review_status": capture.review_status,
            "classification": review.classification if review else None,
            "reviewed_business_cents": review.business_cents if review else None,
            "reviewed_personal_cents": (
                None if personal_funded
                else review.personal_cents if review else None),
            "personal_amount_withheld_reason": (
                "the capture's full amount and personal split are personal-"
                "register detail; only the confirmed business portion is a "
                "business figure (V1_PORTABILITY rule 6)"
                if personal_funded else None),
            "review_event_key": review.event_key if review else None,
            "review_revision": review.revision if review else None,
            "posting_record_id": review.posting_record_id if review else None,
            "journal_entry_ids": links["entry_ids"],
            "posting_event_keys": links["event_keys"],
            "evidence": [_attachment_citation(row) for row in receipts.get(pk, [])],
            "created_at": capture.created_at, "updated_at": capture.updated_at,
        })
    return _csv("expense_captures.csv", [
        "capture_id", "capture_token", "capture_date", "vendor", "description",
        "amount_cents", "currency", "business_purpose", "category_id",
        "category_name", "payment_source_id", "payment_source_name",
        "funding_account_id", "funding_account_name", "funding_ownership",
        "linked_purchase_id", "review_status", "classification",
        "reviewed_business_cents", "reviewed_personal_cents",
        "personal_amount_withheld_reason", "review_event_key",
        "review_revision", "posting_record_id", "journal_entry_ids",
        "posting_event_keys", "evidence", "created_at", "updated_at"], rows)


def _expense_reviews_file(ctx):
    using = ctx["using"]
    capture_ids = sorted(ctx["scope"]["captures"])
    rows = []
    for review in (ExpenseReview.objects.using(using)
                   .filter(capture_id__in=capture_ids)
                   .select_related("capture", "funding_account", "expense_ledger")
                   .order_by("id")):
        if review.business_cents == 0:
            continue  # personal-only decision: personal package carries it
        personal_funded = review.funding_ownership != OWNERSHIP_BUSINESS
        rows.append({
            "review_id": review.pk, "capture_id": review.capture_id,
            "capture_amount_cents": (None if personal_funded
                                     else review.capture_amount_cents),
            "currency": review.currency, "classification": review.classification,
            "business_cents": review.business_cents,
            "personal_cents": (None if personal_funded else review.personal_cents),
            "personal_amount_withheld_reason": (
                "the capture amount and personal split of a personally funded "
                "expense are personal-register detail; only the confirmed "
                "business portion is a business figure (V1_PORTABILITY rule 6)"
                if personal_funded else None),
            "funding_account_id": review.funding_account_id,
            "funding_account_name": review.funding_account.name,
            "funding_ownership": review.funding_ownership,
            "expense_ledger_code": (review.expense_ledger.code
                                    if review.expense_ledger_id else None),
            "expense_ledger_label": (review.expense_ledger.label
                                     if review.expense_ledger_id else None),
            "no_business_posting": review.no_business_posting,
            "preview_digest": review.preview_digest, "event_key": review.event_key,
            "revision": review.revision, "posting_record_id": review.posting_record_id,
            "journal_entry_ids": _entry_facts_for(
                ctx["source_links"].get(("expense_capture", str(review.capture_id)),
                                        []))["entry_ids"],
            "reviewed_by": review.reviewed_by, "reviewed_at": review.reviewed_at,
            "note": (None if personal_funded else review.note),
        })
    return _csv("expense_reviews.csv", [
        "review_id", "capture_id", "capture_amount_cents", "currency",
        "classification", "business_cents", "personal_cents",
        "personal_amount_withheld_reason", "funding_account_id",
        "funding_account_name", "funding_ownership",
        "expense_ledger_code", "expense_ledger_label", "no_business_posting",
        "preview_digest", "event_key", "revision", "posting_record_id",
        "journal_entry_ids", "reviewed_by", "reviewed_at", "note"], rows)


def _expense_corrections_file(ctx):
    using = ctx["using"]
    capture_ids = sorted(ctx["scope"]["captures"])
    start, end = ctx["window"]["start"], ctx["window"]["end"]
    rows = []
    corrections = (ExpenseCorrection.objects.using(using)
                   .filter(Q(review__capture_id__in=capture_ids)
                           | Q(effective_date__gte=start, effective_date__lte=end))
                   .select_related("review", "review__capture", "funding_account",
                                   "expense_ledger", "posting_record")
                   .order_by("id"))
    for correction in corrections:
        capture = correction.review.capture if correction.review_id else None
        if (correction.review_id and correction.review.business_cents == 0
                and correction.business_cents == 0):
            continue  # a wholly personal re-split is a personal-only row
        personal_funded = correction.funding_ownership != OWNERSHIP_BUSINESS
        rows.append({
            "correction_id": correction.pk, "request_id": correction.request_id,
            "review_id": correction.review_id,
            "capture_id": correction.review.capture_id if correction.review_id else None,
            "capture_date": capture.capture_date if capture else None,
            "classification": correction.classification,
            "effective_date": correction.effective_date,
            # The re-split's total and its personal side are personal-register
            # detail when the purchase was funded personally; only the corrected
            # business part is a business figure (V1_PORTABILITY rule 6).
            "amount_cents": None if personal_funded else correction.amount_cents,
            "business_cents": correction.business_cents,
            "personal_cents": None if personal_funded else correction.personal_cents,
            "personal_amount_withheld_reason": (
                "the purchase total and personal side of a personally funded "
                "re-split are personal-register detail; only the corrected "
                "business part is a business figure (V1_PORTABILITY rule 6)"
                if personal_funded else None),
            "funding_account_id": correction.funding_account_id,
            "funding_account_name": (correction.funding_account.name
                                     if correction.funding_account_id else None),
            "funding_ownership": correction.funding_ownership,
            "expense_ledger_code": (correction.expense_ledger.code
                                    if correction.expense_ledger_id else None),
            "actor": correction.actor, "reason": correction.reason,
            "preview_digest": correction.preview_digest,
            "posting_record_id": correction.posting_record_id,
            "target_posting_record_id": correction.target_posting_id,
            "journal_entry_ids": _entry_facts_for(
                ctx["source_links"].get(
                    ("expense_capture", str(correction.review.capture_id)),
                    []))["entry_ids"] if correction.review_id else [],
            "recorded_at": correction.recorded_at,
        })
    return _csv("expense_corrections.csv", [
        "correction_id", "request_id", "review_id", "capture_id", "capture_date",
        "classification", "effective_date", "amount_cents", "business_cents",
        "personal_cents", "personal_amount_withheld_reason", "funding_account_id",
        "funding_account_name", "funding_ownership", "expense_ledger_code", "actor",
        "reason", "preview_digest", "posting_record_id", "target_posting_record_id",
        "journal_entry_ids", "recorded_at"], rows)


def _expense_refunds_file(ctx):
    using = ctx["using"]
    capture_ids = sorted(ctx["scope"]["captures"])
    start, end = ctx["window"]["start"], ctx["window"]["end"]
    rows = []
    refunds = (ExpenseRefund.objects.using(using)
               .filter(Q(review__capture_id__in=capture_ids)
                       | Q(received_on__gte=start, received_on__lte=end))
               .select_related("review", "review__capture", "destination_account")
               .order_by("id"))
    for refund in refunds:
        capture = refund.review.capture if refund.review_id else None
        if refund.business_cents == 0 and (capture is None
                                           or refund.personal_cents == refund.amount_cents):
            continue  # personal-only row
        personal_funded = (capture is not None and capture.funding_account_id is not None
                           and capture.funding_account.ownership != OWNERSHIP_BUSINESS)
        rows.append({
            "refund_id": refund.pk, "request_id": refund.request_id,
            "review_id": refund.review_id,
            "capture_id": refund.review.capture_id if refund.review_id else None,
            "received_on": refund.received_on,
            "destination_account_id": refund.destination_account_id,
            "destination_account_name": (refund.destination_account.name
                                         if refund.destination_account_id else None),
            # A refund of a personally funded purchase returns money to a personal
            # register: its total and personal side are personal-register detail.
            "amount_cents": None if personal_funded else refund.amount_cents,
            "business_cents": refund.business_cents,
            "personal_cents": None if personal_funded else refund.personal_cents,
            "personal_amount_withheld_reason": (
                "the refund total and personal side of a personally funded "
                "purchase are personal-register detail; only the business side "
                "is a business figure (V1_PORTABILITY rule 6)"
                if personal_funded else None),
            "currency": refund.currency,
            "billing_review_required": refund.billing_review_required,
            "evidence": refund.evidence, "actor": refund.actor, "reason": refund.reason,
            "preview_digest": refund.preview_digest,
            "posting_record_id": refund.posting_record_id,
            "original_posting_record_id": refund.original_posting_id,
            "recorded_at": refund.recorded_at,
        })
    return _csv("expense_refunds.csv", [
        "refund_id", "request_id", "review_id", "capture_id", "received_on",
        "destination_account_id", "destination_account_name", "amount_cents",
        "business_cents", "personal_cents", "personal_amount_withheld_reason",
        "currency", "billing_review_required", "evidence", "actor", "reason",
        "preview_digest", "posting_record_id", "original_posting_record_id",
        "recorded_at"], rows)


def _legacy_invoices_file(ctx):
    rows = []
    for pk in sorted(ctx["scope"]["legacy"]):
        legacy = ctx["scope"]["legacy"][pk]
        if legacy is None:
            continue
        rows.append({
            "legacy_invoice_id": legacy.pk, "client_id": legacy.client_id,
            "client_name": legacy.client.name if legacy.client_id else None,
            "original_id": legacy.original_id, "number": legacy.number,
            "issue_date": legacy.issue_date, "due_date": legacy.due_date,
            "original_total_cents": legacy.original_total_cents,
            "known_balance_cents": legacy.known_balance_cents,
            "externally_settled": legacy.externally_settled,
            "payment_history_unknown": legacy.payment_history_unknown,
            "evidence_source": legacy.evidence_source,
            "evidence_label": legacy.evidence_label,
            "reviewed_at": legacy.reviewed_at, "reviewer": legacy.reviewer,
            "document_sha256": legacy.document_sha256,
            "document_size": legacy.document_size, "notes": legacy.notes,
            "covered_purchase_ids": [row.pk for row in legacy.covered_purchases.all()],
            "covered_trip_ids": [row.pk for row in legacy.covered_trips.all()],
            "created_at": legacy.created_at, "updated_at": legacy.updated_at,
        })
    return _csv("legacy_invoices.csv", [
        "legacy_invoice_id", "client_id", "client_name", "original_id", "number",
        "issue_date", "due_date", "original_total_cents", "known_balance_cents",
        "externally_settled", "payment_history_unknown", "evidence_source",
        "evidence_label", "reviewed_at", "reviewer", "document_sha256",
        "document_size", "notes", "covered_purchase_ids", "covered_trip_ids",
        "created_at", "updated_at"], rows)


def _scoped_accounts(ctx: dict) -> list:
    """Every tracked account the export request names, with its scope group."""
    scope = ctx["request"]["accounts"]
    return ([("business", row) for row in scope["business"]]
            + [("personal_funding", row) for row in scope["personal_funding"]]
            + [("personal_excluded", row) for row in scope["personal_excluded"]])


def _business_scoped_accounts(ctx: dict) -> list:
    """The accounts a business-package detail file may describe. A personal
    funding account contributes privacy-safe coverage facts (dates, status,
    reason) because the accepted M7-001 rule requires them; a personal-only
    account contributes no rows or metadata to the business book at all
    (V1_PORTABILITY rule 6)."""
    return [(group, account) for group, account in _scoped_accounts(ctx)
            if group != "personal_excluded"]



def _reconciliations_file(ctx):
    rows = []
    for group, account in _business_scoped_accounts(ctx):
        start, end = ctx["window"]["start"], ctx["window"]["end"]
        periods = (StatementReconciliation.objects.using(ctx["using"])
                   .filter(account_id=account["id"],
                           period_start__lte=end, period_end__gte=start)
                   .select_related("account")
                   .order_by("period_start", "id"))
        personal = group != "business"
        for period in periods:
            reviews = period.reconciliation_reviews.all()
            prior = period.prior_review or {}
            rows.append({
                "reconciliation_id": period.pk, "account_id": period.account_id,
                "account_name": period.account.name,
                "ownership": period.account.ownership, "scope_group": group,
                "period_start": period.period_start, "period_end": period.period_end,
                "status": period.status, "reviewed_by": period.reviewed_by,
                "reviewed_at": period.reviewed_at, "locked_at": period.locked_at,
                "prior_review_retained": bool(prior),
                "prior_review_status": prior.get("status"),
                "prior_reviewed_by": prior.get("reviewed_by"),
                "prior_reviewed_at": prior.get("reviewed_at"),
                # A personal register's checkpoint note is the owner's own words
                # about that register; it is withheld from the business book and
                # travels only in the opt-in personal package.
                "prior_review_note": (None if personal else prior.get("note")),
                "note": (None if personal else period.note),
                "personal_note_withheld_reason": (
                    "a personal register's reconciliation note is personal "
                    "detail (V1_PORTABILITY rule 6)" if personal else None),
                "review_count": len(reviews),
                "review_revision_ids": [review.pk for review in reviews],
                "evidence_ids": sorted({str(review.evidence.evidence_id)
                                        for review in reviews if review.evidence_id}),
            })
    rows.sort(key=lambda row: (row["account_id"], row["period_start"],
                               row["reconciliation_id"]))
    return _csv("statement_reconciliations.csv", [
        "reconciliation_id", "account_id", "account_name", "ownership",
        "scope_group", "period_start", "period_end", "status", "reviewed_by",
        "reviewed_at", "locked_at", "prior_review_retained", "prior_review_status",
        "prior_reviewed_by", "prior_reviewed_at", "prior_review_note", "note",
        "personal_note_withheld_reason", "review_count", "review_revision_ids",
        "evidence_ids"], rows)


def _reconciliation_reviews_file(ctx):
    rows = []
    for group, account in _business_scoped_accounts(ctx):
        start, end = ctx["window"]["start"], ctx["window"]["end"]
        reviews = (StatementReconciliationReview.objects.using(ctx["using"])
                   .filter(reconciliation__account_id=account["id"],
                           reconciliation__period_start__lte=end,
                           reconciliation__period_end__gte=start)
                   .select_related("reconciliation", "evidence")
                   .order_by("reconciliation__period_start", "revision"))
        personal = group != "business"
        for review in reviews:
            snapshot = review.snapshot or {}
            statement = snapshot.get("statement") or {}
            rows.append({
                "review_id": review.pk, "review_uuid": str(review.review_id),
                "reconciliation_id": review.reconciliation_id,
                "account_id": review.reconciliation.account_id,
                "account_name": review.reconciliation.account.name,
                "ownership": review.reconciliation.account.ownership,
                "scope_group": group,
                "period_start": review.reconciliation.period_start,
                "period_end": review.reconciliation.period_end,
                "revision": review.revision, "reviewer": review.reviewer,
                "reviewed_at": review.reviewed_at,
                # A personal register's own statement balance, statement file
                # name, saved coverage ranges, raw evidence lineage and the
                # owner's confirmation words are personal detail. They are
                # withheld from the business book; the privacy-safe link that
                # stays is the evidence identity, without the private file hash.
                "review_reason": (None if personal else review.review_reason),
                "statement_balance_cents": (
                    None if personal else statement.get("balance_cents")),
                "evidence_id": (str(review.evidence.evidence_id)
                                if review.evidence_id else None),
                "evidence_filename": (
                    None if personal
                    else (review.evidence.original_filename
                          if review.evidence_id else None)),
                "evidence_sha256": (review.evidence.file_sha256
                                    if review.evidence_id and not personal else None),
                "coverage_ranges": (None if personal
                                    else snapshot.get("coverage_ranges")),
                "preview_digest": review.preview_digest,
                "request_fingerprint": review.request_fingerprint,
                "evidence_lineage": (None if personal
                                     else review.evidence_lineage),
                "personal_metadata_withheld_reason": (
                    "a personal register's statement balance, statement file "
                    "name, coverage ranges, evidence lineage and confirmation "
                    "words and file hash are personal detail; the evidence "
                    "identity remains (V1_PORTABILITY rule 6)" if personal else None),
                "created_at": review.created_at,
            })
    return _csv("statement_reconciliation_reviews.csv", [
        "review_id", "review_uuid", "reconciliation_id", "account_id",
        "account_name", "ownership", "scope_group", "period_start", "period_end",
        "revision", "reviewer", "reviewed_at", "review_reason",
        "statement_balance_cents", "evidence_id", "evidence_filename",
        "evidence_sha256", "coverage_ranges", "preview_digest",
        "request_fingerprint", "evidence_lineage",
        "personal_metadata_withheld_reason", "created_at"], rows)


def _statement_coverage_file(ctx):
    rows = []
    for row in ctx["coverage"]["accounts"]:
        if row["scope_group"] == "personal_excluded":
            # A personal-only account contributes no coverage row or metadata to
            # the business book; the opt-in personal package carries it.
            continue
        bounds = row.get("coverage_bounds") or {}
        reviewed_periods = _privacy_safe_reviewed_periods(
            row["reviewed_periods"], personal=row["ownership"] != "business")
        rows.append({
            "account_id": row["id"], "account_name": row["name"],
            "account_type": row["type"], "ownership": row["ownership"],
            "scope_group": row["scope_group"], "ledger_code": row["ledger_code"],
            "triggers_coverage": row["triggers_coverage"],
            "checkpoint_status": row["checkpoint_status"],
            "checkpoint_reason": row["checkpoint_reason"],
            "verified_ranges": row["verified_ranges"],
            "verified_range_overlaps": row["verified_range_overlaps"],
            "gaps": row["gaps"], "day_summary": row["day_summary"],
            "reviewed_periods": reviewed_periods,
            "business_activity_kinds": row["business_activity_kinds"],
            "activity_in_window": row["activity_in_window"],
            "requested_range_fully_covered": bounds.get("requested_range_fully_covered"),
            "earliest_verified_forward_date": bounds.get("earliest_verified_forward_date"),
            "latest_verified_forward_date": bounds.get("latest_verified_forward_date"),
            "earliest_reconstructed_date": bounds.get("earliest_reconstructed_date"),
            "latest_reconstructed_date": bounds.get("latest_reconstructed_date"),
            "checkpoint_anchor_date": bounds.get("checkpoint_anchor_date"),
            "knowledge_at": row.get("knowledge_at"),
        })
    return _csv("statement_coverage.csv", [
        "account_id", "account_name", "account_type", "ownership", "scope_group",
        "ledger_code", "triggers_coverage", "checkpoint_status",
        "checkpoint_reason", "verified_ranges", "verified_range_overlaps", "gaps",
        "day_summary", "reviewed_periods", "business_activity_kinds",
        "activity_in_window", "requested_range_fully_covered",
        "earliest_verified_forward_date", "latest_verified_forward_date",
        "earliest_reconstructed_date", "latest_reconstructed_date",
        "checkpoint_anchor_date", "knowledge_at"], rows)


def _privacy_safe_reviewed_periods(periods: list, *, personal: bool) -> list:
    """A personal register's reviewed periods carry coverage dates and status
    the accepted M7-001 rule requires, but the owner's own confirmation words
    recorded on each review are personal detail. For a personal account the
    free-text reason is dropped from the nested metadata; dates, stable ids,
    statuses and counts stay."""
    if not personal:
        return periods
    safe = []
    for period in periods:
        row = dict(period)
        row["latest_review_reason"] = None
        safe.append(row)
    return safe


def _coverage_reasons_file(ctx):
    rows = []
    for scope_label, coverage in (("selected_window", ctx["coverage"]),
                                  ("cumulative_history", ctx["cumulative"])):
        for reason in coverage["reasons"]:
            if reason.get("scope_group") == "personal_excluded":
                # A personal-only register contributes no coverage row or reason
                # to the business book: it never carried business activity, and
                # the opt-in personal package describes it (V1_PORTABILITY rule 6).
                continue
            rows.append({
                "coverage_scope": scope_label, "kind": reason["kind"],
                "account_id": reason.get("account_id"),
                "account_name": reason.get("account_name"),
                "ownership": reason.get("ownership"),
                "scope_group": reason.get("scope_group"),
                "start": reason.get("start"), "end": reason.get("end"),
                "days": reason.get("days"), "detail": reason.get("detail"),
                "business_activity_kinds": reason.get("business_activity_kinds"),
                "activity_on_uncovered_dates": reason.get("activity_on_uncovered_dates"),
                "movement_ids": reason.get("movement_ids"),
                "capture_ids": reason.get("capture_ids"),
            })
    return _csv("coverage_reasons.csv", [
        "coverage_scope", "kind", "account_id", "account_name", "ownership",
        "scope_group", "start", "end", "days", "detail",
        "business_activity_kinds", "activity_on_uncovered_dates",
        "movement_ids", "capture_ids"], rows)


def _movement_resolution(movement):
    """The one claim on a movement, or None when the row is unresolved.

    ``movement.resolution`` is the reverse one-to-one: on an unresolved row it
    raises rather than returning None, and an unresolved register row is an
    ordinary exportable fact, not an error.
    """
    if movement is None:
        return None
    return getattr(movement, "resolution", None)


def _row_movement(record):
    """The canonical movement one previewed import row belongs to, or None.

    Two recorded links can name that movement, and each is a reverse one-to-one
    accessor that raises ``RelatedObjectDoesNotExist`` instead of returning None
    when the row carries no such link:

    * ``movement`` — the row is the canonical row the movement was registered
      from (``StatementMovement.original_row``);
    * ``movement_source`` — the row is one accepted *occurrence* kept in that
      movement's provenance (``StatementMovementSource.source_row``), which is
      how an exact reimport of the same bytes, a trusted-id match or an
      owner-declared duplicate stays linked to the movement it repeats without
      becoming a movement of its own (M0_POSTING_RULES rule 2).

    A row that was only staged, or held for review, carries neither link: it is
    an ordinary exportable fact and stays unlinked, with no movement and no
    claim invented for it. Whichever link names the movement, it is the same
    recorded movement, so a repeated occurrence restates that one movement's
    identity and claim rather than adding a second of either.
    """
    movement = getattr(record, "movement", None)
    if movement is not None:
        return movement
    source = getattr(record, "movement_source", None)
    return source.movement if source is not None else None


def _statement_imports_file(ctx, *, business_package: bool):
    """Import provenance for the accounts this package describes.

    Row-level data is carried only for business accounts (see
    ``_statement_import_rows_file``); a personal register's rows belong to the
    personal package. In the default business package the provenance that stays
    for a personal funding register is the privacy-safe part V1_PORTABILITY item
    4 asks for — import identity, mapping hash and row count — while a
    personal-only register contributes no row at all. The opt-in personal package
    carries the full provenance of the registers it is about.
    """
    using = ctx["using"]
    csv_attachments = _attachment_map(ctx, evidence.KIND_STATEMENT_CSV)
    rows = []
    accounts = (_business_scoped_accounts(ctx) if business_package
                else _scoped_accounts(ctx))
    for group, account in accounts:
        personal = business_package and group != "business"
        imports = (StatementImport.objects.using(using)
                   .filter(profile__account_id=account["id"])
                   .select_related("profile").order_by("id"))
        for record in imports:
            rows.append({
                "import_id": record.pk, "request_id": str(record.request_id),
                "account_id": account["id"], "account_name": account["name"],
                "ownership": account["ownership"], "scope_group": group,
                "profile_id": record.profile_id,
                "mapping_hash": record.profile.mapping_hash,
                "mapping": (None if personal else record.profile.mapping),
                # A personal register's own statement file name and its header
                # row are personal-register facts; the privacy-safe provenance
                # that stays is the import identity, mapping hash and row count.
                "original_filename": (None if personal else record.original_filename),
                "header": (None if personal else record.header),
                "file_sha256": None if personal else record.file_sha256,
                "byte_length": None if personal else record.byte_length,
                "file_errors": None if personal else record.file_errors,
                "row_count": record.rows.count(),
                "row_data_included": (group == "business" or not business_package),
                "personal_file_withheld_reason": (
                    "a personal register's statement file name, header, hash, "
                    "size and file errors are "
                    "personal detail (V1_PORTABILITY rule 6)" if personal else None),
                "actor": record.actor, "created_at": record.created_at,
                **_document_link(csv_attachments.get(record.pk)),
            })
    return _csv("statement_imports.csv", [
        "import_id", "request_id", "account_id", "account_name", "ownership",
        "scope_group", "profile_id", "mapping_hash", "mapping",
        "original_filename", "file_sha256", "byte_length", "header",
        "file_errors", "row_count", "row_data_included",
        "personal_file_withheld_reason", "actor", "created_at",
        "attachment_id", "archive_path", "evidence_status"], rows)


def _statement_import_rows_file(ctx, *, business_only: bool):
    """Every previewed row of the imports this package describes, one row each.

    Each stored row travels as the file wrote it, so an import that repeated an
    earlier file contributes its own rows beside the original import's. The
    movement and claim columns carry only what the books actually recorded on
    that row (see ``_row_movement`` and ``_movement_resolution``): a repeated
    occurrence names the canonical movement it was accepted against and that
    movement's one claim, and a row nothing was ever confirmed against leaves
    every one of those columns empty. No amount here is a posting: the journal
    files carry the postings, and a repeated occurrence never added one.
    """
    using = ctx["using"]
    rows = []
    for group, account in _scoped_accounts(ctx):
        if business_only and group != "business":
            continue
        import_rows = (StatementImportRow.objects.using(using)
                       .filter(statement_import__profile__account_id=account["id"])
                       .select_related("statement_import", "movement",
                                       "movement__resolution", "movement_source",
                                       "movement_source__movement",
                                       "movement_source__movement__resolution")
                       .order_by("statement_import_id", "ordinal"))
        for record in import_rows:
            movement = _row_movement(record)
            resolution = _movement_resolution(movement)
            rows.append({
                "row_id": record.pk, "import_id": record.statement_import_id,
                "import_request_id": str(record.statement_import.request_id),
                "account_id": account["id"], "account_name": account["name"],
                "ownership": account["ownership"], "scope_group": group,
                "ordinal": record.ordinal, "line_start": record.line_start,
                "line_end": record.line_end, "statement_date": record.statement_date,
                "amount_cents": record.amount_cents, "currency": record.currency,
                "description": record.description, "external_id": record.external_id,
                "raw_fields": record.raw_fields, "errors": record.errors,
                "movement_id": movement.pk if movement is not None else None,
                "claim_id": resolution.pk if resolution is not None else None,
                "claim_event_key": resolution.event_key if resolution else None,
                "claim_revision": resolution.revision if resolution else None,
                "claim_posting_record_id": (resolution.posting_id
                                            if resolution else None),
            })
    return _csv("statement_import_rows.csv", [
        "row_id", "import_id", "import_request_id", "account_id", "account_name",
        "ownership", "scope_group", "ordinal", "line_start", "line_end",
        "statement_date", "amount_cents", "currency", "description",
        "external_id", "raw_fields", "errors", "movement_id", "claim_id",
        "claim_event_key", "claim_revision", "claim_posting_record_id"], rows)


def _movement_claims_file(ctx, *, business_package: bool):
    """Owner-confirmed claims binding a register row to one recorded event.

    In the business package a claim on a personal (mixed-use) register keeps its
    identity, its date, its exact claimed amount and its posting link — the
    privacy-safe link the accepted M7-004 rule requires — while the row's own
    free-text description stays out: a mixed-use statement line can name a
    personal purchase, and the business archive has no need of that text.
    """
    using = ctx["using"]
    rows = []
    for group, account in _scoped_accounts(ctx):
        claims = (StatementMovementResolution.objects.using(using)
                  .filter(movement__account_id=account["id"])
                  .select_related("movement", "posting", "posting__entry")
                  .order_by("movement__statement_date", "id"))
        for claim in claims:
            movement = claim.movement
            business_owned = account["ownership"] == OWNERSHIP_BUSINESS
            business_posted = (claim.posting is not None
                               and claim.posting.entry_id is not None)
            if business_package and group == "personal_excluded":
                continue  # a personal-only register contributes no claim row here
            if business_package and not (business_owned or business_posted):
                continue
            if (not business_package and business_owned):
                continue
            rows.append({
                "claim_id": claim.pk, "movement_id": movement.pk,
                "account_id": account["id"], "account_name": account["name"],
                "ownership": account["ownership"], "scope_group": group,
                "statement_date": movement.statement_date,
                "amount_cents": movement.amount_cents, "currency": movement.currency,
                "description": movement.description if business_owned else None,
                "description_withheld_reason": (
                    None if business_owned
                    else "row text of a personal register stays out of the "
                         "business package (V1_PORTABILITY rule 6)"),
                "external_namespace": movement.external_namespace,
                "external_id": movement.external_id,
                "original_row_id": movement.original_row_id,
                "import_id": (movement.original_row.statement_import_id
                              if movement.original_row_id else None),
                "claim_kind": claim.kind, "claim_side": claim.side,
                "event_key": claim.event_key, "revision": claim.revision,
                "posting_record_id": claim.posting_id,
                "journal_entry_id": (claim.posting.entry_id
                                     if claim.posting is not None else None),
                "journal_entry_economic_date": (claim.posting.entry.economic_date
                                                if claim.posting is not None
                                                and claim.posting.entry else None),
                "actor": claim.actor, "reason": claim.reason,
                "preview_digest": claim.preview_digest,
                "facts_digest": claim.facts_digest, "created_at": claim.created_at,
            })
    rows.sort(key=lambda row: (row["account_id"], row["statement_date"], row["claim_id"]))
    return _csv("register_movement_claims.csv", [
        "claim_id", "movement_id", "account_id", "account_name", "ownership",
        "scope_group", "statement_date", "amount_cents", "currency",
        "description", "description_withheld_reason", "external_namespace",
        "external_id", "original_row_id", "import_id", "claim_kind", "claim_side",
        "event_key", "revision", "posting_record_id", "journal_entry_id",
        "journal_entry_economic_date", "actor", "reason", "preview_digest",
        "facts_digest", "created_at"], rows)


def _register_confirmations_file(ctx, *, business_package: bool):
    """Register-confirmation records. The default business package describes
    business registers only: a personal-only register contributes no row there.
    The opt-in personal package describes the personal registers it is about."""
    rows = []
    accounts = (_business_scoped_accounts(ctx) if business_package
                else _scoped_accounts(ctx))
    for group, account in accounts:
        confirmations = (StatementRegisterConfirmation.objects.using(ctx["using"])
                         .filter(account_id=account["id"])
                         .select_related("statement_import", "account").order_by("id"))
        for confirmation in confirmations:
            rows.append({
                "confirmation_id": confirmation.pk,
                "request_id": str(confirmation.request_id),
                "account_id": account["id"], "account_name": account["name"],
                "ownership": account["ownership"], "scope_group": group,
                "import_id": confirmation.statement_import_id,
                "import_request_id": (str(confirmation.statement_import.request_id)
                                      if confirmation.statement_import_id else None),
                "actor": confirmation.actor, "outcome": confirmation.outcome,
                "trusted_namespace": confirmation.trusted_namespace,
                "preview_signature": confirmation.preview_signature,
                "input_signature": confirmation.input_signature,
                "resolution_count": len(confirmation.resolutions or {}),
                "created_at": confirmation.created_at,
            })
    rows.sort(key=lambda row: (row["account_id"], row["confirmation_id"]))
    return _csv("register_confirmations.csv", [
        "confirmation_id", "request_id", "account_id", "account_name", "ownership",
        "scope_group", "import_id", "import_request_id", "actor", "outcome",
        "trusted_namespace", "preview_signature", "input_signature",
        "resolution_count", "created_at"], rows)


def _period_impacts_file(ctx):
    """The period-impact records the coverage reconstruction reads: which event
    revision touched which accounts and which date span."""
    using = ctx["using"]
    event_keys = sorted({entry["event_key"] for entry in ctx["facts"]["entries"].values()
                         if entry["event_key"]})
    start, end = ctx["window"]["start"], ctx["window"]["end"]
    rows = []
    impacts = (PeriodImpact.objects.using(using)
               .filter(Q(event_key__in=event_keys)
                       | Q(date_from__lte=end, date_to__gte=start))
               .order_by("date_from", "event_key", "revision"))
    for impact in impacts:
        rows.append({
            "impact_id": impact.pk, "event_key": impact.event_key,
            "revision": impact.revision, "strategy": impact.strategy,
            "actor": impact.actor, "reason": impact.reason,
            "account_codes": impact.account_codes, "date_from": impact.date_from,
            "date_to": impact.date_to, "created_at": impact.created_at,
        })
    return _csv("period_impacts.csv", [
        "impact_id", "event_key", "revision", "strategy", "actor", "reason",
        "account_codes", "date_from", "date_to", "created_at"], rows)


def _unresolved_items_file(ctx):
    """Every item the books still owe the owner a decision on, in one file."""
    rows: list = []
    seen: set = set()

    def add(item_kind, reference_id, reference_label, *, account_id=None,
            account_name=None, date_start=None, date_end=None, amount_cents=None,
            detail="", resolution_path=""):
        key = (item_kind, reference_id, date_start, date_end)
        if key in seen:
            return
        seen.add(key)
        rows.append({
            "item_kind": item_kind, "reference_id": reference_id,
            "reference_label": reference_label, "account_id": account_id,
            "account_name": account_name, "date_start": date_start,
            "date_end": date_end, "amount_cents": amount_cents,
            "detail": detail, "where_to_review": resolution_path,
        })

    for reason in ctx["coverage"]["reasons"]:
        if reason.get("scope_group") == "personal_excluded":
            continue  # a personal-only register contributes no open item here
        if reason["kind"] == coverage_reader.REASON_UNRESOLVED_REGISTER_ROWS:
            for movement_id in reason.get("movement_ids", []):
                movement = StatementMovement.objects.using(ctx["using"]).filter(
                    pk=movement_id).first()
                # A mixed-use register row is *named* here because the accepted
                # M7-001 coverage rule requires it for a Partial judgment; its
                # own amount is register data, so it travels only when the
                # account is business-owned (V1_PORTABILITY rule 6).
                business_account = (reason.get("ownership")
                                    == OWNERSHIP_BUSINESS)
                add("unresolved_register_row", movement_id,
                    f"register row {movement_id} on {reason.get('account_name')}",
                    account_id=reason.get("account_id"),
                    account_name=reason.get("account_name"),
                    date_start=movement.statement_date if movement else reason.get("start"),
                    date_end=movement.statement_date if movement else reason.get("end"),
                    amount_cents=(movement.amount_cents
                                  if movement and business_account else None),
                    detail=("This register row has no owner-confirmed claim yet; it "
                           "can still change a posting (rule 6)."),
                    resolution_path="the account's register confirm page")
        elif reason["kind"] == coverage_reader.REASON_UNREVIEWED_EXPENSE_CAPTURES:
            for capture_id in reason.get("capture_ids", []):
                capture = ExpenseCapture.objects.using(ctx["using"]).filter(
                    pk=capture_id).select_related("funding_account").first()
                if capture is None:
                    continue
                business_owned = (capture.funding_account_id is not None
                                  and capture.funding_account.ownership == OWNERSHIP_BUSINESS)
                add("unreviewed_expense_capture", capture_id,
                    (f"expense capture {capture_id} "
                     f"({capture.vendor or capture.description})")
                    if (business_owned or capture.funding_account_id is None)
                    else f"expense capture {capture_id}",
                    account_id=capture.funding_account_id,
                    account_name=(capture.funding_account.name
                                  if capture.funding_account_id else None),
                    date_start=capture.capture_date, date_end=capture.capture_date,
                    amount_cents=capture.amount_cents,
                    detail=("This capture has no reviewed classification yet, so "
                           "it can still become a posting (rule 6)."),
                    resolution_path="the expense review page")
        else:
            add(f"coverage_{reason['kind']}", reason.get("account_id"),
                f"{reason.get('account_name')}: {reason['kind']}",
                account_id=reason.get("account_id"),
                account_name=reason.get("account_name"),
                date_start=reason.get("start"), date_end=reason.get("end"),
                detail=reason.get("detail", ""),
                resolution_path="the account's guided reconciliation page")

    for row in ctx["omissions"]:
        if row["integrity_status"] == evidence.STATUS_AVAILABLE:
            continue  # a privacy withholding or the owner's own deselection is a
            # declared choice in evidence_manifest.csv, not an open item on the books
        add(f"source_file_{row['integrity_status']}", row["attachment_id"],
            row["source_label"], account_name=row["account_name"],
            detail=row["reason_text"],
            resolution_path="the export preview (evidence_manifest.csv)")

    for disclosure in ctx.get("receivables_disclosures", []):
        # The dated receivables reading names what it could not use rather than
        # guessing: an undated finalization, retraction, void, application or
        # receipt reversal, or a receipt with no recorded date.
        add(f"receivables_{disclosure['kind']}",
            disclosure.get("invoice_id") or disclosure.get("legacy_id") or "",
            f"{disclosure['kind_label']}: {disclosure['reference']}",
            date_start=disclosure.get("evidence_date"),
            date_end=disclosure.get("evidence_date"),
            detail=disclosure["detail"],
            resolution_path="the receivables aging report")

    rows.sort(key=lambda row: (row["item_kind"], str(row["reference_id"])))
    return _csv("unresolved_items.csv", [
        "item_kind", "reference_id", "reference_label", "account_id",
        "account_name", "date_start", "date_end", "amount_cents", "detail",
        "where_to_review"], rows)


def _month_reviews_file(ctx):
    rows = []
    start, end = ctx["window"]["start"], ctx["window"]["end"]
    reviews = (MonthReview.objects.using(ctx["using"])
               .filter(month_start__lte=end, month_end__gte=start)
               .order_by("month_start", "revision"))
    for review in reviews:
        snapshot = review.readiness_snapshot or {}
        rows.append({
            "review_id": str(review.review_id), "request_id": str(review.request_id),
            "month_start": review.month_start, "month_end": review.month_end,
            "revision": review.revision, "reviewer": review.reviewer,
            "reviewed_at": review.reviewed_at, "review_reason": review.review_reason,
            "followups_disclosed": review.followups_disclosed,
            "readiness_blockers": snapshot.get("blockers"),
            "readiness_coverage_status": (snapshot.get("coverage") or {}).get(
                "coverage_status"),
            "preview_digest": review.preview_digest,
            "request_fingerprint": review.request_fingerprint,
            "created_at": review.created_at,
        })
    return _csv("month_reviews.csv", [
        "review_id", "request_id", "month_start", "month_end", "revision",
        "reviewer", "reviewed_at", "review_reason", "followups_disclosed",
        "readiness_blockers", "readiness_coverage_status", "preview_digest",
        "request_fingerprint", "created_at"], rows)


def _exported_postings(ctx):
    """The posting records this archive names: every posting whose journal entry
    is in the exported ledger, plus the reviewed expense decisions of in-scope
    business captures. A no-post decision of a wholly personal purchase is a
    personal-only row and stays out."""
    if "_postings" in ctx:
        return ctx["_postings"]
    using = ctx["using"]
    entry_ids = [entry["entry_id"] for entry in ctx["facts"]["entries"].values()]
    postings = list(PostingRecord.objects.using(using)
                    .filter(entry_id__in=entry_ids)
                    .select_related("entry").order_by("event_key", "revision"))
    capture_ids = sorted(ctx["scope"]["captures"])
    for review in (ExpenseReview.objects.using(using)
                   .filter(capture_id__in=capture_ids)
                   .select_related("posting_record")):
        if review.business_cents == 0:
            continue  # personal-only decision
        if (review.posting_record_id is not None
                and review.posting_record_id not in {row.pk for row in postings}):
            record = PostingRecord.objects.using(using).filter(
                pk=review.posting_record_id).select_related("entry").first()
            if record is not None:
                postings.append(record)
    return ctx.setdefault("_postings", sorted(
        postings, key=lambda row: (row.event_key, row.revision)))


def _posting_lineage_file(ctx):
    postings = _exported_postings(ctx)
    entry_ids = [record.entry_id for record in postings if record.entry_id is not None]
    related: dict = {}
    if entry_ids:
        for entry in (JournalEntry.objects.using(ctx["using"])
                      .filter(pk__in=entry_ids)
                      .prefetch_related("reversed_by", "replaced_by")):
            related[entry.pk] = entry
    rows = []
    for record in postings:
        entry = record.entry
        related_entry = related.get(record.entry_id) if entry is not None else None
        rows.append({
            "posting_record_id": record.pk, "event_key": record.event_key,
            "revision": record.revision, "status": record.status,
            "journal_entry_id": record.entry_id,
            "entry_type": entry.entry_type if entry is not None else None,
            "entry_status": entry.status if entry is not None else None,
            "economic_date": entry.economic_date if entry is not None else None,
            "recorded_at": entry.recorded_at if entry is not None else None,
            "actor": entry.actor if entry is not None else None,
            "reason": entry.reason if entry is not None else None,
            "currency": entry.currency if entry is not None else None,
            "reverses_entry_id": entry.reverses_id if entry is not None else None,
            "replaces_entry_id": entry.replaces_id if entry is not None else None,
            "reversed_by_entry_ids": ([e.pk for e in related_entry.reversed_by.all()]
                                      if related_entry is not None else []),
            "replaced_by_entry_ids": ([e.pk for e in related_entry.replaced_by.all()]
                                      if related_entry is not None else []),
            "source_refs": entry.source_refs if entry is not None else [],
            "fact_snapshot": record.fact_snapshot,
            "evidence_refs": record.evidence_refs,
            "created_at": record.created_at, "updated_at": record.updated_at,
        })
    return _csv("posting_lineage.csv", [
        "posting_record_id", "event_key", "revision", "status",
        "journal_entry_id", "entry_type", "entry_status", "economic_date",
        "recorded_at", "actor", "reason", "currency", "reverses_entry_id",
        "replaces_entry_id", "reversed_by_entry_ids", "replaced_by_entry_ids",
        "source_refs", "fact_snapshot", "evidence_refs", "created_at",
        "updated_at"], rows)


def _evidence_links_file(ctx):
    postings = _exported_postings(ctx)
    rows = []
    for record in (PostingRecord.objects.using(ctx["using"])
                   .filter(pk__in=[row.pk for row in postings])
                   .prefetch_related("evidence_links").order_by("event_key", "revision")):
        for link in record.evidence_links.all():
            rows.append({
                "evidence_link_id": link.pk, "posting_record_id": record.pk,
                "event_key": record.event_key, "revision": record.revision,
                "kind": link.kind, "ref": link.ref, "data": link.data,
                "created_at": link.created_at,
            })
    return _csv("evidence_links.csv", [
        "evidence_link_id", "posting_record_id", "event_key", "revision", "kind",
        "ref", "data", "created_at"], rows)


def _evidence_manifest_file(ctx):
    rows = []
    for row in ctx["attachments"]:
        rows.append({
            "attachment_id": row["attachment_id"], "kind": row["kind"],
            "source_kind": row["source_kind"], "source_id": row["source_id"],
            "source_label": row["source_label"], "account_id": row["account_id"],
            "account_name": row["account_name"],
            "account_ownership": row["account_ownership"],
            "scope_group": row["scope_group"],
            "original_filename": row["original_filename"],
            "archive_path": row["archive_path"],
            "filename_withheld_reason": row.get("filename_withheld_reason"),
            "preselected_by_default": row["preselected"],
            "included": row["include"],
            "integrity_status": row["integrity_status"],
            "integrity_detail": row["integrity_detail"],
            "recorded_sha256": row["recorded_sha256"],
            "observed_sha256": row["observed_sha256"],
            "recorded_bytes": row["recorded_bytes"],
            "observed_bytes": row["observed_bytes"],
            "withheld_reason": row["withheld_reason"],
            "reason_text": row["reason_text"],
            "reviewed_periods": row.get("reviewed_periods"),
            "evidence_id": row.get("evidence_id"),
            "import_request_id": row.get("request_id"),
            "invoice_id": row.get("invoice_id"),
            "invoice_number": row.get("invoice_number"),
            "invoice_version": row.get("version"),
            "capture_id": row.get("capture_id"),
            "purchase_id": row.get("purchase_id"),
        })
    return _csv("evidence_manifest.csv", [
        "attachment_id", "kind", "source_kind", "source_id", "source_label",
        "account_id", "account_name", "account_ownership", "scope_group",
        "original_filename", "archive_path", "filename_withheld_reason",
        "preselected_by_default", "included",
        "integrity_status", "integrity_detail", "recorded_sha256",
        "observed_sha256", "recorded_bytes", "observed_bytes", "withheld_reason",
        "reason_text", "reviewed_periods", "evidence_id", "import_request_id",
        "invoice_id", "invoice_number", "invoice_version", "capture_id",
        "purchase_id"], rows)


# --- personal-register package files -------------------------------------------


def _personal_members(ctx: dict) -> list:
    """The opt-in personal-register package: the full register, its reviewed
    classification and split links, the statement files the owner chose, and the
    purchase receipts the business package withheld because they are not clearly
    business-only. Whatever a privacy withholding removed from the business book
    is carried here, so the boundary moves detail rather than deleting it."""
    return [
        _personal_accounts_file(ctx), _register_movements_file(ctx),
        _statement_imports_file(ctx, business_package=False),
        _statement_import_rows_file(ctx, business_only=False),
        _movement_claims_file(ctx, business_package=False),
        _classification_decisions_file(ctx),
        _register_confirmations_file(ctx, business_package=False),
        _evidence_manifest_file(ctx),
    ]


def _personal_accounts(ctx: dict) -> list:
    """Every personal register this export request names, with its scope group."""
    scope = ctx["request"]["accounts"]
    accounts = {account.pk: account for account in
                FinancialAccount.objects.using(ctx["using"]).order_by("pk")}
    out = []
    for group, entries in (("personal_funding", scope["personal_funding"]),
                           ("personal_excluded", scope["personal_excluded"])):
        for entry in entries:
            account = accounts.get(entry["id"])
            if account is not None:
                out.append((group, entry, account))
    return out


def _personal_accounts_file(ctx):
    rows = []
    for group, entry, account in _personal_accounts(ctx):
        checkpoint = cutover.current_checkpoint_state(account, using=ctx["using"])
        movements = list(StatementMovement.objects.using(ctx["using"])
                         .filter(account_id=account.pk)
                         .order_by("statement_date", "id"))
        anchor_date = checkpoint["closing_date"] if checkpoint else None
        anchor_cents = (checkpoint["closing_balance_cents"] if checkpoint else None)
        after = sum(movement.amount_cents for movement in movements
                    if anchor_date is None or movement.statement_date > anchor_date)
        derived = anchor_cents + after if anchor_cents is not None else None
        rows.append({
            "account_id": account.pk, "name": account.name,
            "account_type": account.account_type, "ownership": account.ownership,
            "institution": account.institution, "last4": account.last4,
            "currency": account.currency, "is_active": account.is_active,
            "scope_group": group,
            "business_activity_kinds": entry.get("business_activity_kinds", []),
            "anchor_event_key": (f"opening::{account.pk}" if checkpoint else None),
            "anchor_revision": checkpoint["revision"] if checkpoint else None,
            "anchor_date": anchor_date,
            "anchor_closing_balance_cents": anchor_cents,
            "anchor_journal_entry_id": (checkpoint["entry_id"] if checkpoint else None),
            "movement_count": len(movements),
            "movement_total_cents": sum(movement.amount_cents for movement in movements),
            "derived_balance_cents": derived,
            "derived_through": (movements[-1].statement_date if movements else anchor_date),
            "balance_note": ("derived from the reviewed opening anchor plus the "
                             "register movements dated after it; a register "
                             "balance is a personal figure and never a business "
                             "report figure"),
        })
    return _csv("personal_accounts.csv", [
        "account_id", "name", "account_type", "ownership", "institution", "last4",
        "currency", "is_active", "scope_group", "business_activity_kinds",
        "anchor_event_key", "anchor_revision", "anchor_date",
        "anchor_closing_balance_cents", "anchor_journal_entry_id",
        "movement_count", "movement_total_cents", "derived_balance_cents",
        "derived_through", "balance_note"], rows)


def _register_movements_file(ctx):
    rows = []
    for group, _entry, account in _personal_accounts(ctx):
        movements = (StatementMovement.objects.using(ctx["using"])
                     .filter(account_id=account.pk)
                     .select_related("original_row", "original_row__statement_import",
                                     "resolution")
                     .prefetch_related("sources").order_by("statement_date", "id"))
        for movement in movements:
            resolution = _movement_resolution(movement)
            rows.append({
                "movement_id": movement.pk, "account_id": account.pk,
                "account_name": account.name, "ownership": account.ownership,
                "scope_group": group, "statement_date": movement.statement_date,
                "amount_cents": movement.amount_cents, "currency": movement.currency,
                "description": movement.description,
                "external_namespace": movement.external_namespace,
                "external_id": movement.external_id,
                "original_row_id": movement.original_row_id,
                "import_id": (movement.original_row.statement_import_id
                              if movement.original_row_id else None),
                "import_request_id": (str(movement.original_row.statement_import.request_id)
                                      if movement.original_row_id else None),
                "source_kinds": sorted({source.kind for source in movement.sources.all()}),
                "actor": movement.actor, "created_at": movement.created_at,
                "claim_id": resolution.pk if resolution is not None else None,
                "claim_kind": resolution.kind if resolution is not None else None,
                "claim_event_key": resolution.event_key if resolution else None,
                "claim_revision": resolution.revision if resolution else None,
                "claim_posting_record_id": (resolution.posting_id
                                            if resolution else None),
                "claim_journal_entry_id": (resolution.posting.entry_id
                                           if resolution is not None
                                           and resolution.posting is not None
                                           and resolution.posting.entry_id else None),
            })
    rows.sort(key=lambda row: (row["account_id"], row["statement_date"],
                               row["movement_id"]))
    return _csv("register_movements.csv", [
        "movement_id", "account_id", "account_name", "ownership", "scope_group",
        "statement_date", "amount_cents", "currency", "description",
        "external_namespace", "external_id", "original_row_id", "import_id",
        "import_request_id", "source_kinds", "actor", "created_at", "claim_id",
        "claim_kind", "claim_event_key", "claim_revision",
        "claim_posting_record_id", "claim_journal_entry_id"], rows)


def _classification_decisions_file(ctx):
    """The owner's classification and split decisions touching this register:
    reviewed purchases (including the wholly personal ones the business package
    excludes), their corrections, and business money received into a personal
    account. A decision records a choice; it is never a posting.

    This member belongs to the opt-in personal package only, so it is where a
    personally funded purchase keeps its own vendor and purpose: the facts the
    business book has no need of are carried by the export the owner chose,
    rather than dropped (V1_PORTABILITY rule 6)."""
    using = ctx["using"]
    personal_ids = [account.pk for _group, _entry, account in _personal_accounts(ctx)]
    rows: list = []

    reviews = (ExpenseReview.objects.using(using)
               .filter(Q(funding_account_id__in=personal_ids)
                       | Q(personal_cents__gt=0))
               .select_related("capture", "funding_account", "posting_record").order_by("id"))
    for review in reviews:
        capture = review.capture
        rows.append({
            "decision_kind": "expense_review", "decision_id": review.pk,
            "capture_id": review.capture_id,
            "capture_date": capture.capture_date if capture else None,
            # The personal package is where a personally funded purchase's own
            # facts belong: the business package carries the confirmed posting and
            # its business side, this one carries the purchase as the owner
            # recorded it, including a wholly personal purchase the business
            # package excludes entirely (V1_PORTABILITY rule 6).
            "capture_vendor": capture.vendor if capture else None,
            "business_purpose": capture.business_purpose if capture else None,
            "account_id": review.funding_account_id,
            "account_name": review.funding_account.name,
            "account_ownership": review.funding_ownership,
            "classification": review.classification,
            "amount_cents": review.capture_amount_cents,
            "business_cents": review.business_cents,
            "personal_cents": review.personal_cents,
            "no_business_posting": review.no_business_posting,
            "expense_ledger_code": (review.expense_ledger.code
                                    if review.expense_ledger_id else None),
            "event_key": review.event_key, "revision": review.revision,
            "posting_record_id": review.posting_record_id,
            "journal_entry_id": (review.posting_record.entry_id
                                 if review.posting_record_id
                                 and review.posting_record.entry_id else None),
            "decided_by": review.reviewed_by, "decided_at": review.reviewed_at,
            "note": review.note,
        })

    corrections = (ExpenseCorrection.objects.using(using)
                   .filter(Q(funding_account_id__in=personal_ids)
                           | Q(personal_cents__gt=0))
                   .select_related("review", "review__capture",
                                   "funding_account").order_by("id"))
    for correction in corrections:
        capture = correction.review.capture if correction.review_id else None
        rows.append({
            "decision_kind": "expense_correction", "decision_id": correction.pk,
            "capture_id": (correction.review.capture_id if correction.review_id else None),
            "capture_date": capture.capture_date if capture else None,
            "capture_vendor": capture.vendor if capture else None,
            "business_purpose": capture.business_purpose if capture else None,
            "account_id": correction.funding_account_id,
            "account_name": (correction.funding_account.name
                             if correction.funding_account_id else None),
            "account_ownership": correction.funding_ownership,
            "classification": correction.classification,
            "amount_cents": correction.amount_cents,
            "business_cents": correction.business_cents,
            "personal_cents": correction.personal_cents,
            "no_business_posting": correction.business_cents == 0,
            "expense_ledger_code": (correction.expense_ledger.code
                                    if correction.expense_ledger_id else None),
            "event_key": None, "revision": None,
            "posting_record_id": correction.posting_record_id,
            "journal_entry_id": None,
            "decided_by": correction.actor, "decided_at": correction.recorded_at,
            "note": correction.reason,
        })

    payments = (ClientPayment.objects.using(using)
                .filter(destination_account_id__in=personal_ids)
                .select_related("destination_account").order_by("id"))
    for payment in payments:
        rows.append({
            "decision_kind": "receipt_destination", "decision_id": payment.pk,
            "capture_id": None, "capture_date": None,
            "account_id": payment.destination_account_id,
            "account_name": payment.destination_account.name,
            "account_ownership": payment.destination_account.ownership,
            "classification": payment.status,
            "amount_cents": payment.amount_cents, "business_cents": None,
            "personal_cents": None, "no_business_posting": False,
            "expense_ledger_code": None, "event_key": None, "revision": None,
            "posting_record_id": None, "journal_entry_id": None,
            "decided_by": payment.confirmed_by or payment.recorded_by,
            "decided_at": payment.confirmed_at or payment.recorded_at,
            "note": (f"business money received into a personal register "
                     f"({payment.request_id})"),
        })

    rows.sort(key=lambda row: (row["decision_kind"], row["decision_id"]))
    return _csv("classification_decisions.csv", [
        "decision_kind", "decision_id", "capture_id", "capture_date",
        "capture_vendor", "business_purpose",
        "account_id", "account_name", "account_ownership", "classification",
        "amount_cents", "business_cents", "personal_cents", "no_business_posting",
        "expense_ledger_code", "event_key", "revision", "posting_record_id",
        "journal_entry_id", "decided_by", "decided_at", "note"], rows)


# --- CSV helpers ----------------------------------------------------------------


def _csv(name: str, header: list, rows: list) -> tuple:
    """One UTF-8 CSV member with an explicit header row and CRLF line endings
    (RFC 4180), so the file opens the same way in any spreadsheet reader."""
    seen: set = set()
    for column in header:
        if column in seen:
            raise ExportArchiveError(
                f"{name} repeats the column {column!r}: a portable file names "
                "each field once.")
        seen.add(column)
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(header)
    for row in rows:
        writer.writerow([_cell(row.get(column)) for column in header])
    return (name, buffer.getvalue().encode("utf-8"))


def _cell(value):
    """One CSV cell. Money stays an integer, dates and instants stay ISO 8601,
    booleans are spelled out, and structured facts become compact JSON."""
    if value is None:
        return ""
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (int, str)):
        return value
    return json.dumps(value, sort_keys=True, default=str, ensure_ascii=False)


def _row_count(payload: bytes) -> int:
    return max(payload.count(b"\r\n") - 1, 0)


def _sha(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _local_date(moment):
    if moment is None:
        return None
    return dj_timezone.localtime(moment).date() if dj_timezone.is_aware(moment) \
        else moment.date() if isinstance(moment, datetime) else moment


def _basename(path) -> str:
    """The stored file's own name, never its full local path: a portable package
    cites a document by name and hash, not by where this server keeps it."""
    if not path:
        return ""
    return str(path).replace("\\", "/").split("/")[-1]
